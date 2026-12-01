import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

import psycopg2
import psycopg2.extras
import requests
from dotenv import load_dotenv


# .env_bat の設定値を環境変数として読み込む
ENV_FILE = Path(__file__).parent / ".env_bat"
load_dotenv(ENV_FILE)

# YouTube Data API v3 のエンドポイント
YOUTUBE_SEARCH_ENDPOINT = "https://www.googleapis.com/youtube/v3/search"
YOUTUBE_VIDEOS_ENDPOINT = "https://www.googleapis.com/youtube/v3/videos"
MAX_RESULTS = 5
REQUEST_TIMEOUT = 30


def get_api_key():
    """環境変数からYouTube APIキーを取得する。"""
    api_key = os.getenv("YOUTUBE_API_KEY")
    if not api_key:
        raise RuntimeError("YOUTUBE_API_KEY is not set")
    return api_key


def get_db_connection():
    """SUPABASE_DB_URLを使ってPostgreSQLへ接続する。"""
    dsn = os.getenv("SUPABASE_DB_URL")
    if not dsn:
        raise RuntimeError("SUPABASE_DB_URL is not set")
    return psycopg2.connect(dsn)


def parse_keywords(raw_keywords):
    """DBのJSON配列または単一文字列を検索キーワード一覧にする。"""
    if isinstance(raw_keywords, str):
        try:
            raw_keywords = json.loads(raw_keywords)
        except json.JSONDecodeError:
            raw_keywords = [raw_keywords]

    if isinstance(raw_keywords, str):
        raw_keywords = [raw_keywords]

    if not isinstance(raw_keywords, list):
        raise ValueError("Monitor keywords must be a list or JSON array")

    keywords = [
        keyword.strip()
        for keyword in raw_keywords
        if isinstance(keyword, str) and keyword.strip()
    ]
    if not keywords:
        raise ValueError("Monitor has no usable keywords")
    return keywords


def parse_count(value):
    """APIが文字列で返す統計値を整数に変換する。"""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def meets_monitor_conditions(video, monitor):
    """動画の統計値がモニターの最小条件をすべて満たすか判定する。"""
    for statistic, condition in (
        ("view_count", "min_views"),
        ("like_count", "min_likes"),
        ("comment_count", "min_comments"),
    ):
        minimum = monitor.get(condition)
        if minimum is None:
            continue

        try:
            minimum = int(minimum)
        except (TypeError, ValueError):
            raise ValueError(f"{condition} must be an integer") from None
        if minimum < 0:
            raise ValueError(f"{condition} must not be negative")

        actual = video.get(statistic)
        if actual is None or actual < minimum:
            return False

    return True


def parse_published_at(value):
    """YouTube APIの日時文字列をPostgreSQLへ渡せるdatetimeにする。"""
    if not value:
        return None
    try:
        published_at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if published_at.tzinfo is not None:
            return published_at.astimezone(timezone.utc).replace(tzinfo=None)
        return published_at
    except (AttributeError, ValueError):
        return None


def _request_json(endpoint, params):
    """APIキーなどのリクエスト情報をログに出さず、JSON応答を取得する。"""
    try:
        response = requests.get(
            endpoint,
            params=params,
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise RuntimeError(
            f"YouTube API request failed ({type(exc).__name__})"
        ) from None

    if not response.ok:
        raise RuntimeError(f"YouTube API returned HTTP {response.status_code}")

    try:
        return response.json()
    except ValueError:
        raise RuntimeError("YouTube API returned invalid JSON") from None


def search_videos(raw_keywords):
    """
    キーワードで動画を検索し、検索情報と統計情報をまとめて返す。

    1. search.list で動画ID、タイトル、説明、チャンネル、公開日時、
       サムネイルを検索する。
    2. videos.list で検索結果の動画IDを指定し、再生数・高評価数・
       コメント数を取得する。
    """
    keywords = parse_keywords(raw_keywords)
    api_key = get_api_key()
    # YouTube Data APIのqでは | をキーワード間のORとして指定する。
    query = "|".join(keywords)

    # search.list: 検索結果の基本情報を取得する（最大5件）。
    search_result = _request_json(
        YOUTUBE_SEARCH_ENDPOINT,
        {
            "part": "snippet",
            "q": query,
            "key": api_key,
            "type": "video",
            "maxResults": MAX_RESULTS,
        },
    )
    search_items = search_result.get("items") or []
    video_ids = [
        item["id"]["videoId"]
        for item in search_items
        if item.get("id", {}).get("videoId")
    ]
    if not video_ids:
        return []

    # videos.list: 検索結果の順序を維持したまま、統計情報を追加取得する。
    videos_result = _request_json(
        YOUTUBE_VIDEOS_ENDPOINT,
        {
            "part": "snippet,statistics",
            "id": ",".join(video_ids),
            "key": api_key,
        },
    )
    details_by_id = {
        item["id"]: item
        for item in (videos_result.get("items") or [])
        if item.get("id")
    }

    videos = []
    for item in search_items:
        video_id = item.get("id", {}).get("videoId")
        if not video_id:
            continue

        # videos.listで詳細を取得できない動画も、検索結果の情報で保存する。
        search_snippet = item.get("snippet") or {}
        details = details_by_id.get(video_id, {})
        snippet = details.get("snippet") or search_snippet
        statistics = details.get("statistics") or {}
        thumbnails = snippet.get("thumbnails") or search_snippet.get("thumbnails") or {}
        # 利用可能な中で最も大きいサムネイルを選ぶ。
        thumbnail = next(
            (
                thumbnails[name]["url"]
                for name in ("maxres", "high", "medium", "standard", "default")
                if thumbnails.get(name, {}).get("url")
            ),
            None,
        )

        videos.append(
            {
                "video_id": video_id,
                "title": snippet.get("title"),
                "description": snippet.get("description"),
                "channel_id": snippet.get("channelId"),
                "channel_title": snippet.get("channelTitle"),
                "thumbnail_url": thumbnail,
                "video_url": f"https://www.youtube.com/watch?v={video_id}",
                "published_at": parse_published_at(snippet.get("publishedAt")),
                "view_count": parse_count(statistics.get("viewCount")),
                "like_count": parse_count(statistics.get("likeCount")),
                "comment_count": parse_count(statistics.get("commentCount")),
            }
        )

    return videos


def fetch_enabled_monitors():
    """有効なモニターとmonitor_conditions_yの閾値を取得する。"""
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT settings.monitor_id, settings.user_id, settings.keywords,
                       conditions.min_views, conditions.min_likes,
                       conditions.min_comments
                FROM monitor_settings_y AS settings
                LEFT JOIN monitor_conditions_y AS conditions
                    ON conditions.monitor_id = settings.monitor_id
                    AND conditions.user_id = settings.user_id
                WHERE settings.is_enabled = TRUE
                ORDER BY settings.monitor_id, settings.user_id
                """
            )
            return cur.fetchall()
    finally:
        conn.close()


def save_videos_to_db(videos, monitor):
    """
    検索結果をmonitor_results_yへ登録する。
    同じモニター・動画の組み合わせが既にある場合は登録をスキップする。
    """
    if not videos:
        return 0, 0

    conn = get_db_connection()
    inserted_count = 0
    skipped_count = 0
    try:
        with conn.cursor() as cur:
            for video in videos:
                # IDENTITY列のシーケンスから採番し、MAX(result_id) + 1の競合を避ける。
                cur.execute(
                    """
                    INSERT INTO monitor_results_y (
                        result_id, monitor_id, user_id, video_id,
                        video_title, video_description,
                        channel_id, channel_title, thumbnail_url, video_url, published_at,
                        view_count, like_count, comment_count
                    )
                    VALUES (
                        nextval(pg_get_serial_sequence('monitor_results_y', 'result_id')),
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                    )
                    ON CONFLICT (monitor_id, user_id, video_id) DO NOTHING
                    """,
                    (
                        monitor["monitor_id"],
                        monitor["user_id"],
                        video["video_id"],
                        video["title"],
                        video["description"],
                        video["channel_id"],
                        video["channel_title"],
                        video["thumbnail_url"],
                        video["video_url"],
                        video["published_at"],
                        video["view_count"],
                        video["like_count"],
                        video["comment_count"],
                    ),
                )
                # ON CONFLICTで登録されなかった行は既存動画として数える。
                if cur.rowcount:
                    inserted_count += 1
                else:
                    skipped_count += 1
        conn.commit()
        return inserted_count, skipped_count
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def main():
    """有効なモニターごとに検索し、結果をDBへ保存する。"""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )
    logger = logging.getLogger(__name__)

    try:
        get_api_key()
        monitors = fetch_enabled_monitors()
    except Exception as exc:
        logger.error("初期化またはモニター取得に失敗しました: %s", exc)
        return 1

    if not monitors:
        logger.warning("有効なYouTubeモニターがありません。")
        return 0

    has_errors = False
    for monitor in monitors:
        monitor_id = monitor["monitor_id"]
        try:
            keywords = parse_keywords(monitor["keywords"])
            logger.info("モニターID %s: キーワード=%s", monitor_id, keywords)
            videos = search_videos(keywords)
            # 統計値の最小条件はAPI検索後に照合し、条件に合う動画だけ保存する。
            matched_videos = [
                video
                for video in videos
                if meets_monitor_conditions(video, monitor)
            ]
            inserted, skipped = save_videos_to_db(matched_videos, monitor)
            logger.info(
                "モニターID %s: 検索=%s件、条件一致=%s件、登録=%s件、重複スキップ=%s件",
                monitor_id,
                len(videos),
                len(matched_videos),
                inserted,
                skipped,
            )
        except Exception as exc:
            has_errors = True
            logger.error("モニターID %s の処理に失敗しました: %s", monitor_id, exc)

    return 1 if has_errors else 0


if __name__ == "__main__":
    raise SystemExit(main())

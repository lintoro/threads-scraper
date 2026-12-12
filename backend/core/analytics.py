"""Threads 本地數據統計與特徵分析引擎（零 API Key、支援帳號／趨勢關鍵字／單篇回應）。"""

from __future__ import annotations

import json
import re
import statistics
from collections import defaultdict
from datetime import datetime
from typing import Any

from backend.core import config, exporter
from backend.core.config import TAIPEI_TZ

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_HASHTAG_RE = re.compile(r"#[\w\u4e00-\u9fff]{1,30}")
_EN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{1,29}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_CJK_SPLIT_PARTICLES_RE = re.compile(
    r"[的了是在有和與及或也都就而但把被讓給對從到於為著過嗎呢吧啊喔啦嘛不沒很更最會能可要將已並又再還只才卻則若如因這那你我他她它們個位篇則次]+"
)

_EN_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "that",
        "this",
        "with",
        "from",
        "are",
        "was",
        "were",
        "have",
        "has",
        "had",
        "not",
        "but",
        "you",
        "your",
        "all",
        "can",
        "will",
        "just",
        "more",
        "about",
        "what",
        "when",
        "where",
        "who",
        "how",
        "why",
        "into",
        "than",
        "then",
        "them",
        "they",
        "their",
        "there",
        "here",
        "some",
        "only",
        "also",
        "very",
        "http",
        "https",
        "www",
        "com",
        "net",
        "org",
        "threads",
        "post",
    }
)

_CJK_STOPWORDS = frozenset(
    {
        "我們",
        "你們",
        "他們",
        "她們",
        "這個",
        "那個",
        "這些",
        "那些",
        "可以",
        "一個",
        "一些",
        "一下",
        "一直",
        "一點",
        "沒有",
        "什麼",
        "怎麼",
        "因為",
        "所以",
        "如果",
        "但是",
        "還是",
        "就是",
        "只是",
        "已經",
        "現在",
        "今天",
        "昨天",
        "明天",
        "自己",
        "大家",
        "覺得",
        "知道",
        "看到",
        "真的",
        "非常",
        "其實",
        "比較",
        "可能",
        "應該",
        "時候",
        "地方",
        "問題",
        "東西",
        "這樣",
        "那樣",
        "不是",
        "不會",
        "不能",
        "不要",
    }
)

_CANONICAL_CATEGORIES = ("threads", "replies", "media", "reposts")
_MAX_TOP_POSTS = 10
_MAX_TOP_KEYWORDS = 20
_MAX_SCATTER_POINTS = 300
_PREVIEW_MAX_CHARS = 120


def strip_urls_and_trim(text: str | None) -> str:
    """移除文字中的 http/https 連結並去除前後空白。"""
    if not text:
        return ""
    return _URL_RE.sub("", str(text)).strip()


def compute_engagement_score(likes: int, replies: int, reposts: int) -> int:
    """計算單篇貼文加權互動分數：likes + replies * 3 + reposts * 2。"""
    return likes + replies * 3 + reposts * 2


def _safe_non_neg_int(value: Any) -> int:
    """將欄位安全轉為非負整數（排除 bool 與非法型別）。"""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, (int, float)):
        try:
            return max(0, int(value))
        except (OverflowError, ValueError):
            return 0
    if isinstance(value, str) and value.strip().isdigit():
        return max(0, int(value.strip()))
    return 0


def _extract_taipei_datetime(post: dict[str, Any]) -> datetime | None:
    """解析貼文之台灣時區 (UTC+8) 發佈時間，優先使用 timestamp，次選 published_at。"""
    ts = post.get("timestamp")
    if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
        try:
            return datetime.fromtimestamp(ts, tz=TAIPEI_TZ)
        except (OSError, OverflowError, ValueError):
            pass

    pub = post.get("published_at")
    if isinstance(pub, str) and pub.strip():
        raw_iso = pub.strip()
        if raw_iso.endswith("Z"):
            raw_iso = f"{raw_iso[:-1]}+00:00"
        try:
            dt = datetime.fromisoformat(raw_iso)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=TAIPEI_TZ)
            return dt.astimezone(TAIPEI_TZ)
        except ValueError:
            return None
    return None


def _build_text_preview(raw_text: str | None) -> str:
    """壓縮多餘換行並截斷為適合排行榜顯示的文字摘要。"""
    if not raw_text:
        return ""
    collapsed = " ".join(str(raw_text).split())
    if len(collapsed) <= _PREVIEW_MAX_CHARS:
        return collapsed
    return f"{collapsed[:_PREVIEW_MAX_CHARS]}…"


def _is_thread_chain(post: dict[str, Any]) -> bool:
    """判斷貼文是否為多段合併之長串文。"""
    parts_count = _safe_non_neg_int(post.get("thread_parts_count"))
    if parts_count > 1 or bool(post.get("is_thread_chain")):
        return True
    text = str(post.get("text") or "")
    return "\n\n---\n\n" in text


def _has_media(post: dict[str, Any]) -> bool:
    """判斷貼文是否附帶圖片或影片媒體。"""
    media_urls = post.get("media_urls")
    return isinstance(media_urls, list) and any(
        isinstance(u, str) and bool(u.strip()) for u in media_urls
    )


def _extract_tokens_from_text(clean_text: str) -> list[tuple[str, str]]:
    """從已去除 URL 的文字抽取 (正規化鍵值, 顯示詞彙) 清單。"""
    if not clean_text:
        return []

    tokens: list[tuple[str, str]] = []

    # 1. 優先抽取 #Hashtag 標籤並從後續掃描文字中移除避免重複計數
    for match in _HASHTAG_RE.finditer(clean_text):
        tag = match.group(0)
        if len(tag) >= 2:
            tokens.append((tag.lower(), tag))
    remaining = _HASHTAG_RE.sub(" ", clean_text)

    # 2. 抽取英文與英數術語（統一轉小寫並過濾停用詞與純數字）
    for match in _EN_WORD_RE.finditer(remaining):
        word = match.group(0).lower()
        if word not in _EN_STOPWORDS and not word.isdigit():
            tokens.append((word, word))

    # 3. 抽取中文詞塊（以常見虛詞與連接字切分，保留 2~8 字詞組；超長片段切 2-gram）
    for run_match in _CJK_RUN_RE.finditer(remaining):
        cjk_run = run_match.group(0)
        segments = _CJK_SPLIT_PARTICLES_RE.split(cjk_run)
        for seg in segments:
            if len(seg) < 2 or seg in _CJK_STOPWORDS:
                continue
            if len(seg) <= 8:
                tokens.append((seg, seg))
            else:
                for idx in range(len(seg) - 1):
                    bigram = seg[idx : idx + 2]
                    if bigram not in _CJK_STOPWORDS:
                        tokens.append((bigram, bigram))

    return tokens


def _load_posts_for_source(
    source_type: str,
    source_id: str,
) -> tuple[str, str, list[dict[str, Any]]]:
    """驗證來源參數並載入對應貼文陣列，回傳 (norm_type, valid_id, posts)。"""
    if not isinstance(source_type, str):
        raise ValueError("資料來源類型必須為字串")  # noqa: TRY004
    if not isinstance(source_id, str):
        raise ValueError("資料來源識別碼必須為字串")  # noqa: TRY004

    norm_type = source_type.strip().lower()
    if norm_type == "account":
        safe_user = config.validate_username(source_id)
        payload = exporter.load_account_payload(safe_user)
        raw_posts = payload.get("posts") or []
        posts: list[dict[str, Any]] = []
        for item in raw_posts:
            if not isinstance(item, dict):
                continue
            if not item.get("username"):
                posts.append({**item, "username": safe_user})
            else:
                posts.append(item)
        return norm_type, safe_user, posts

    if norm_type == "trend":
        safe_kw = config.validate_keyword(source_id)
        trends_path = config.get_trends_dir() / "latest_trends.json"
        if not trends_path.is_file():
            raise FileNotFoundError(f"找不到趨勢快取資料（關鍵字：{safe_kw}）")
        try:
            trends_data = json.loads(trends_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise FileNotFoundError(f"趨勢快取檔案損毀或無法讀取：{safe_kw}") from exc

        keywords_list = trends_data.get("keywords") or []
        matched_entry: dict[str, Any] | None = None
        for entry in keywords_list:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("keyword") or "").strip() == safe_kw:
                matched_entry = entry
                break
        if matched_entry is None:
            for entry in keywords_list:
                if not isinstance(entry, dict):
                    continue
                if str(entry.get("keyword") or "").strip().lower() == safe_kw.lower():
                    matched_entry = entry
                    break
        if matched_entry is None:
            raise FileNotFoundError(f"找不到趨勢關鍵字「{safe_kw}」的快取資料")

        merged_posts: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        combined = [
            *(matched_entry.get("posts_top") or []),
            *(matched_entry.get("posts_recent") or []),
        ]
        for item in combined:
            if not isinstance(item, dict):
                continue
            dedup_key = str(item.get("id") or item.get("code") or item.get("url") or "")
            if dedup_key:
                if dedup_key in seen_ids:
                    continue
                seen_ids.add(dedup_key)
            merged_posts.append(item)

        resolved_kw = str(matched_entry.get("keyword") or safe_kw).strip() or safe_kw
        return norm_type, resolved_kw, merged_posts

    if norm_type == "replies":
        safe_code = config.validate_post_code(source_id)
        replies_root = config.get_replies_dir().resolve()
        replies_path = (config.get_replies_dir() / safe_code / f"replies_{safe_code}.json").resolve()
        if not replies_path.is_relative_to(replies_root):
            raise ValueError("貼文代碼包含不安全的路徑結構")
        if not replies_path.is_file():
            raise FileNotFoundError(f"找不到貼文 {safe_code} 的單篇回應快取資料")
        try:
            replies_data = json.loads(replies_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise FileNotFoundError(f"單篇回應快取檔案損毀或無法讀取：{safe_code}") from exc

        raw_replies = [
            item for item in (replies_data.get("replies") or []) if isinstance(item, dict)
        ]
        return norm_type, safe_code, raw_replies

    raise ValueError("資料來源類型 (source_type) 僅允許 account、trend 或 replies")


def _avg_stat_block(scores: list[int]) -> dict[str, int | float]:
    """建立含 count 與 avg_engagement 的標準特徵統計物件。"""
    count = len(scores)
    avg_val = round(sum(scores) / count, 2) if count > 0 else 0.0
    return {"count": count, "avg_engagement": avg_val}


def compute_analytics_stats(source_type: str, source_id: str) -> dict[str, Any]:
    """計算指定來源（account / trend / replies）之完整視覺化統計指標（依 SDD §12.1 Schema）。"""
    norm_type, valid_id, posts = _load_posts_for_source(source_type, source_id)

    total_posts = len(posts)
    total_likes = 0
    total_replies = 0
    total_reposts = 0
    all_scores: list[int] = []

    text_only_scores: list[int] = []
    with_media_scores: list[int] = []
    single_post_scores: list[int] = []
    thread_chain_scores: list[int] = []

    bucket_short: list[int] = []  # <50字
    bucket_medium: list[int] = []  # 50~200字
    bucket_long: list[int] = []  # >200字

    cat_counts: dict[str, int] = defaultdict(int)
    cat_labels: dict[str, str] = {}

    timeline_map: dict[str, dict[str, int]] = defaultdict(
        lambda: {"post_count": 0, "total_likes": 0, "total_engagement": 0}
    )

    heatmap_count: list[list[int]] = [[0] * 24 for _ in range(7)]
    heatmap_eng_sum: list[list[int]] = [[0] * 24 for _ in range(7)]

    enriched_records: list[dict[str, Any]] = []

    kw_occurrences: dict[str, int] = defaultdict(int)
    kw_display: dict[str, str] = {}
    kw_post_engagements: dict[str, list[int]] = defaultdict(list)

    for idx, post in enumerate(posts):
        likes = _safe_non_neg_int(post.get("like_count"))
        replies = _safe_non_neg_int(post.get("reply_count"))
        reposts = _safe_non_neg_int(post.get("repost_count"))
        engagement = compute_engagement_score(likes, replies, reposts)

        total_likes += likes
        total_replies += replies
        total_reposts += reposts
        all_scores.append(engagement)

        raw_text = str(post.get("text") or "")
        clean_text = strip_urls_and_trim(raw_text)
        char_len = len(clean_text)

        if _has_media(post):
            with_media_scores.append(engagement)
        else:
            text_only_scores.append(engagement)

        if _is_thread_chain(post):
            thread_chain_scores.append(engagement)
        else:
            single_post_scores.append(engagement)

        if char_len < 50:
            bucket_short.append(engagement)
        elif char_len <= 200:
            bucket_medium.append(engagement)
        else:
            bucket_long.append(engagement)

        cat = str(post.get("category") or ("replies" if norm_type == "replies" else "threads"))
        cat_counts[cat] += 1
        if cat not in cat_labels:
            cat_labels[cat] = str(
                post.get("category_label") or exporter.CATEGORY_LABELS.get(cat, cat)
            )

        dt_taipei = _extract_taipei_datetime(post)
        if dt_taipei is not None:
            date_key = dt_taipei.strftime("%Y-%m-%d")
            day_bucket = timeline_map[date_key]
            day_bucket["post_count"] += 1
            day_bucket["total_likes"] += likes
            day_bucket["total_engagement"] += engagement

            weekday = dt_taipei.weekday()  # 0=週一 ~ 6=週日
            hour = dt_taipei.hour  # 0 ~ 23
            heatmap_count[weekday][hour] += 1
            heatmap_eng_sum[weekday][hour] += engagement

        post_id = str(post.get("id") or post.get("code") or f"item_{idx + 1}")
        username = str(post.get("username") or (valid_id if norm_type == "account" else ""))
        url = str(post.get("url") or "")
        ts_sort = _safe_non_neg_int(post.get("timestamp"))

        enriched_records.append(
            {
                "id": post_id,
                "username": username,
                "text_preview": _build_text_preview(raw_text),
                "url": url,
                "likes": likes,
                "replies": replies,
                "reposts": reposts,
                "engagement_score": engagement,
                "char_len": char_len,
                "_ts_sort": ts_sort,
            }
        )

        tokens = _extract_tokens_from_text(clean_text)
        seen_in_post: set[str] = set()
        for norm_key, disp_word in tokens:
            kw_occurrences[norm_key] += 1
            if norm_key not in kw_display:
                kw_display[norm_key] = disp_word
            if norm_key not in seen_in_post:
                seen_in_post.add(norm_key)
                kw_post_engagements[norm_key].append(engagement)

    avg_engagement = round(sum(all_scores) / total_posts, 2) if total_posts > 0 else 0.0
    median_engagement = (
        round(float(statistics.median(all_scores)), 2) if total_posts > 0 else 0.0
    )

    sorted_by_eng = sorted(
        enriched_records,
        key=lambda r: (r["engagement_score"], r["likes"], r["_ts_sort"]),
        reverse=True,
    )

    top_posts = [
        {
            "id": r["id"],
            "username": r["username"],
            "text_preview": r["text_preview"],
            "url": r["url"],
            "likes": r["likes"],
            "replies": r["replies"],
            "reposts": r["reposts"],
            "engagement_score": r["engagement_score"],
        }
        for r in sorted_by_eng[:_MAX_TOP_POSTS]
    ]

    scatter_points = [
        {
            "id": r["id"],
            "char_len": r["char_len"],
            "engagement": r["engagement_score"],
            "likes": r["likes"],
            "url": r["url"],
        }
        for r in sorted_by_eng[:_MAX_SCATTER_POINTS]
    ]

    word_length_buckets = [
        {"label": "<50字", **_avg_stat_block(bucket_short)},
        {"label": "50~200字", **_avg_stat_block(bucket_medium)},
        {"label": ">200字", **_avg_stat_block(bucket_long)},
    ]

    category_breakdown: list[dict[str, Any]] = []
    for cat in _CANONICAL_CATEGORIES:
        if cat_counts.get(cat, 0) > 0:
            category_breakdown.append(
                {
                    "category": cat,
                    "label": cat_labels.get(cat) or exporter.CATEGORY_LABELS.get(cat, cat),
                    "count": cat_counts[cat],
                }
            )
    for cat, count in sorted(cat_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        if cat not in _CANONICAL_CATEGORIES and count > 0:
            category_breakdown.append(
                {
                    "category": cat,
                    "label": cat_labels.get(cat, cat),
                    "count": count,
                }
            )

    timeline = [
        {
            "date": date_str,
            "post_count": info["post_count"],
            "total_likes": info["total_likes"],
            "avg_engagement": (
                round(info["total_engagement"] / info["post_count"], 2)
                if info["post_count"] > 0
                else 0.0
            ),
        }
        for date_str, info in sorted(timeline_map.items(), key=lambda kv: kv[0])
    ]

    heatmap_avg_7x24: list[list[float]] = [
        [
            round(heatmap_eng_sum[d][h] / heatmap_count[d][h], 2)
            if heatmap_count[d][h] > 0
            else 0.0
            for h in range(24)
        ]
        for d in range(7)
    ]

    keyword_items: list[dict[str, Any]] = []
    for norm_key, occ_count in kw_occurrences.items():
        post_engs = kw_post_engagements[norm_key]
        kw_avg_eng = round(sum(post_engs) / len(post_engs), 2) if post_engs else 0.0
        keyword_items.append(
            {
                "word": kw_display[norm_key],
                "count": occ_count,
                "avg_engagement": kw_avg_eng,
            }
        )
    keyword_items.sort(
        key=lambda item: (-item["count"], -item["avg_engagement"], item["word"])
    )
    top_keywords = keyword_items[:_MAX_TOP_KEYWORDS]

    return {
        "source_type": norm_type,
        "source_id": valid_id,
        "overview": {
            "total_posts": total_posts,
            "total_likes": total_likes,
            "total_replies": total_replies,
            "total_reposts": total_reposts,
            "avg_engagement": avg_engagement,
            "median_engagement": median_engagement,
        },
        "top_posts": top_posts,
        "content_comparison": {
            "text_only": _avg_stat_block(text_only_scores),
            "with_media": _avg_stat_block(with_media_scores),
            "single_post": _avg_stat_block(single_post_scores),
            "thread_chain": _avg_stat_block(thread_chain_scores),
        },
        "word_length_buckets": word_length_buckets,
        "category_breakdown": category_breakdown,
        "timeline": timeline,
        "heatmap_7x24": heatmap_count,
        "heatmap_avg_7x24": heatmap_avg_7x24,
        "scatter_points": scatter_points,
        "top_keywords": top_keywords,
    }

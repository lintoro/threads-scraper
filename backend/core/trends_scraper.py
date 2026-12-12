"""Threads 趨勢關鍵字 Top 10 與自訂關注關鍵字貼文爬蟲模組。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import urllib.parse
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.core import config, exporter, scraper

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[dict[str, Any]], Awaitable[None] | None]

_trends_cache_lock = asyncio.Lock()

_MAX_OFFICIAL_TRENDS = 10
_TREND_CONTAINER_KEYS = (
    "trending_topics",
    "trends",
    "suggested_searches",
    "serp_topics",
    "popular_topics",
    "topic_recommendations",
    "trending_now",
    "topics",
)
_TREND_NAME_KEYS = (
    "keyword",
    "query",
    "search_query",
    "topic",
    "topic_title",
    "trend_name",
    "headline",
    "title",
    "name",
    "label",
    "text",
)
_TREND_DESC_KEYS = ("description", "subtitle", "context", "snippet", "meta_text")


def _now_iso() -> str:
    """回傳目前台灣時間（UTC+8）ISO8601 字串。"""
    return datetime.now(config.TAIPEI_TZ).isoformat()


def _trends_cache_path() -> Path:
    """取得趨勢關鍵字快取檔案路徑（收藏資料/_trends/latest_trends.json）。"""
    return config.get_trends_dir() / "latest_trends.json"


def _default_trends_payload() -> dict[str, Any]:
    """回傳無快取時的預設趨勢結構。"""
    return {
        "fetched_at": None,
        "official_available": True,
        "keywords": [],
    }


def load_trends_cache() -> dict[str, Any]:
    """讀取本機趨勢關鍵字快取；若不存在或損毀則回傳預設空結構。"""
    cache_path = _trends_cache_path()
    if not cache_path.is_file():
        return _default_trends_payload()
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _default_trends_payload()
    if not isinstance(raw, dict):
        return _default_trends_payload()

    keywords = raw.get("keywords")
    return {
        "fetched_at": raw.get("fetched_at"),
        "official_available": bool(raw.get("official_available", True)),
        "keywords": keywords if isinstance(keywords, list) else [],
    }


async def save_trends_cache(payload: dict[str, Any]) -> Path:
    """透過獨立鎖與原子寫檔儲存趨勢快取至 latest_trends.json。"""
    async with _trends_cache_lock:
        cache_path = _trends_cache_path()
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        exporter._atomic_write_text(
            cache_path,
            json.dumps(payload, ensure_ascii=False, indent=2),
        )
        return cache_path


def _extract_str_field(obj: dict[str, Any], keys: tuple[str, ...]) -> str:
    """從字典依序讀取第一個非空字串欄位。"""
    for key in keys:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            nested = val.get("text") or val.get("name") or val.get("title")
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
    return ""


def extract_official_trends_from_json(data: Any) -> list[dict[str, Any]]:
    """從 Threads 搜尋頁 SSR / GraphQL JSON 擷取最多 10 筆官方趨勢關鍵字。"""
    found: list[dict[str, Any]] = []
    seen_lower: set[str] = set()

    def _try_add_item(item: Any) -> None:
        if len(found) >= _MAX_OFFICIAL_TRENDS:
            return
        if isinstance(item, str):
            raw_kw = item
            desc = ""
        elif isinstance(item, dict):
            raw_kw = _extract_str_field(item, _TREND_NAME_KEYS)
            desc = _extract_str_field(item, _TREND_DESC_KEYS)
        else:
            return

        if not raw_kw:
            return
        try:
            valid_kw = config.validate_keyword(raw_kw)
        except ValueError:
            return

        norm = valid_kw.lower()
        if norm in seen_lower:
            return
        seen_lower.add(norm)
        found.append(
            {
                "rank": len(found) + 1,
                "keyword": valid_kw,
                "source": "official",
                "description": desc[:200],
            }
        )

    def _walk(node: Any) -> None:
        if len(found) >= _MAX_OFFICIAL_TRENDS:
            return
        if isinstance(node, list):
            for child in node:
                _walk(child)
            return
        if not isinstance(node, dict):
            return

        for key in _TREND_CONTAINER_KEYS:
            container = node.get(key)
            if isinstance(container, list):
                for item in container:
                    _try_add_item(item)
            elif isinstance(container, dict):
                edges = container.get("edges") or container.get("items") or container.get("nodes")
                if isinstance(edges, list):
                    for edge in edges:
                        if isinstance(edge, dict) and isinstance(edge.get("node"), dict):
                            _try_add_item(edge["node"])
                        else:
                            _try_add_item(edge)

        # 相容 Relay / GraphQL 節點：__typename 含 Trend / Topic
        typename = str(node.get("__typename") or "").lower()
        if any(tok in typename for tok in ("trend", "topic", "serpsuggestion")):
            _try_add_item(node)

        for val in node.values():
            if isinstance(val, (dict, list)):
                _walk(val)

    _walk(data)
    return found


def _dedup_posts(posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """依 id / code / url 去重貼文串列並保留順序。"""
    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for post in posts:
        if not isinstance(post, dict):
            continue
        key = str(post.get("id") or post.get("code") or post.get("url") or "").strip()
        if key:
            if key in seen:
                continue
            seen.add(key)
        deduped.append(post)
    return deduped


def _merge_keyword_posts_into_payload(
    payload: dict[str, Any],
    *,
    keyword: str,
    sort: str,
    posts: list[dict[str, Any]],
    source: str = "custom",
    description: str = "",
) -> dict[str, Any]:
    """局部更新單一關鍵字的熱門或最新貼文，不覆蓋其他關鍵字資料。"""
    keywords_list = list(payload.get("keywords") or [])
    field_name = "posts_top" if sort == "top" else "posts_recent"
    now_str = _now_iso()
    deduped_new = _dedup_posts(posts)

    target_idx: int | None = None
    for idx, entry in enumerate(keywords_list):
        if not isinstance(entry, dict):
            continue
        if str(entry.get("keyword") or "").strip().lower() == keyword.lower():
            target_idx = idx
            break

    if target_idx is not None:
        existing = dict(keywords_list[target_idx])
        existing[field_name] = deduped_new
        existing["updated_at"] = now_str
        if description and not existing.get("description"):
            existing["description"] = description
        keywords_list[target_idx] = existing
    else:
        new_entry: dict[str, Any] = {
            "rank": len(keywords_list) + 1,
            "keyword": keyword,
            "source": source,
            "description": description,
            "posts_top": deduped_new if sort == "top" else [],
            "posts_recent": deduped_new if sort == "recent" else [],
            "updated_at": now_str,
        }
        keywords_list.append(new_entry)

    return {
        "fetched_at": payload.get("fetched_at") or now_str,
        "official_available": bool(payload.get("official_available", True)),
        "keywords": keywords_list,
    }


async def _scrape_keyword_posts_on_page(
    page: Any,
    keyword: str,
    *,
    sort: str = "top",
    limit: int = 10,
    max_idle: int = 5,
    cancel_event: asyncio.Event | None = None,
    on_progress: ProgressCallback | None = None,
) -> list[dict[str, Any]]:
    """於既有 Playwright Page 上擷取指定關鍵字之熱門或最新貼文。"""
    cancel_ev = cancel_event or asyncio.Event()
    encoded_kw = urllib.parse.quote(keyword)
    url = f"https://www.threads.com/search?q={encoded_kw}&serp_type=default"
    if sort == "recent":
        url += "&filter=recent"

    collected: dict[str, dict[str, Any]] = {}
    pending_tasks: set[asyncio.Task[Any]] = set()

    listener = scraper._attach_json_response_listener(
        page,
        url_keywords=("/graphql", "query"),
        username="",
        category="threads",
        filter_author=False,
        collected=collected,
        thread_roots=None,
        pending_tasks=pending_tasks,
    )

    scraper._emit(
        on_progress,
        "scraping_keyword_posts",
        f"正在搜尋關鍵字「{keyword}」（{sort}）...",
        loaded_count=0,
        progress_pct=20,
    )

    try:
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except Exception as exc:  # noqa: BLE001
            logger.debug("關鍵字搜尋頁載入逾時或中斷（%s）：%s", keyword, exc)

        await scraper._sleep_interruptible(2.5, cancel_ev)
        await scraper._parse_initial_ssr_scripts(page, "", "threads", False, collected)
        await scraper._drain_pending_tasks(pending_tasks)

        idle_rounds = 0
        while len(collected) < limit and idle_rounds < max_idle:
            if cancel_ev.is_set():
                break
            prev_count = len(collected)
            try:
                await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            except Exception:  # noqa: BLE001
                break
            await scraper._sleep_interruptible(2.0, cancel_ev)
            await scraper._drain_pending_tasks(pending_tasks)

            if len(collected) == prev_count:
                idle_rounds += 1
                try:
                    await page.evaluate("window.scrollBy(0, -400)")
                    await scraper._sleep_interruptible(0.6, cancel_ev)
                    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                except Exception:  # noqa: BLE001
                    break
                await scraper._sleep_interruptible(1.5, cancel_ev)
                await scraper._drain_pending_tasks(pending_tasks)
                if len(collected) > prev_count:
                    idle_rounds = 0
            else:
                idle_rounds = 0

            scraper._emit(
                on_progress,
                "scraping_keyword_posts",
                f"關鍵字「{keyword}」已擷取 {min(len(collected), limit)}/{limit} 篇",
                loaded_count=min(len(collected), limit),
            )
    finally:
        with contextlib.suppress(Exception):
            page.remove_listener("response", listener)

    return list(collected.values())[:limit]


async def _parse_official_trends_from_ssr(page: Any, on_json: Callable[[Any], None]) -> None:
    """解析頁面內嵌 <script type="application/json"> 以擷取官方趨勢清單。"""
    try:
        scripts = await page.locator('script[type="application/json"]').all_inner_texts()
    except Exception:  # noqa: BLE001
        return
    for raw in scripts:
        if not raw or not raw.strip().startswith("{"):
            continue
        with contextlib.suppress(json.JSONDecodeError, TypeError, ValueError):
            on_json(json.loads(raw))


async def _extract_official_trends_from_dom(
    page: Any,
    cancel_ev: asyncio.Event,
) -> list[dict[str, Any]]:
    """從頁面 DOM（例如「最新趨勢話題」/ Trending 區塊與 /search?q= 連結）擷取官方趨勢。"""
    # 若頁面有「顯示更多 / See more」按鈕且位於趨勢區塊附近，先嘗試展開
    with contextlib.suppress(Exception):
        clicked = await page.evaluate(
            """() => {
                const headings = Array.from(document.querySelectorAll('h1, h2, h3, span, div'));
                const trendHeader = headings.find(el => {
                    const t = (el.textContent || '').trim();
                    return t === '最新趨勢話題' || t === 'Trending now' || t === 'Trending' || t === '熱門話題';
                });
                if (!trendHeader) return false;
                let box = trendHeader.parentElement;
                for (let i = 0; i < 4 && box; i++) {
                    const btns = Array.from(box.querySelectorAll('button, [role="button"], a'));
                    const moreBtn = btns.find(b => /^(顯示更多|See more|Show more)$/i.test((b.textContent || '').trim()));
                    if (moreBtn) {
                        moreBtn.click();
                        return true;
                    }
                    box = box.parentElement;
                }
                return false;
            }"""
        )
        if clicked:
            await scraper._sleep_interruptible(1.2, cancel_ev)

    raw_items: list[dict[str, str]] = []
    with contextlib.suppress(Exception):
        raw_items = await page.evaluate(
            """() => {
                const results = [];
                const seen = new Set();

                const pushItem = (kw, desc) => {
                    const cleanKw = (kw || '').replace(/\\s+/g, ' ').trim();
                    if (!cleanKw || seen.has(cleanKw.toLowerCase())) return;
                    seen.add(cleanKw.toLowerCase());
                    results.push({ keyword: cleanKw, description: (desc || '').replace(/\\s+/g, ' ').trim() });
                };

                // 優先從「最新趨勢話題 / Trending」區塊內抓取連結或項目
                const allEls = Array.from(document.querySelectorAll('h1, h2, h3, span, div'));
                const header = allEls.find(el => {
                    const t = (el.textContent || '').trim();
                    return t === '最新趨勢話題' || t === 'Trending now' || t === 'Trending' || t === '熱門話題';
                });
                if (header) {
                    let container = header.parentElement;
                    for (let i = 0; i < 5 && container; i++) {
                        const links = container.querySelectorAll('a[href*="/search"]');
                        if (links.length >= 2) {
                            links.forEach(a => {
                                const lines = (a.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
                                if (lines.length > 0) {
                                    pushItem(lines[0], lines.slice(1).join(' · '));
                                }
                            });
                            break;
                        }
                        container = container.parentElement;
                    }
                }

                // 備援：頁面上的 /search?q= 連結（排除單純導航列）
                if (results.length === 0) {
                    document.querySelectorAll('a[href*="/search?q="]').forEach(a => {
                        const href = a.getAttribute('href') || '';
                        const lines = (a.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
                        if (lines.length > 0 && lines[0].length <= 64) {
                            pushItem(lines[0], lines.slice(1).join(' · '));
                        } else {
                            try {
                                const u = new URL(href, 'https://www.threads.com');
                                const q = u.searchParams.get('q');
                                if (q) pushItem(q, '');
                            } catch (_) {}
                        }
                    });
                }
                return results.slice(0, 10);
            }"""
        )

    out: list[dict[str, Any]] = []
    for item in raw_items or []:
        if not isinstance(item, dict):
            continue
        raw_kw = str(item.get("keyword") or "").strip()
        if not raw_kw:
            continue
        try:
            valid_kw = config.validate_keyword(raw_kw)
        except ValueError:
            continue
        out.append(
            {
                "rank": len(out) + 1,
                "keyword": valid_kw,
                "source": "official",
                "description": str(item.get("description") or "")[:200],
            }
        )
        if len(out) >= _MAX_OFFICIAL_TRENDS:
            break
    return out


async def scrape_official_trends_async(
    *,
    include_posts: bool = True,
    sort: str = "top",
    limit_per_keyword: int = 10,
    max_idle: int = 5,
    headless: bool = True,
    cancel_event: asyncio.Event | None = None,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """擷取 Threads 搜尋頁官方趨勢 Top 10；若未開放則明確標記 official_available=False。"""
    norm_sort = sort.strip().lower()
    if norm_sort not in ("top", "recent"):
        raise ValueError("sort 僅允許 top 或 recent")
    if not (1 <= limit_per_keyword <= 50):
        raise ValueError("limit_per_keyword 必須介於 1 至 50")

    cancel_ev = cancel_event or asyncio.Event()
    pw = None
    context = None
    official_items: list[dict[str, Any]] = []
    pending_tasks: set[asyncio.Task[Any]] = set()

    def _on_search_json(payload: Any) -> None:
        if len(official_items) >= _MAX_OFFICIAL_TRENDS:
            return
        items = extract_official_trends_from_json(payload)
        if items:
            existing_lower = {it["keyword"].lower() for it in official_items}
            for it in items:
                if it["keyword"].lower() not in existing_lower and len(official_items) < _MAX_OFFICIAL_TRENDS:
                    official_items.append(
                        {
                            "rank": len(official_items) + 1,
                            "keyword": it["keyword"],
                            "source": "official",
                            "description": it.get("description", ""),
                        }
                    )
                    existing_lower.add(it["keyword"].lower())

    def _attach_trends_listener(page: Any) -> Callable[[Any], None]:
        async def _proc(resp: Any) -> None:
            with contextlib.suppress(Exception):
                body = await resp.text()
                for line in body.splitlines():
                    s = line.strip()
                    if s.startswith("{"):
                        with contextlib.suppress(json.JSONDecodeError, ValueError):
                            _on_search_json(json.loads(s))

        def _on_resp(resp: Any) -> None:
            url = getattr(resp, "url", "")
            if getattr(resp, "status", 0) != 200:
                return
            if not any(kw in url for kw in ("/graphql", "query", "search")):
                return
            with contextlib.suppress(RuntimeError):
                task = asyncio.create_task(_proc(resp))
                pending_tasks.add(task)
                task.add_done_callback(pending_tasks.discard)

        page.on("response", _on_resp)
        return _on_resp

    try:
        pw = await scraper.async_playwright().start()
        scraper._active_playwrights.add(pw)
        context = await scraper._launch_browser_context(
            pw,
            config.BROWSER_PROFILE_DIR,
            headless=headless,
        )
        scraper._active_contexts.add(context)
        page = context.pages[0] if context.pages else await context.new_page()
        listener = _attach_trends_listener(page)

        scraper._emit(
            on_progress,
            "fetching_trends",
            "正在前往 Threads 搜尋頁攔截官方趨勢榜單...",
            progress_pct=10,
        )
        try:
            await page.goto("https://www.threads.com/search", wait_until="domcontentloaded", timeout=30000)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Threads 搜尋頁載入逾時或中斷：%s", exc)

        await scraper._sleep_interruptible(2.5, cancel_ev)
        await _parse_official_trends_from_ssr(page, _on_search_json)
        await scraper._drain_pending_tasks(pending_tasks)

        if not official_items:
            for dom_item in await _extract_official_trends_from_dom(page, cancel_ev):
                if len(official_items) < _MAX_OFFICIAL_TRENDS:
                    official_items.append(
                        {
                            "rank": len(official_items) + 1,
                            "keyword": dom_item["keyword"],
                            "source": "official",
                            "description": dom_item.get("description", ""),
                        }
                    )

        # 若 /search 未出現榜單，改前往首頁（右側邊欄「最新趨勢話題」）再攔截一次
        if not official_items and not cancel_ev.is_set():
            scraper._emit(
                on_progress,
                "fetching_trends",
                "搜尋頁未偵測到榜單，改前往首頁側邊欄偵測「最新趨勢話題」...",
                progress_pct=15,
            )
            try:
                await page.goto("https://www.threads.com/", wait_until="domcontentloaded", timeout=30000)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Threads 首頁載入逾時或中斷：%s", exc)
            await scraper._sleep_interruptible(2.5, cancel_ev)
            await _parse_official_trends_from_ssr(page, _on_search_json)
            await scraper._drain_pending_tasks(pending_tasks)
            if not official_items:
                for dom_item in await _extract_official_trends_from_dom(page, cancel_ev):
                    if len(official_items) < _MAX_OFFICIAL_TRENDS:
                        official_items.append(
                            {
                                "rank": len(official_items) + 1,
                                "keyword": dom_item["keyword"],
                                "source": "official",
                                "description": dom_item.get("description", ""),
                            }
                        )

        with contextlib.suppress(Exception):
            page.remove_listener("response", listener)

        official_available = len(official_items) > 0
        existing_cache = load_trends_cache()
        custom_entries = [
            entry
            for entry in (existing_cache.get("keywords") or [])
            if isinstance(entry, dict) and entry.get("source") == "custom"
        ]
        old_official_map = {
            str(entry.get("keyword") or "").strip().lower(): entry
            for entry in (existing_cache.get("keywords") or [])
            if isinstance(entry, dict) and entry.get("source") == "official"
        }

        now_str = _now_iso()
        new_official_entries: list[dict[str, Any]] = []
        for idx, item in enumerate(official_items, start=1):
            kw = item["keyword"]
            prev = old_official_map.get(kw.lower(), {})
            entry: dict[str, Any] = {
                "rank": idx,
                "keyword": kw,
                "source": "official",
                "description": item.get("description", ""),
                "posts_top": prev.get("posts_top", []) if isinstance(prev.get("posts_top"), list) else [],
                "posts_recent": (
                    prev.get("posts_recent", []) if isinstance(prev.get("posts_recent"), list) else []
                ),
                "updated_at": now_str,
            }
            new_official_entries.append(entry)

        if include_posts and official_available:
            for idx, entry in enumerate(new_official_entries):
                if cancel_ev.is_set():
                    break
                kw = entry["keyword"]
                pct = 20 + int(75 * (idx / max(1, len(new_official_entries))))
                scraper._emit(
                    on_progress,
                    "fetching_trends",
                    f"正在抓取趨勢關鍵字 ({idx + 1}/{len(new_official_entries)})：{kw}",
                    progress_pct=pct,
                )
                kw_page = await context.new_page()
                try:
                    posts = await _scrape_keyword_posts_on_page(
                        kw_page,
                        kw,
                        sort=norm_sort,
                        limit=limit_per_keyword,
                        max_idle=max_idle,
                        cancel_event=cancel_ev,
                        on_progress=on_progress,
                    )
                finally:
                    with contextlib.suppress(Exception):
                        await kw_page.close()

                field_name = "posts_top" if norm_sort == "top" else "posts_recent"
                entry[field_name] = _dedup_posts(posts)
                entry["updated_at"] = _now_iso()

                partial_payload = {
                    "fetched_at": now_str,
                    "official_available": official_available,
                    "keywords": [*new_official_entries, *custom_entries],
                }
                await save_trends_cache(partial_payload)

        final_payload = {
            "fetched_at": now_str,
            "official_available": official_available,
            "keywords": [*new_official_entries, *custom_entries],
        }
        await save_trends_cache(final_payload)
        return final_payload
    finally:
        await scraper._cleanup_browser(context, pw)


async def scrape_keyword_posts_async(
    keyword: str,
    *,
    sort: str = "top",
    limit: int = 10,
    max_idle: int = 5,
    headless: bool = True,
    cancel_event: asyncio.Event | None = None,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """擷取單一關鍵字前 N 篇熱門或最新貼文，並局部更新 latest_trends.json。"""
    valid_kw = config.validate_keyword(keyword)
    norm_sort = sort.strip().lower()
    if norm_sort not in ("top", "recent"):
        raise ValueError("sort 僅允許 top 或 recent")
    if not (1 <= limit <= 50):
        raise ValueError("limit 必須介於 1 至 50")

    pw = None
    context = None
    try:
        pw = await scraper.async_playwright().start()
        scraper._active_playwrights.add(pw)
        context = await scraper._launch_browser_context(
            pw,
            config.BROWSER_PROFILE_DIR,
            headless=headless,
        )
        scraper._active_contexts.add(context)
        page = context.pages[0] if context.pages else await context.new_page()
        posts = await _scrape_keyword_posts_on_page(
            page,
            valid_kw,
            sort=norm_sort,
            limit=limit,
            max_idle=max_idle,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )
        current_cache = load_trends_cache()
        updated_payload = _merge_keyword_posts_into_payload(
            current_cache,
            keyword=valid_kw,
            sort=norm_sort,
            posts=posts,
            source="custom",
        )
        await save_trends_cache(updated_payload)
        return updated_payload
    finally:
        await scraper._cleanup_browser(context, pw)

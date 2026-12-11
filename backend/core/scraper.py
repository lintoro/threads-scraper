"""非同步 Playwright Threads 爬蟲引擎（支援進度回報、取消與獨立互動登入）。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import random
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from playwright.async_api import (
    BrowserContext,
    Page,
    Playwright,
    Response,
    async_playwright,
)
from playwright.async_api import (
    Error as PlaywrightError,
)

from backend.core import config
from backend.core.config import TAIPEI_TZ, validate_username
from backend.core.exporter import (
    CATEGORY_LABELS,
    load_account_payload,
    save_all_formats,
)

TAB_ROUTES: dict[str, dict[str, Any]] = {
    "threads": {"suffix": "", "filter_author": True},
    "replies": {"suffix": "/replies", "filter_author": True},
    "media": {"suffix": "/media", "filter_author": True},
    "reposts": {"suffix": "/reposts", "filter_author": False},
}

ProgressCallback = Callable[..., None]
ConfirmCallback = Callable[[int], Awaitable[bool]]

_active_contexts: set[BrowserContext] = set()
_active_playwrights: set[Playwright] = set()


class BrowserProfileLockedError(RuntimeError):
    """瀏覽器設定檔 (.browser_profile) 已被其他進程鎖定時拋出。"""


class BrowserNotFoundError(RuntimeError):
    """本機找不到可用的 Chrome 或 Edge 瀏覽器時拋出。"""


def parse_date_bound(date_str: str | None, end_of_day: bool = False) -> int | None:
    """將 YYYY-MM-DD 字串轉為台灣時間 (UTC+8) Unix Timestamp。"""
    if not date_str:
        return None
    dt = datetime.strptime(date_str.strip(), "%Y-%m-%d").replace(tzinfo=TAIPEI_TZ)
    if end_of_day:
        dt = dt.replace(hour=23, minute=59, second=59)
    return int(dt.timestamp())


def build_post_record(
    post: dict[str, Any],
    target_username: str,
    category: str,
    filter_author: bool,
    reply_to_url: str | None = None,
) -> dict[str, Any] | None:
    """從單一 Threads post JSON 物件整理標準貼文格式。"""
    user = post.get("user") if isinstance(post.get("user"), dict) else {}
    author = user.get("username") or ""
    code = post.get("code")
    pk = str(post.get("pk") or post.get("id") or "")

    if not (code and pk and author):
        return None
    if filter_author and author.lower() != target_username.lower():
        return None

    caption_obj = post.get("caption") or {}
    text = caption_obj.get("text") if isinstance(caption_obj, dict) else ""

    taken_at = post.get("taken_at")
    published_iso = None
    if isinstance(taken_at, (int, float)):
        published_iso = datetime.fromtimestamp(taken_at, tz=TAIPEI_TZ).isoformat()

    text_info = post.get("text_post_app_info") or {}
    reply_count = text_info.get("direct_reply_count")
    repost_count = text_info.get("repost_count")
    like_count = post.get("like_count")

    # 擷取引用貼文連結
    quoted_post_url = None
    quoted_post = (text_info.get("share_info") or {}).get("quoted_post")
    if isinstance(quoted_post, dict) and quoted_post.get("code"):
        q_user = (quoted_post.get("user") or {}).get("username")
        if q_user:
            quoted_post_url = f"https://www.threads.com/@{q_user}/post/{quoted_post['code']}"

    media_urls: list[str] = []
    img_versions = (post.get("image_versions2") or {}).get("candidates") or []
    if img_versions and isinstance(img_versions, list):
        media_urls.append(img_versions[0].get("url", ""))
    for item in post.get("carousel_media") or []:
        c_imgs = (item.get("image_versions2") or {}).get("candidates") or []
        if c_imgs:
            media_urls.append(c_imgs[0].get("url", ""))
        c_vids = item.get("video_versions") or []
        if c_vids:
            media_urls.append(c_vids[0].get("url", ""))
    vid_versions = post.get("video_versions") or []
    if vid_versions and isinstance(vid_versions, list):
        media_urls.append(vid_versions[0].get("url", ""))

    media_urls = [u for u in dict.fromkeys(media_urls) if u]

    return {
        "id": pk,
        "code": code,
        "category": category,
        "category_label": CATEGORY_LABELS.get(category, category),
        "url": f"https://www.threads.com/@{author}/post/{code}",
        "username": author,
        "published_at": published_iso,
        "timestamp": taken_at,
        "text": text or "",
        "like_count": like_count,
        "reply_count": reply_count,
        "repost_count": repost_count,
        "media_urls": media_urls,
        "reply_to_url": reply_to_url,
        "quoted_post_url": quoted_post_url,
        "is_reply": bool(text_info.get("is_reply")),
    }


def extract_posts_from_json(
    data: Any,
    target_username: str,
    category: str,
    filter_author: bool,
    collected: dict[str, dict[str, Any]],
    thread_roots: dict[str, str] | None = None,
    thread_child_ids: set[str] | None = None,
) -> int:
    """遞迴掃描 Threads SSR 或 GraphQL JSON 結構，擷取貼文並偵測串文與回覆關係。"""
    added = 0
    reply_map: dict[str, str] = {}

    def walk(node: Any) -> None:
        nonlocal added
        if isinstance(node, dict):
            thread_items = node.get("thread_items")
            if isinstance(thread_items, list) and len(thread_items) >= 2:
                first_post = (thread_items[0] or {}).get("post") or {}
                second_post = (thread_items[1] or {}).get("post") or {}
                u1 = ((first_post.get("user") or {}).get("username") or "").lower()
                u2 = ((second_post.get("user") or {}).get("username") or "").lower()
                p1_id = str(first_post.get("pk") or first_post.get("id") or "")
                p1_code = first_post.get("code")

                # 偵測作者自回長串文，並記錄同串自回續篇 ID 供門檻精準計數
                if (
                    thread_roots is not None
                    and u1 == target_username.lower()
                    and u2 == target_username.lower()
                    and p1_id
                    and p1_code
                ):
                    thread_roots[f"{category}:{p1_id}"] = (
                        f"https://www.threads.com/@{target_username}/post/{p1_code}"
                    )
                    if thread_child_ids is not None:
                        for ti in thread_items[1:]:
                            tp = (ti or {}).get("post") or {}
                            tu = ((tp.get("user") or {}).get("username") or "").lower()
                            tp_id = str(tp.get("pk") or tp.get("id") or "")
                            if tu == target_username.lower() and tp_id and tp_id != p1_id:
                                thread_child_ids.add(tp_id)

                # 記錄回覆對象連結 (供 /replies 分頁使用)
                if category == "replies" and p1_code and u1:
                    parent_url = f"https://www.threads.com/@{u1}/post/{p1_code}"
                    for ti in thread_items[1:]:
                        tp = (ti or {}).get("post") or {}
                        tp_id = str(tp.get("pk") or tp.get("id") or "")
                        if tp_id:
                            reply_map.setdefault(tp_id, parent_url)

            post = node.get("post") if isinstance(node.get("post"), dict) else node
            pk = str(post.get("pk") or post.get("id") or "")
            record = build_post_record(
                post,
                target_username,
                category=category,
                filter_author=filter_author,
                reply_to_url=reply_map.get(pk),
            )
            if record:
                key = f"{category}:{record['id']}"
                if key not in collected:
                    collected[key] = record
                    added += 1

            for v in node.values():
                if isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    walk(item)

    walk(data)
    return added


def filter_by_date(
    collected: dict[str, dict[str, Any]],
    since_ts: int | None,
    until_ts: int | None,
) -> dict[str, dict[str, Any]]:
    """依據時間範圍過濾貼文，timestamp 為 None 時略過。"""
    if since_ts is None and until_ts is None:
        return collected
    filtered: dict[str, dict[str, Any]] = {}
    for key, post in collected.items():
        ts = post.get("timestamp")
        if ts is None:
            continue
        if since_ts is not None and ts < since_ts:
            continue
        if until_ts is not None and ts > until_ts:
            continue
        filtered[key] = post
    return filtered


_CATEGORY_PRIORITY: dict[str, int] = {
    "threads": 0,
    "replies": 1,
    "media": 2,
    "reposts": 3,
}


def deduplicate_cross_categories(
    collected: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """跨分類去重：依 串文 > 回覆 > 影音內容 > 轉發 優先序合併相同貼文 ID。"""
    by_post_id: dict[str, tuple[str, dict[str, Any]]] = {}
    for key, post in collected.items():
        post_id = str(post.get("id") or "")
        if not post_id:
            by_post_id[key] = (key, post)
            continue

        existing = by_post_id.get(post_id)
        if existing is None:
            by_post_id[post_id] = (key, post)
            continue

        _cur_key, cur_post = existing
        cur_prio = _CATEGORY_PRIORITY.get(str(cur_post.get("category") or ""), 99)
        new_prio = _CATEGORY_PRIORITY.get(str(post.get("category") or ""), 99)
        if new_prio < cur_prio:
            merged_media = list(
                dict.fromkeys([*(post.get("media_urls") or []), *(cur_post.get("media_urls") or [])])
            )
            winner = dict(post)
            winner["media_urls"] = merged_media
            by_post_id[post_id] = (key, winner)
        else:
            merged_media = list(
                dict.fromkeys([*(cur_post.get("media_urls") or []), *(post.get("media_urls") or [])])
            )
            cur_post["media_urls"] = merged_media

    return {k: v for k, v in by_post_id.values()}


def _count_effective_posts(
    collected: dict[str, dict[str, Any]],
    thread_roots: dict[str, str],
    thread_child_ids: set[str],
    exclude_ids: set[str] | None = None,
) -> int:
    """計算扣除跨分類重複、同串自回續篇及既有快取 ID 後之有效獨立貼文數。"""
    unique_ids = {str(p["id"]) for p in collected.values() if p.get("id")}
    root_ids = {k.split(":", 1)[-1] for k in thread_roots}
    non_root_children = thread_child_ids - root_ids
    effective = unique_ids - non_root_children
    if exclude_ids:
        effective = effective - exclude_ids
    return len(effective)


def merge_posts_with_cache(
    existing_posts: list[dict[str, Any]],
    new_posts: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """合併舊快取貼文與新擷取貼文，保留已展開長串文並更新互動數據後跨分類去重。"""
    merged: dict[str, dict[str, Any]] = {}
    old_by_id: dict[str, dict[str, Any]] = {}
    for item in existing_posts:
        pid = str(item.get("id") or "")
        if not pid:
            continue
        cat = str(item.get("category") or "threads")
        copy_item = dict(item)
        merged[f"{cat}:{pid}"] = copy_item
        old_by_id[pid] = copy_item

    for key, new_item in new_posts.items():
        pid = str(new_item.get("id") or "")
        old_item = old_by_id.get(pid) if pid else None
        if (
            old_item is not None
            and (old_item.get("thread_parts_count") or 1) > 1
            and (new_item.get("thread_parts_count") or 1) <= 1
        ):
            preserved = dict(new_item)
            preserved["text"] = old_item.get("text") or new_item.get("text") or ""
            preserved["thread_parts_count"] = old_item["thread_parts_count"]
            preserved["media_urls"] = list(
                dict.fromkeys([*(old_item.get("media_urls") or []), *(new_item.get("media_urls") or [])])
            )
            merged[key] = preserved
        else:
            merged[key] = dict(new_item)

    return deduplicate_cross_categories(merged)


def _emit(
    on_progress: ProgressCallback | None,
    stage: str,
    message: str,
    *,
    level: str = "info",
    current_tab: str | None = None,
    loaded_count: int | None = None,
    oldest_ts: int | None = None,
    progress_pct: int | None = None,
) -> None:
    """安全呼叫進度回報回呼函式。"""
    if on_progress is None:
        return
    with contextlib.suppress(TypeError, ValueError, RuntimeError):
        on_progress(
            stage,
            message,
            level=level,
            current_tab=current_tab,
            loaded_count=loaded_count,
            oldest_ts=oldest_ts,
            progress_pct=progress_pct,
        )


async def _sleep_interruptible(seconds: float, cancel_event: asyncio.Event) -> bool:
    """可被 cancel_event 立即喚醒的等待；若已被取消則回傳 True。"""
    if cancel_event.is_set():
        return True
    try:
        await asyncio.wait_for(cancel_event.wait(), timeout=max(0.0, seconds))
        return True
    except TimeoutError:
        return cancel_event.is_set()


async def _drain_pending_tasks(pending_tasks: set[asyncio.Task[Any]], timeout: float = 2.0) -> None:
    """等待背景攔截任務完成並取消超時任務，避免迭代期間修改字典。"""
    if not pending_tasks:
        return
    snapshot = list(pending_tasks)
    _, still_pending = await asyncio.wait(snapshot, timeout=timeout)
    for task in still_pending:
        task.cancel()
    if still_pending:
        await asyncio.gather(*still_pending, return_exceptions=True)


def _attach_json_response_listener(
    page: Page,
    *,
    url_keywords: tuple[str, ...],
    username: str,
    category: str,
    filter_author: bool,
    collected: dict[str, dict[str, Any]],
    thread_roots: dict[str, str] | None,
    pending_tasks: set[asyncio.Task[Any]],
    thread_child_ids: set[str] | None = None,
) -> Callable[[Response], None]:
    """掛載非同步回應攔截器並追蹤背景解析任務。"""

    async def _process_response(response: Response) -> None:
        with contextlib.suppress(
            asyncio.CancelledError,
            PlaywrightError,
            json.JSONDecodeError,
            TypeError,
            ValueError,
            KeyError,
        ):
            body_text = await response.text()
            for line in body_text.splitlines():
                line = line.strip()
                if line.startswith("{"):
                    extract_posts_from_json(
                        json.loads(line),
                        username,
                        category,
                        filter_author,
                        collected,
                        thread_roots,
                        thread_child_ids,
                    )

    def _on_response(response: Response) -> None:
        url = response.url
        if response.status != 200 or not any(kw in url for kw in url_keywords):
            return
        try:
            task = asyncio.create_task(_process_response(response))
        except RuntimeError:
            return
        pending_tasks.add(task)
        task.add_done_callback(pending_tasks.discard)

    page.on("response", _on_response)
    return _on_response


async def _parse_initial_ssr_scripts(
    page: Page,
    target_username: str,
    category: str,
    filter_author: bool,
    collected: dict[str, dict[str, Any]],
    thread_roots: dict[str, str] | None = None,
    thread_child_ids: set[str] | None = None,
) -> int:
    """解析頁面初始 HTML 中內嵌的 JSON 資料 (<script type="application/json">)。"""
    added = 0
    scripts = await page.locator('script[type="application/json"]').all_inner_texts()
    for raw in scripts:
        if "thread_items" not in raw and "caption" not in raw:
            continue
        try:
            payload = json.loads(raw)
            added += extract_posts_from_json(
                payload,
                target_username,
                category,
                filter_author,
                collected,
                thread_roots,
                thread_child_ids,
            )
        except json.JSONDecodeError:
            continue
    return added


def _oldest_timestamp(collected: dict[str, dict[str, Any]], category: str | None = None) -> int | None:
    """取得已蒐集貼文中最舊的 timestamp。"""
    timestamps = [
        int(p["timestamp"])
        for p in collected.values()
        if p.get("timestamp") is not None and (category is None or p.get("category") == category)
    ]
    return min(timestamps) if timestamps else None


async def _launch_browser_context(
    pw: Playwright,
    user_data_dir: Path,
    *,
    headless: bool = False,
) -> BrowserContext:
    """優先使用本機 Chrome，若無則退回 Edge；絕不吞掉 ProcessSingleton 鎖定錯誤。"""
    user_data_dir.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    for channel in ("chrome", "msedge"):
        try:
            return await pw.chromium.launch_persistent_context(
                user_data_dir=str(user_data_dir),
                channel=channel,
                headless=headless,
                viewport={"width": 1280, "height": 900},
            )
        except Exception as exc:
            last_err = exc
            msg = str(exc)
            if "ProcessSingleton" in msg or "profile is already in use" in msg:
                raise BrowserProfileLockedError(
                    "偵測到 .browser_profile 正在被另一個瀏覽器視窗使用。"
                    "請先關閉先前回合開啟的 Chrome / Edge 視窗，再重試一次。"
                ) from exc
            continue

    raise BrowserNotFoundError(
        f"找不到本機 Google Chrome 或 Microsoft Edge 瀏覽器，請先安裝後再試。（{last_err}）"
    ) from last_err


async def _cleanup_browser(context: BrowserContext | None, pw: Playwright | None) -> None:
    """安全關閉單一 BrowserContext 與 Playwright 實例並移除追蹤紀錄。"""
    if context is not None:
        _active_contexts.discard(context)
        with contextlib.suppress(PlaywrightError, RuntimeError, OSError):
            await context.close()
    if pw is not None:
        _active_playwrights.discard(pw)
        with contextlib.suppress(PlaywrightError, RuntimeError, OSError):
            await pw.stop()


async def close_active_browsers(timeout: float = 3.0) -> None:
    """於應用程式關閉時限時強制清理所有殘留的 Playwright 瀏覽器實例。"""
    contexts = list(_active_contexts)
    playwrights = list(_active_playwrights)
    _active_contexts.clear()
    _active_playwrights.clear()
    if not contexts and not playwrights:
        return

    async def _shutdown_all() -> None:
        for ctx in contexts:
            with contextlib.suppress(PlaywrightError, RuntimeError, OSError):
                await ctx.close()
        for pw in playwrights:
            with contextlib.suppress(PlaywrightError, RuntimeError, OSError):
                await pw.stop()

    with contextlib.suppress(TimeoutError, PlaywrightError, RuntimeError, OSError):
        await asyncio.wait_for(_shutdown_all(), timeout=timeout)


async def _scrape_single_tab(
    page: Page,
    username: str,
    category: str,
    collected: dict[str, dict[str, Any]],
    thread_roots: dict[str, str],
    since_ts: int | None,
    max_idle: int,
    since_label: str | None,
    cancel_event: asyncio.Event,
    on_progress: ProgressCallback,
    pct_start: int,
    pct_end: int,
    confirm_threshold: int = 500,
    next_confirm_at: int | None = None,
    on_confirm: ConfirmCallback | None = None,
    thread_child_ids: set[str] | None = None,
    deduct_thread_children: bool = False,
    mode: str = "overwrite",
    known_all_ids: set[str] | None = None,
    existing_latest_ts: int | None = None,
) -> tuple[int | None, bool]:
    """擷取單一分頁（串文 / 回覆 / 影音內容 / 轉發），回傳 (下次確認門檻, 是否由使用者選擇停止)。"""
    cfg = TAB_ROUTES[category]
    filter_author = bool(cfg["filter_author"])
    target_url = f"https://www.threads.com/@{username}{cfg['suffix']}"
    label = CATEGORY_LABELS[category]
    pending_tasks: set[asyncio.Task[Any]] = set()
    user_stopped = False
    child_ids_ref = thread_child_ids if thread_child_ids is not None else set()
    count_child_ids = child_ids_ref if deduct_thread_children else set()
    exclude_ids = known_all_ids if mode == "backfill" else None

    listener = _attach_json_response_listener(
        page,
        url_keywords=("graphql", "/api/"),
        username=username,
        category=category,
        filter_author=filter_author,
        collected=collected,
        thread_roots=thread_roots,
        pending_tasks=pending_tasks,
        thread_child_ids=child_ids_ref,
    )
    try:
        _emit(
            on_progress,
            "scraping_tab",
            f"正在擷取 [{label}]：{target_url}",
            current_tab=category,
            loaded_count=len(collected),
            oldest_ts=_oldest_timestamp(collected, category),
            progress_pct=pct_start,
        )
        await page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
        if await _sleep_interruptible(3.0, cancel_event):
            return next_confirm_at, user_stopped

        await _parse_initial_ssr_scripts(
            page,
            username,
            category,
            filter_author,
            collected,
            thread_roots,
            child_ids_ref,
        )
        tab_count = sum(1 for p in collected.values() if p.get("category") == category)
        _emit(
            on_progress,
            "scraping_tab",
            f"[{label}] 初始載入 {tab_count} 篇，開始向下捲動...",
            current_tab=category,
            loaded_count=len(collected),
            oldest_ts=_oldest_timestamp(collected, category),
            progress_pct=pct_start,
        )

        idle_rounds = 0
        scroll_step = 0
        while idle_rounds < max_idle and not cancel_event.is_set():
            before_count = sum(1 for p in collected.values() if p.get("category") == category)
            # 依 AGENTS.md 守則 1：必須直接捲動到底部再於無新資料時回彈觸底
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            if await _sleep_interruptible(random.uniform(2.5, 4.0), cancel_event):
                break

            after_count = sum(1 for p in collected.values() if p.get("category") == category)
            if after_count == before_count:
                await page.evaluate("window.scrollBy(0, -400)")
                if await _sleep_interruptible(0.5, cancel_event):
                    break
                await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                if await _sleep_interruptible(1.5, cancel_event):
                    break
                after_count = sum(1 for p in collected.values() if p.get("category") == category)

            scroll_step += 1
            step_pct = min(pct_end - 1, pct_start + scroll_step) if pct_end > pct_start else pct_start

            if after_count > before_count:
                idle_rounds = 0
                oldest_tab_ts = _oldest_timestamp(collected, category)
                _emit(
                    on_progress,
                    "scraping_tab",
                    f"[{label}] 已擷取 {after_count} 篇...",
                    current_tab=category,
                    loaded_count=len(collected),
                    oldest_ts=oldest_tab_ts,
                    progress_pct=step_pct,
                )
                if mode == "incremental" and known_all_ids and after_count >= 6:
                    sorted_posts = sorted(
                        [
                            p
                            for p in collected.values()
                            if p.get("category") == category and p.get("timestamp")
                        ],
                        key=lambda x: x["timestamp"],
                        reverse=True,
                    )
                    bottom_five = sorted_posts[-5:]
                    if len(bottom_five) >= 5 and all(
                        (str(p.get("id")) in known_all_ids)
                        or (existing_latest_ts is not None and p["timestamp"] <= existing_latest_ts)
                        for p in bottom_five
                    ):
                        _emit(
                            on_progress,
                            "scraping_tab",
                            f"[{label}] 已銜接上次快取記錄，提早停止捲動。",
                            current_tab=category,
                            loaded_count=len(collected),
                            oldest_ts=oldest_tab_ts,
                            progress_pct=pct_end,
                        )
                        break

                if since_ts is not None and after_count >= 10:
                    sorted_ts = sorted(
                        [
                            p["timestamp"]
                            for p in collected.values()
                            if p.get("category") == category and p.get("timestamp")
                        ],
                        reverse=True,
                    )
                    if len(sorted_ts) >= 6 and all(t < since_ts for t in sorted_ts[-6:]):
                        _emit(
                            on_progress,
                            "scraping_tab",
                            f"[{label}] 已捲動至起始日期 {since_label} 之前，提早停止。",
                            current_tab=category,
                            loaded_count=len(collected),
                            oldest_ts=oldest_tab_ts,
                            progress_pct=pct_end,
                        )
                        break
            else:
                idle_rounds += 1
                _emit(
                    on_progress,
                    "scraping_tab",
                    f"[{label}] 本輪未發現新貼文 ({idle_rounds}/{max_idle})...",
                    current_tab=category,
                    loaded_count=len(collected),
                    oldest_ts=_oldest_timestamp(collected, category),
                    progress_pct=step_pct,
                )

            if (
                next_confirm_at is not None
                and on_confirm is not None
                and not cancel_event.is_set()
                and _count_effective_posts(collected, thread_roots, count_child_ids, exclude_ids)
                >= next_confirm_at
            ):
                await _drain_pending_tasks(pending_tasks, timeout=2.0)
                eff_count = _count_effective_posts(
                    collected, thread_roots, count_child_ids, exclude_ids
                )
                if eff_count >= next_confirm_at:
                    _emit(
                        on_progress,
                        "waiting_confirm",
                        f"已擷取 {eff_count} 則獨立貼文，等待確認是否繼續...",
                        current_tab=category,
                        loaded_count=eff_count,
                        oldest_ts=_oldest_timestamp(collected, category),
                        progress_pct=step_pct,
                    )
                    should_continue = await on_confirm(eff_count)
                    if should_continue:
                        next_confirm_at = eff_count + confirm_threshold
                    else:
                        user_stopped = True
                        break
    finally:
        with contextlib.suppress(PlaywrightError, RuntimeError):
            page.remove_listener("response", listener)
        await _drain_pending_tasks(pending_tasks, timeout=2.0)

    return next_confirm_at, user_stopped


async def _expand_thread_chains(
    page: Page,
    username: str,
    collected: dict[str, dict[str, Any]],
    thread_roots: dict[str, str],
    cancel_event: asyncio.Event,
    on_progress: ProgressCallback,
) -> None:
    """造訪偵測到的長串文起點頁面，抓齊作者續篇並合併為完整長文。"""
    targets = [(key, url) for key, url in thread_roots.items() if key in collected]
    if not targets:
        return

    _emit(
        on_progress,
        "expanding_threads",
        f"偵測到 {len(targets)} 篇長串文，開始展開擷取完整分段內容...",
        loaded_count=len(collected),
        progress_pct=70,
    )
    for idx, (root_key, root_url) in enumerate(targets, start=1):
        if cancel_event.is_set():
            break
        pct = 70 + int(25 * (idx / len(targets)))
        _emit(
            on_progress,
            "expanding_threads",
            f"({idx}/{len(targets)}) 展開串文：{root_url}",
            loaded_count=len(collected),
            progress_pct=pct,
        )
        detail_posts: dict[str, dict[str, Any]] = {}
        pending_tasks: set[asyncio.Task[Any]] = set()
        listener = _attach_json_response_listener(
            page,
            url_keywords=("graphql",),
            username=username,
            category="threads",
            filter_author=True,
            collected=detail_posts,
            thread_roots=None,
            pending_tasks=pending_tasks,
        )
        try:
            await page.goto(root_url, wait_until="domcontentloaded", timeout=60000)
            if await _sleep_interruptible(2.5, cancel_event):
                break
            await _parse_initial_ssr_scripts(page, username, "threads", True, detail_posts)
            for _ in range(2):
                if cancel_event.is_set():
                    break
                await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                if await _sleep_interruptible(1.5, cancel_event):
                    break
        except (PlaywrightError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
            _emit(
                on_progress,
                "expanding_threads",
                f"展開串文失敗：{exc}",
                level="warn",
                loaded_count=len(collected),
                progress_pct=pct,
            )
            if page.is_closed():
                break
        finally:
            with contextlib.suppress(PlaywrightError, RuntimeError):
                page.remove_listener("response", listener)
            await _drain_pending_tasks(pending_tasks, timeout=2.0)

        root_post = collected.get(root_key)
        if not root_post:
            continue
        root_ts = root_post.get("timestamp") or 0
        parts = sorted(
            [p for p in detail_posts.values() if (p.get("timestamp") or 0) >= root_ts],
            key=lambda x: x.get("timestamp") or 0,
        )
        if len(parts) > 1:
            merged_texts = [p["text"].strip() for p in parts if p.get("text")]
            merged_media: list[str] = []
            for p in parts:
                merged_media.extend(p.get("media_urls") or [])
            root_post["text"] = "\n\n---\n\n".join(merged_texts)
            root_post["media_urls"] = list(dict.fromkeys(merged_media))
            root_post["thread_parts_count"] = len(parts)

            cat = root_post["category"]
            for p in parts[1:]:
                if p["id"] != root_post["id"]:
                    collected.pop(f"{cat}:{p['id']}", None)


async def run_interactive_login(
    cancel_event: asyncio.Event,
    on_progress: ProgressCallback,
    timeout_sec: int = 600,
) -> None:
    """開啟有頭瀏覽器前往 Threads 首頁供使用者手動登入，直到關窗、取消或逾時。"""
    _emit(on_progress, "launching_browser", "正在開啟 Threads 登入視窗...", progress_pct=0)
    pw = await async_playwright().start()
    _active_playwrights.add(pw)

    context: BrowserContext | None = None
    try:
        context = await _launch_browser_context(pw, config.BROWSER_PROFILE_DIR, headless=False)
        _active_contexts.add(context)

        closed_event = asyncio.Event()
        context.on("close", lambda *_: closed_event.set())

        page = context.pages[0] if context.pages else await context.new_page()
        try:
            await page.goto("https://www.threads.com/", wait_until="domcontentloaded", timeout=60000)
        except PlaywrightError:
            pass

        if not closed_event.is_set() and not cancel_event.is_set():
            _emit(
                on_progress,
                "waiting_login",
                "請於開啟的瀏覽器視窗完成 Threads 登入，完成後請直接關閉視窗（或按取消結束）。",
                progress_pct=0,
            )
            cancel_task = asyncio.create_task(cancel_event.wait())
            close_task = asyncio.create_task(closed_event.wait())
            try:
                done, pending = await asyncio.wait(
                    {cancel_task, close_task},
                    timeout=timeout_sec,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

                if not done:
                    _emit(
                        on_progress,
                        "waiting_login",
                        "登入視窗等待逾時，正在自動關閉...",
                        level="warn",
                        progress_pct=0,
                    )
                elif cancel_event.is_set():
                    _emit(
                        on_progress,
                        "waiting_login",
                        "已取消登入流程，正在關閉瀏覽器...",
                        level="warn",
                        progress_pct=0,
                    )
            except PlaywrightError:
                pass
    finally:
        await _cleanup_browser(context, pw)

    _emit(on_progress, "done", "登入視窗已關閉。", progress_pct=0)


async def scrape_account_async(
    username: str,
    tabs: list[str],
    since: str | None,
    until: str | None,
    expand_threads: bool,
    max_idle: int,
    cancel_event: asyncio.Event,
    on_progress: ProgressCallback,
    output_base: Path | None = None,
    wait_for_ready: Callable[[], Awaitable[None]] | None = None,
    headless: bool = True,
    confirm_threshold: int = 500,
    on_confirm: ConfirmCallback | None = None,
    mode: Literal["overwrite", "incremental", "backfill"] = "overwrite",
    force_skip_expand_event: asyncio.Event | None = None,
) -> dict[str, Any]:
    """非同步執行指定 Threads 帳號爬取任務並匯出多格式檔案。"""
    safe_user = validate_username(username)
    normalized_tabs = [t for t in dict.fromkeys(tabs) if t in TAB_ROUTES] or ["threads"]
    since_ts = parse_date_bound(since, end_of_day=False)
    until_ts = parse_date_bound(until, end_of_day=True)
    target_output = output_base if output_base is not None else (
        config.DATA_DIR / safe_user / f"threads_{safe_user}.json"
    )

    existing_posts: list[dict[str, Any]] = []
    known_all_ids: set[str] = set()
    existing_latest_ts: int | None = None
    expanded_by_id: dict[str, dict[str, Any]] = {}
    if mode in ("incremental", "backfill"):
        try:
            old_payload = load_account_payload(safe_user)
            existing_posts = list(old_payload.get("posts") or [])
            known_all_ids = {str(p["id"]) for p in existing_posts if p.get("id")}
            ts_values = [
                int(p["timestamp"])
                for p in existing_posts
                if isinstance(p.get("timestamp"), (int, float))
            ]
            if ts_values:
                existing_latest_ts = max(ts_values)
            expanded_by_id = {
                str(p["id"]): p
                for p in existing_posts
                if p.get("id") and (p.get("thread_parts_count") or 1) > 1
            }
        except (FileNotFoundError, ValueError, OSError):
            existing_posts = []

    _emit(
        on_progress,
        "launching_browser",
        f"正在啟動瀏覽器準備擷取 @{safe_user}...",
        progress_pct=5,
    )
    pw = await async_playwright().start()
    _active_playwrights.add(pw)

    context: BrowserContext | None = None
    browser_launched = False
    collected: dict[str, dict[str, Any]] = {}
    thread_roots: dict[str, str] = {}
    thread_child_ids: set[str] = set()
    cancelled = False
    page_closed = False

    next_confirm_at: int | None = (
        confirm_threshold if (confirm_threshold > 0 and on_confirm is not None) else None
    )

    try:
        context = await _launch_browser_context(pw, config.BROWSER_PROFILE_DIR, headless=headless)
        _active_contexts.add(context)
        browser_launched = True

        context_closed = asyncio.Event()
        context.on("close", lambda *_: context_closed.set())

        page = context.pages[0] if context.pages else await context.new_page()

        if wait_for_ready is not None:
            try:
                await page.goto(
                    f"https://www.threads.com/@{safe_user}",
                    wait_until="domcontentloaded",
                    timeout=60000,
                )
                await _sleep_interruptible(3.0, cancel_event)
                await wait_for_ready()
            except PlaywrightError as exc:
                cancelled = True
                page_closed = True
                _emit(
                    on_progress,
                    "scraping_tab",
                    f"瀏覽器視窗已關閉：{exc}",
                    level="warn",
                )

        will_expand = expand_threads and "threads" in normalized_tabs
        tab_end_pct = 70 if will_expand else 90
        tab_span = tab_end_pct - 10
        total_tabs = len(normalized_tabs)

        if not cancelled and not page_closed and not context_closed.is_set():
            for idx, tab in enumerate(normalized_tabs):
                if cancel_event.is_set() or context_closed.is_set():
                    cancelled = True
                    page_closed = context_closed.is_set()
                    break
                pct_start = 10 + int(tab_span * (idx / total_tabs))
                pct_end = 10 + int(tab_span * ((idx + 1) / total_tabs))
                try:
                    next_confirm_at, user_stopped = await _scrape_single_tab(
                        page=page,
                        username=safe_user,
                        category=tab,
                        collected=collected,
                        thread_roots=thread_roots,
                        since_ts=since_ts,
                        max_idle=max_idle,
                        since_label=since,
                        cancel_event=cancel_event,
                        on_progress=on_progress,
                        pct_start=pct_start,
                        pct_end=pct_end,
                        confirm_threshold=confirm_threshold,
                        next_confirm_at=next_confirm_at,
                        on_confirm=on_confirm,
                        thread_child_ids=thread_child_ids,
                        deduct_thread_children=will_expand,
                        mode=mode,
                        known_all_ids=known_all_ids,
                        existing_latest_ts=existing_latest_ts,
                    )
                    if user_stopped:
                        cancelled = True
                        break
                except PlaywrightError as exc:
                    cancelled = True
                    page_closed = True
                    _emit(
                        on_progress,
                        "scraping_tab",
                        f"偵測到瀏覽器視窗已關閉或中斷，將儲存已擷取資料：{exc}",
                        level="warn",
                        current_tab=tab,
                        loaded_count=len(collected),
                    )
                    break

        if cancel_event.is_set():
            cancelled = True

        final_posts = filter_by_date(collected, since_ts, until_ts)
        before_dedup = len(final_posts)
        final_posts = deduplicate_cross_categories(final_posts)
        removed_dups = before_dedup - len(final_posts)
        if removed_dups > 0:
            _emit(
                on_progress,
                "exporting",
                f"已自動排除跨分類重複貼文 {removed_dups} 篇，保留 {len(final_posts)} 篇。",
                loaded_count=len(final_posts),
            )

        if expanded_by_id:
            skipped_expand = 0
            for key, post in list(final_posts.items()):
                pid = str(post.get("id") or "")
                old_expanded = expanded_by_id.get(pid)
                if old_expanded is not None and key in thread_roots:
                    post["text"] = old_expanded.get("text") or post.get("text") or ""
                    post["thread_parts_count"] = old_expanded["thread_parts_count"]
                    post["media_urls"] = list(
                        dict.fromkeys([*(old_expanded.get("media_urls") or []), *(post.get("media_urls") or [])])
                    )
                    thread_roots.pop(key, None)
                    skipped_expand += 1
            if skipped_expand > 0:
                _emit(
                    on_progress,
                    "expanding_threads",
                    f"已跳過 {skipped_expand} 篇曾展開過的舊長串文（直接沿用快取合併內容）。",
                    loaded_count=len(final_posts),
                )

        skip_expand = force_skip_expand_event is not None and force_skip_expand_event.is_set()
        if will_expand and not skip_expand and not page_closed and not page.is_closed():
            expand_cancel = (
                force_skip_expand_event
                if force_skip_expand_event is not None
                else asyncio.Event()
            )
            try:
                await _expand_thread_chains(
                    page=page,
                    username=safe_user,
                    collected=final_posts,
                    thread_roots=thread_roots,
                    cancel_event=expand_cancel,
                    on_progress=on_progress,
                )
            except PlaywrightError as exc:
                _emit(
                    on_progress,
                    "expanding_threads",
                    f"串文展開期間瀏覽器已關閉，將直接儲存已取得資料：{exc}",
                    level="warn",
                    loaded_count=len(final_posts),
                )

        if mode in ("incremental", "backfill") and existing_posts:
            final_posts = merge_posts_with_cache(existing_posts, final_posts)

        _emit(
            on_progress,
            "exporting",
            f"正在寫入檔案（符合條件共 {len(final_posts)} 篇）...",
            loaded_count=len(final_posts),
            progress_pct=95,
        )
        paths = save_all_formats(target_output, safe_user, final_posts)
        _emit(
            on_progress,
            "done",
            f"{'已停止並儲存' if cancelled else '完成'}！符合條件共 {len(final_posts)} 篇。",
            loaded_count=len(final_posts),
            progress_pct=100,
        )
        return {
            "username": safe_user,
            "total_posts": len(final_posts),
            "paths": {fmt: str(p) for fmt, p in paths.items()},
            "cancelled": cancelled,
        }
    except asyncio.CancelledError:
        cancelled = True
        if browser_launched:
            final_posts = deduplicate_cross_categories(
                filter_by_date(collected, since_ts, until_ts)
            )
            if mode in ("incremental", "backfill") and existing_posts:
                final_posts = merge_posts_with_cache(existing_posts, final_posts)
            paths = save_all_formats(target_output, safe_user, final_posts)
            return {
                "username": safe_user,
                "total_posts": len(final_posts),
                "paths": {fmt: str(p) for fmt, p in paths.items()},
                "cancelled": True,
            }
        raise
    finally:
        await _cleanup_browser(context, pw)

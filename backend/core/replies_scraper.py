"""單篇脆文回應深度爬蟲模組（支援排序切換、1~2 層級收斂與防風控熔斷）。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import random
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, Response

from backend.core import config, exporter, scraper


def _engagement_rank(post: dict[str, Any]) -> int:
    """計算回應互動熱度，用於 depth=2 子串挑選排序。"""
    likes = int(post.get("like_count") or 0)
    replies = int(post.get("reply_count") or 0)
    reposts = int(post.get("repost_count") or 0)
    return likes + replies * 3 + reposts * 2


def _make_reply_record(
    post: dict[str, Any],
    *,
    depth: int,
    parent_id: str,
    parent_code: str,
    parent_username: str,
    has_child_replies: bool = False,
) -> dict[str, Any] | None:
    """將單一 Threads post 物件轉為含樹狀層級資訊的標準回應紀錄。"""
    reply_to_url = (
        f"https://www.threads.com/@{parent_username}/post/{parent_code}"
        if parent_username and parent_code
        else None
    )
    record = scraper.build_post_record(
        post,
        target_username=parent_username or "",
        category="replies",
        filter_author=False,
        reply_to_url=reply_to_url,
    )
    if record is None:
        return None

    reply_count = int(record.get("reply_count") or 0)
    record["depth"] = depth
    record["parent_id"] = parent_id
    record["parent_code"] = parent_code
    record["reply_to_username"] = parent_username
    record["has_child_replies"] = bool(has_child_replies or reply_count > 0)
    record["is_reply"] = True
    return record


def extract_replies_from_json(
    data: Any,
    *,
    target_post_code: str,
    parent_id: str,
    parent_code: str,
    parent_username: str,
    depth: int,
    max_depth: int,
    collected_replies: dict[str, dict[str, Any]],
    root_post_holder: dict[str, dict[str, Any] | None] | None = None,
    seen_codes: set[str] | None = None,
) -> int:
    """從 Threads SSR / GraphQL JSON 擷取主貼文與回應樹節點（自動去重並過濾主貼文）。"""
    added = 0
    if seen_codes is None:
        seen_codes = {str(r.get("code")) for r in collected_replies.values() if r.get("code")}

    def _maybe_update_root(post_obj: dict[str, Any]) -> bool:
        code = str(post_obj.get("code") or "")
        if code != target_post_code:
            return False
        if root_post_holder is not None:
            existing = root_post_holder.get("post")
            built = scraper.build_post_record(
                post_obj,
                target_username=parent_username,
                category="threads",
                filter_author=False,
            )
            if built and (existing is None or not existing.get("text")):
                root_post_holder["post"] = built
        return True

    def _add_reply(
        post_obj: dict[str, Any],
        *,
        item_depth: int,
        item_parent_id: str,
        item_parent_code: str,
        item_parent_user: str,
        has_children: bool = False,
    ) -> dict[str, Any] | None:
        nonlocal added
        code = str(post_obj.get("code") or "")
        if not code or code == target_post_code or code == item_parent_code:
            return None
        record = _make_reply_record(
            post_obj,
            depth=item_depth,
            parent_id=item_parent_id,
            parent_code=item_parent_code,
            parent_username=item_parent_user,
            has_child_replies=has_children,
        )
        if record is None:
            return None
        rid = str(record["id"])
        if rid in collected_replies or code in seen_codes:
            existing = collected_replies.get(rid)
            if existing is not None and has_children:
                existing["has_child_replies"] = True
            return existing
        collected_replies[rid] = record
        seen_codes.add(code)
        added += 1
        return record

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            thread_items = node.get("thread_items")
            if isinstance(thread_items, list) and thread_items:
                posts_in_chain: list[dict[str, Any]] = []
                for ti in thread_items:
                    if isinstance(ti, dict) and isinstance(ti.get("post"), dict):
                        posts_in_chain.append(ti["post"])

                if posts_in_chain:
                    first = posts_in_chain[0]
                    first_code = str(first.get("code") or "")
                    first_id = str(first.get("pk") or first.get("id") or first_code)
                    first_user = str((first.get("user") or {}).get("username") or "")

                    if parent_code and parent_code != target_post_code and any(
                        str(p.get("code") or "") == parent_code for p in posts_in_chain
                    ):
                        # 子回覆頁的 thread_items 常包含 [root, parent, child...] 祖先鏈
                        parent_idx = next(
                            i for i, p in enumerate(posts_in_chain)
                            if str(p.get("code") or "") == parent_code
                        )
                        for p in posts_in_chain[:parent_idx]:
                            _maybe_update_root(p)
                        for sub in posts_in_chain[parent_idx + 1:]:
                            if not _maybe_update_root(sub):
                                _add_reply(
                                    sub,
                                    item_depth=depth,
                                    item_parent_id=parent_id,
                                    item_parent_code=parent_code,
                                    item_parent_user=parent_username,
                                )
                    elif _maybe_update_root(first):
                        for sub in posts_in_chain[1:]:
                            if not _maybe_update_root(sub):
                                _add_reply(
                                    sub,
                                    item_depth=1,
                                    item_parent_id=first_id or parent_id,
                                    item_parent_code=target_post_code,
                                    item_parent_user=first_user or parent_username,
                                )
                    elif first_code == parent_code:
                        for sub in posts_in_chain[1:]:
                            _add_reply(
                                sub,
                                item_depth=depth,
                                item_parent_id=parent_id,
                                item_parent_code=parent_code,
                                item_parent_user=parent_username,
                            )
                    else:
                        has_inline_children = len(posts_in_chain) >= 2
                        first_rec = _add_reply(
                            first,
                            item_depth=depth,
                            item_parent_id=parent_id,
                            item_parent_code=parent_code,
                            item_parent_user=parent_username,
                            has_children=has_inline_children,
                        )
                        if depth == 1 and max_depth >= 2 and has_inline_children:
                            p_id = str((first_rec or {}).get("id") or first_id)
                            p_code = str((first_rec or {}).get("code") or first_code)
                            p_user = str((first_rec or {}).get("username") or first_user)
                            for sub in posts_in_chain[1:]:
                                _add_reply(
                                    sub,
                                    item_depth=2,
                                    item_parent_id=p_id,
                                    item_parent_code=p_code,
                                    item_parent_user=p_user,
                                )
                for k, v in node.items():
                    if k != "thread_items" and isinstance(v, (dict, list)):
                        walk(v)
                return

            post = node.get("post") if isinstance(node.get("post"), dict) else node
            if (
                isinstance(post, dict)
                and post.get("code")
                and (post.get("pk") or post.get("id"))
                and not _maybe_update_root(post)
            ):
                _add_reply(
                    post,
                    item_depth=depth,
                    item_parent_id=parent_id,
                    item_parent_code=parent_code,
                    item_parent_user=parent_username,
                )

            for k, v in node.items():
                if k in ("share_info", "quoted_post", "reposted_post"):
                    continue
                if isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    walk(item)

    walk(data)
    return added


async def _parse_replies_ssr(
    page: Page,
    *,
    target_post_code: str,
    parent_id: str,
    parent_code: str,
    parent_username: str,
    depth: int,
    max_depth: int,
    collected_replies: dict[str, dict[str, Any]],
    root_post_holder: dict[str, dict[str, Any] | None] | None,
    seen_codes: set[str],
) -> int:
    """解析頁面初始 HTML 中內嵌的 JSON 資料 (<script type="application/json">)。"""
    added = 0
    scripts = await page.locator('script[type="application/json"]').all_inner_texts()
    for raw in scripts:
        if "thread_items" not in raw and "caption" not in raw:
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        added += extract_replies_from_json(
            payload,
            target_post_code=target_post_code,
            parent_id=parent_id,
            parent_code=parent_code,
            parent_username=parent_username,
            depth=depth,
            max_depth=max_depth,
            collected_replies=collected_replies,
            root_post_holder=root_post_holder,
            seen_codes=seen_codes,
        )
    return added


def _attach_replies_listener(
    page: Page,
    *,
    target_post_code: str,
    parent_id: str,
    parent_code: str,
    parent_username: str,
    depth: int,
    max_depth: int,
    collected_replies: dict[str, dict[str, Any]],
    root_post_holder: dict[str, dict[str, Any] | None] | None,
    seen_codes: set[str],
    pending_tasks: set[asyncio.Task[Any]],
) -> Callable[[Response], None]:
    """掛載 GraphQL / API 非同步回應攔截器以擷取單篇貼文回應。"""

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
                    extract_replies_from_json(
                        json.loads(line),
                        target_post_code=target_post_code,
                        parent_id=parent_id,
                        parent_code=parent_code,
                        parent_username=parent_username,
                        depth=depth,
                        max_depth=max_depth,
                        collected_replies=collected_replies,
                        root_post_holder=root_post_holder,
                        seen_codes=seen_codes,
                    )

    def _on_response(response: Response) -> None:
        url = response.url
        if response.status != 200 or not any(kw in url for kw in ("graphql", "/api/")):
            return
        try:
            task = asyncio.create_task(_process_response(response))
        except RuntimeError:
            return
        pending_tasks.add(task)
        task.add_done_callback(pending_tasks.discard)

    page.on("response", _on_response)
    return _on_response


async def _try_switch_sort(
    page: Page,
    sort_mode: str,
    on_progress: Callable[[dict[str, Any]], Any] | None,
    cancel_event: asyncio.Event,
) -> str:
    """偵測多語系排序按鈕並切換熱門 (top) 或最新 (recent)；未偵測到時回傳 default。"""
    target_labels = (
        ("最新", "Recent", "Most recent", "Newest")
        if sort_mode == "recent"
        else ("熱門", "Top", "Popular")
    )
    trigger_labels = ("熱門", "Top", "最新", "Recent", "排序", "Sort")

    with contextlib.suppress(PlaywrightError, TimeoutError, AttributeError):
        # 先檢查目標排序按鈕是否已直接可見於頁面
        for label in target_labels:
            btn = page.get_by_role("button", name=label).first
            if await btn.count() > 0 and await btn.is_visible():
                if sort_mode == "top":
                    return "top"
                await btn.click(timeout=3000)
                await scraper._sleep_interruptible(1.2, cancel_event)
                return "recent"

        # 嘗試點擊排序下拉選單觸發器再選擇目標排序
        for trig in trigger_labels:
            trig_btn = page.get_by_role("button", name=trig).first
            if await trig_btn.count() > 0 and await trig_btn.is_visible():
                await trig_btn.click(timeout=3000)
                await scraper._sleep_interruptible(0.6, cancel_event)
                for label in target_labels:
                    opt = page.get_by_role("menuitem", name=label).first
                    if await opt.count() > 0 and await opt.is_visible():
                        await opt.click(timeout=3000)
                        await scraper._sleep_interruptible(1.5, cancel_event)
                        return sort_mode
                    opt_btn = page.get_by_text(label, exact=True).first
                    if await opt_btn.count() > 0 and await opt_btn.is_visible():
                        await opt_btn.click(timeout=3000)
                        await scraper._sleep_interruptible(1.5, cancel_event)
                        return sort_mode
                break

    scraper._emit(
        on_progress,
        "scraping_replies",
        "未偵測到回應排序選單（可能回應數較少），維持預設排序繼續擷取。",
        level="warn",
    )
    return "default"


def _compute_replies_progress(collected_count: int, max_replies: int, is_depth2: bool = False) -> int:
    """依 SDD §9.3 計算單篇回應任務進度（15~95）。"""
    if max_replies > 0:
        ratio = max(0.0, min(1.0, collected_count / max_replies))
        return min(95, max(15, 15 + round(80 * ratio)))
    # 無上限模式漸近 15 -> 85（depth=2 可達 88）
    ceiling = 88 if is_depth2 else 85
    approx = 15 + round((ceiling - 15) * (1 - 1 / (1 + collected_count / 60)))
    return min(ceiling, max(15, approx))


async def scrape_post_replies_async(
    *,
    post_url: str,
    sort: str = "top",
    max_depth: int = 1,
    max_replies: int = 100,
    max_child_threads: int = 15,
    max_idle: int = 5,
    headless: bool = True,
    confirm_threshold: int = 500,
    cancel_event: asyncio.Event | None = None,
    on_progress: Callable[[dict[str, Any]], Any] | None = None,
    on_confirm: Callable[[int], Awaitable[bool]] | None = None,
    output_base: Path | None = None,
) -> dict[str, Any]:
    """非同步爬取單篇 Threads 貼文之深度回應樹狀資料並原子寫入 JSON 快取。"""
    target_username, post_code, canonical_url = config.validate_post_url(post_url)
    norm_sort = sort.strip().lower() if isinstance(sort, str) else "top"
    if norm_sort not in ("top", "recent"):
        raise ValueError("sort 僅支援 'top' 或 'recent'")
    norm_depth = max(1, min(2, int(max_depth)))
    norm_max_replies = max(0, min(50000, int(max_replies)))
    norm_max_child = max(1, min(30, int(max_child_threads)))
    norm_max_idle = max(1, min(50, int(max_idle)))
    norm_threshold = max(0, min(50000, int(confirm_threshold)))

    cancel_ev = cancel_event or asyncio.Event()
    collected_replies: dict[str, dict[str, Any]] = {}
    seen_codes: set[str] = set()
    root_post_holder: dict[str, dict[str, Any] | None] = {"post": None}
    pending_tasks: set[asyncio.Task[Any]] = set()
    partial = False
    sort_applied = "default"
    next_confirm_at = norm_threshold if (norm_max_replies == 0 and norm_threshold > 0) else 0

    pw = None
    context = None
    try:
        scraper._emit(
            on_progress,
            "launching_browser",
            f"正在啟動瀏覽器準備擷取貼文 {post_code} 的回應...",
            progress_pct=5,
        )
        pw = await scraper.async_playwright().start()
        scraper._active_playwrights.add(pw)
        context = await scraper._launch_browser_context(
            pw,
            config.BROWSER_PROFILE_DIR,
            headless=headless,
        )
        scraper._active_contexts.add(context)
        page = context.pages[0] if context.pages else await context.new_page()

        # 1. 第一層（主貼文頁）擷取
        listener = _attach_replies_listener(
            page,
            target_post_code=post_code,
            parent_id=post_code,
            parent_code=post_code,
            parent_username=target_username,
            depth=1,
            max_depth=norm_depth,
            collected_replies=collected_replies,
            root_post_holder=root_post_holder,
            seen_codes=seen_codes,
            pending_tasks=pending_tasks,
        )
        try:
            scraper._emit(
                on_progress,
                "scraping_replies",
                f"正在前往貼文頁：{canonical_url}",
                loaded_count=0,
                progress_pct=15,
            )
            await page.goto(canonical_url, wait_until="domcontentloaded", timeout=60000)
            if await scraper._sleep_interruptible(2.5, cancel_ev):
                partial = True
            else:
                # 若輸入為 /share/ 或 /t/ 短連結，轉址後可能取得真實 @帳號/post/代碼
                effective_user = target_username
                effective_code = post_code
                effective_url = canonical_url
                redirected_url = getattr(page, "url", "")
                if isinstance(redirected_url, str) and "/post/" in redirected_url:
                    with contextlib.suppress(ValueError):
                        r_user, r_code, r_canonical = config.validate_post_url(redirected_url)
                        if r_code and r_code != post_code:
                            effective_user = r_user or effective_user
                            effective_code = r_code
                            effective_url = r_canonical
                            with contextlib.suppress(Exception):
                                page.remove_listener("response", listener)
                            listener = _attach_replies_listener(
                                page,
                                target_post_code=effective_code,
                                parent_id=effective_code,
                                parent_code=effective_code,
                                parent_username=effective_user,
                                depth=1,
                                max_depth=norm_depth,
                                collected_replies=collected_replies,
                                root_post_holder=root_post_holder,
                                seen_codes=seen_codes,
                                pending_tasks=pending_tasks,
                            )

                sort_applied = await _try_switch_sort(page, norm_sort, on_progress, cancel_ev)
                root_id_hint = str((root_post_holder.get("post") or {}).get("id") or effective_code)
                await _parse_replies_ssr(
                    page,
                    target_post_code=effective_code,
                    parent_id=root_id_hint,
                    parent_code=effective_code,
                    parent_username=effective_user,
                    depth=1,
                    max_depth=norm_depth,
                    collected_replies=collected_replies,
                    root_post_holder=root_post_holder,
                    seen_codes=seen_codes,
                )
                canonical_url = effective_url
                scraper._emit(
                    on_progress,
                    "scraping_replies",
                    f"初始載入 {len(collected_replies)} 則回應，開始捲動載入更多...",
                    loaded_count=len(collected_replies),
                    progress_pct=_compute_replies_progress(len(collected_replies), norm_max_replies),
                )

                idle_rounds = 0
                while idle_rounds < norm_max_idle and not cancel_ev.is_set():
                    if norm_max_replies > 0 and len(collected_replies) >= norm_max_replies:
                        break

                    before_count = len(collected_replies)
                    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    if await scraper._sleep_interruptible(random.uniform(2.0, 3.5), cancel_ev):
                        partial = True
                        break

                    after_count = len(collected_replies)
                    if after_count == before_count:
                        await page.evaluate("window.scrollBy(0, -400)")
                        if await scraper._sleep_interruptible(0.5, cancel_ev):
                            partial = True
                            break
                        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        if await scraper._sleep_interruptible(1.5, cancel_ev):
                            partial = True
                            break
                        after_count = len(collected_replies)

                    if after_count > before_count:
                        idle_rounds = 0
                        scraper._emit(
                            on_progress,
                            "scraping_replies",
                            f"已擷取 {after_count} 則回應...",
                            loaded_count=after_count,
                            progress_pct=_compute_replies_progress(after_count, norm_max_replies),
                        )
                        if (
                            norm_max_replies == 0
                            and next_confirm_at > 0
                            and after_count >= next_confirm_at
                            and on_confirm is not None
                        ):
                            should_continue = await on_confirm(after_count)
                            if should_continue:
                                next_confirm_at = after_count + norm_threshold
                            else:
                                partial = True
                                break
                    else:
                        idle_rounds += 1
        finally:
            with contextlib.suppress(PlaywrightError, RuntimeError):
                page.remove_listener("response", listener)
            await scraper._drain_pending_tasks(pending_tasks)

        if cancel_ev.is_set():
            partial = True

        # 2. 第二層（熱門子串深入）擷取
        if (
            norm_depth >= 2
            and not cancel_ev.is_set()
            and not partial
            and (norm_max_replies == 0 or len(collected_replies) < norm_max_replies)
        ):
            candidates = [
                r
                for r in collected_replies.values()
                if r.get("depth") == 1 and (r.get("has_child_replies") or int(r.get("reply_count") or 0) > 0)
            ]
            candidates.sort(key=_engagement_rank, reverse=True)
            candidates = candidates[:norm_max_child]
            visited_post_codes: set[str] = {post_code}

            for idx, child in enumerate(candidates, start=1):
                if cancel_ev.is_set():
                    partial = True
                    break
                if norm_max_replies > 0 and len(collected_replies) >= norm_max_replies:
                    break

                child_code = str(child.get("code") or "")
                child_url = str(child.get("url") or "")
                if not child_code or not child_url or child_code in visited_post_codes:
                    continue
                visited_post_codes.add(child_code)

                scraper._emit(
                    on_progress,
                    "expanding_reply_depth",
                    f"正在深入第 2 層回應 ({idx}/{len(candidates)})：@{child.get('username', '')}",
                    loaded_count=len(collected_replies),
                    progress_pct=_compute_replies_progress(
                        len(collected_replies),
                        norm_max_replies,
                        is_depth2=True,
                    ),
                )

                child_listener = _attach_replies_listener(
                    page,
                    target_post_code=post_code,
                    parent_id=str(child.get("id") or child_code),
                    parent_code=child_code,
                    parent_username=str(child.get("username") or ""),
                    depth=2,
                    max_depth=norm_depth,
                    collected_replies=collected_replies,
                    root_post_holder=None,
                    seen_codes=seen_codes,
                    pending_tasks=pending_tasks,
                )
                try:
                    await page.goto(child_url, wait_until="domcontentloaded", timeout=20000)
                    if await scraper._sleep_interruptible(1.2, cancel_ev):
                        partial = True
                        break
                    await _parse_replies_ssr(
                        page,
                        target_post_code=post_code,
                        parent_id=str(child.get("id") or child_code),
                        parent_code=child_code,
                        parent_username=str(child.get("username") or ""),
                        depth=2,
                        max_depth=norm_depth,
                        collected_replies=collected_replies,
                        root_post_holder=None,
                        seen_codes=seen_codes,
                    )
                    # 短暫捲動 1 次補齊子回覆
                    if norm_max_replies == 0 or len(collected_replies) < norm_max_replies:
                        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        if await scraper._sleep_interruptible(1.2, cancel_ev):
                            partial = True
                            break
                except (PlaywrightError, TimeoutError) as exc:
                    scraper._emit(
                        on_progress,
                        "expanding_reply_depth",
                        f"造訪子回應 {child_code} 逾時或失敗，已略過：{exc}",
                        level="warn",
                    )
                finally:
                    with contextlib.suppress(PlaywrightError, RuntimeError):
                        page.remove_listener("response", child_listener)
                    await scraper._drain_pending_tasks(pending_tasks)

                if (
                    idx < len(candidates)
                    and not cancel_ev.is_set()
                    and await scraper._sleep_interruptible(random.uniform(1.5, 3.0), cancel_ev)
                ):
                    partial = True
                    break

    except PlaywrightError as exc:
        if "TargetClosed" in type(exc).__name__ or "closed" in str(exc).lower():
            partial = True
            scraper._emit(
                on_progress,
                "scraping_replies",
                "瀏覽器視窗已關閉，將保存目前已擷取的回應資料。",
                level="warn",
            )
        else:
            raise
    finally:
        await scraper._cleanup_browser(context, pw)

    replies_list = list(collected_replies.values())
    if norm_max_replies > 0 and len(replies_list) > norm_max_replies:
        replies_list = replies_list[:norm_max_replies]

    root_post = root_post_holder.get("post") or {
        "id": post_code,
        "code": post_code,
        "category": "threads",
        "category_label": "串文",
        "url": canonical_url,
        "username": target_username,
        "published_at": None,
        "timestamp": None,
        "text": "",
        "like_count": None,
        "reply_count": len([r for r in replies_list if r.get("depth") == 1]),
        "repost_count": None,
        "media_urls": [],
        "reply_to_url": None,
        "quoted_post_url": None,
        "is_reply": False,
    }

    payload: dict[str, Any] = {
        "post_code": post_code,
        "canonical_url": canonical_url,
        "sort": norm_sort,
        "sort_applied": sort_applied,
        "max_depth": norm_depth,
        "partial": bool(partial or cancel_ev.is_set()),
        "scraped_at": datetime.now(tz=config.TAIPEI_TZ).isoformat(),
        "root_post": root_post,
        "total_replies": len(replies_list),
        "replies": replies_list,
    }

    scraper._emit(
        on_progress,
        "exporting",
        f"正在儲存單篇回應快取（共 {len(replies_list)} 則）...",
        loaded_count=len(replies_list),
        progress_pct=95,
    )

    out_path = exporter.replies_json_path(post_code, output_base=output_base)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    exporter._atomic_write_text(
        out_path,
        json.dumps(payload, ensure_ascii=False, indent=2),
    )

    scraper._emit(
        on_progress,
        "done",
        f"單篇回應擷取完成（共 {len(replies_list)} 則）。",
        loaded_count=len(replies_list),
        progress_pct=100,
    )
    return payload

"""Threads 帳號貼文匯出工具 v3.0 擴充 API 路由模組。

本模組掛載 v3.0 擴充功能端點：
- 掛載健康檢查：GET /api/extensions/ping
- 數據視覺化與整合報表匯出：GET /api/analytics/stats、POST /api/analytics/export
- 單篇回應深度爬蟲：/api/replies/*
- 趨勢關鍵字與 AI 爆文分析：/api/trends/*、/api/analytics/llm/*

注意：為避免模組載入期循環匯入，需要存取 `backend.app`（如 `ApiError`、`scrape_lock`、`_task_state`）時，
一律採用函式內延遲匯入。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.parse
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator

from backend.core import config, exporter

router = APIRouter()
logger = logging.getLogger(__name__)


def _api_error(status_code: int, detail: str, code: str) -> Exception:
    """延遲匯入 backend.app.ApiError 並建立標準化例外實例，避免循環匯入。"""
    from backend import app as backend_app

    return backend_app.ApiError(status_code, detail, code)


def _validate_analytics_source(source_type: str, source_id: str) -> tuple[str, str]:
    """驗證並正規化統計資料來源類型與識別碼，不合法時拋出 ValueError。"""
    norm_type = (source_type or "").strip().lower()
    if norm_type == "account":
        return norm_type, config.validate_username(source_id)
    if norm_type == "trend":
        return norm_type, config.validate_keyword(source_id)
    if norm_type == "replies":
        return norm_type, config.validate_post_code(source_id)
    raise ValueError("資料來源類型 (source_type) 僅支援 account、trend 或 replies。")


def _build_export_content_disposition(source_type: str, valid_id: str, fmt: str) -> str:
    """建立兼具 ASCII fallback 與 UTF-8 RFC 5987 編碼的安全下載檔名標頭。"""
    safe_utf8_stem = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]+', "_", valid_id).strip(" .")
    if not safe_utf8_stem:
        safe_utf8_stem = "report"
    utf8_filename = f"threads_analytics_{source_type}_{safe_utf8_stem}.{fmt}"

    ascii_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", safe_utf8_stem).strip("._-")
    if not ascii_stem:
        ascii_stem = "report"
    ascii_filename = f"threads_analytics_{source_type}_{ascii_stem}.{fmt}"

    quoted_utf8 = urllib.parse.quote(utf8_filename, safe="._-")
    return f'attachment; filename="{ascii_filename}"; filename*=UTF-8\'\'{quoted_utf8}'


class AnalyticsExportRequest(BaseModel):
    """POST /api/analytics/export 整合報表匯出請求驗證模型。"""

    source_type: Literal["account", "trend", "replies"]
    source_id: str = Field(..., min_length=1, max_length=128)
    format: Literal["xlsx", "html", "md", "json"]
    llm_report_markdown: str | None = Field(default=None, max_length=25000)

    @field_validator("source_type", "format", mode="before")
    @classmethod
    def _normalize_enum_str(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value


@router.get("/api/extensions/ping")
async def ping_extensions() -> dict[str, str]:
    """回傳 v3.0 擴充路由掛載狀態，供健康檢查與自動化測試驗證。"""
    return {"status": "ok", "version": "3.0-phase1"}


@router.get("/api/analytics/stats")
async def get_analytics_stats(
    source_type: str = Query(..., description="資料來源類型：account | trend | replies"),
    source_id: str = Query(..., description="帳號名稱、趨勢關鍵字或貼文短代碼"),
) -> dict[str, Any]:
    """執行零 API Key 本地統計計算（不佔用 scrape_lock，可與爬蟲並行）。"""
    from backend.core import analytics

    try:
        valid_type, valid_id = _validate_analytics_source(source_type, source_id)
        return await asyncio.to_thread(
            analytics.compute_analytics_stats,
            valid_type,
            valid_id,
        )
    except ValueError as exc:
        raise _api_error(400, str(exc), "VALIDATION_ERROR") from exc
    except FileNotFoundError as exc:
        detail = str(exc) or f"找不到來源 {source_type}:{source_id} 的快取資料。"
        raise _api_error(404, detail, "NOT_FOUND") from exc


@router.post("/api/analytics/export")
async def export_analytics_report(payload: AnalyticsExportRequest) -> Response:
    """匯出指定來源之多工作表 Excel (.xlsx)、離線互動圖表 HTML、Markdown 或 JSON 整合報表。"""
    from backend.core import analytics

    try:
        valid_type, valid_id = _validate_analytics_source(
            payload.source_type,
            payload.source_id,
        )
        stats = await asyncio.to_thread(
            analytics.compute_analytics_stats,
            valid_type,
            valid_id,
        )
    except ValueError as exc:
        raise _api_error(400, str(exc), "VALIDATION_ERROR") from exc
    except FileNotFoundError as exc:
        detail = (
            str(exc)
            or f"找不到來源 {payload.source_type}:{payload.source_id} 的快取資料。"
        )
        raise _api_error(404, detail, "NOT_FOUND") from exc

    llm_report = (
        payload.llm_report_markdown
        if (payload.llm_report_markdown and payload.llm_report_markdown.strip())
        else None
    )
    fmt = payload.format
    headers = {
        "Content-Disposition": _build_export_content_disposition(
            valid_type,
            valid_id,
            fmt,
        )
    }

    if fmt == "xlsx":
        xlsx_bytes = await asyncio.to_thread(
            exporter.render_analytics_xlsx,
            stats,
            llm_report,
        )
        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers=headers,
        )

    if fmt == "html":
        html_text = await asyncio.to_thread(
            exporter.render_analytics_html,
            stats,
            llm_report,
        )
        return Response(
            content=html_text.encode("utf-8"),
            media_type="text/html; charset=utf-8",
            headers=headers,
        )

    if fmt == "md":
        md_text = await asyncio.to_thread(
            exporter.render_analytics_md,
            stats,
            llm_report,
        )
        return Response(
            content=md_text.encode("utf-8"),
            media_type="text/markdown; charset=utf-8",
            headers=headers,
        )

    export_json_obj = (
        {**stats, "llm_report_markdown": llm_report}
        if llm_report is not None
        else stats
    )
    json_bytes = json.dumps(export_json_obj, ensure_ascii=False, indent=2).encode("utf-8")
    return Response(
        content=json_bytes,
        media_type="application/json; charset=utf-8",
        headers=headers,
    )


class RepliesScrapeRequest(BaseModel):
    """POST /api/replies/scrape 單篇回應深度爬蟲請求驗證模型。"""

    post_url: str = Field(..., min_length=1, max_length=512)
    sort: Literal["top", "recent"] = "top"
    max_depth: int = Field(default=1, ge=1, le=2)
    max_replies: int = Field(default=100, ge=0, le=50000)
    max_child_threads: int = Field(default=15, ge=1, le=30)
    max_idle: int = Field(default=5, ge=1, le=50)
    headless: bool = True
    confirm_threshold: int = Field(default=500, ge=0, le=50000)

    @field_validator("sort", mode="before")
    @classmethod
    def _normalize_sort(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value


async def _run_replies_scrape_task(
    task_id: str,
    canonical_url: str,
    post_code: str,
    req: RepliesScrapeRequest,
) -> None:
    """背景執行單篇脆文回應深度爬取任務並即時同步 TaskState。"""
    from backend import app as backend_app
    from backend.core import replies_scraper, scraper

    on_progress = backend_app._make_progress_callback(task_id, [], False)
    on_confirm = backend_app._make_confirm_callback(task_id)

    try:
        result = await replies_scraper.scrape_post_replies_async(
            post_url=canonical_url,
            sort=req.sort,
            max_depth=req.max_depth,
            max_replies=req.max_replies,
            max_child_threads=req.max_child_threads,
            max_idle=req.max_idle,
            headless=req.headless,
            confirm_threshold=req.confirm_threshold,
            cancel_event=backend_app._cancel_event,
            on_progress=on_progress,
            on_confirm=on_confirm,
            output_base=None,
        )
        if backend_app._task_state.task_id != task_id:
            return
        backend_app._task_state.stage = "done"
        backend_app._task_state.progress_pct = 100
        backend_app._task_state.finished_at = backend_app._now_iso()
        was_cancelled = (
            backend_app._cancel_event.is_set()
            or backend_app._task_state.status == "cancelling"
        )
        if was_cancelled:
            backend_app._task_state.status = "cancelled"
            backend_app._task_state.add_log(
                "info",
                f"任務已中斷並保存貼文 {post_code} 已擷取的回應。",
            )
        else:
            backend_app._task_state.status = "completed"
            backend_app._task_state.add_log(
                "info",
                f"貼文 {post_code} 回應擷取完成（共 {result.get('total_replies', 0)} 則）。",
            )
    except scraper.BrowserProfileLockedError as exc:
        logger.warning("單篇回應抓取失敗（Profile 被鎖定）：%s", exc)
        if backend_app._task_state.task_id == task_id:
            backend_app._task_state.status = "failed"
            backend_app._task_state.error = (
                "偵測到既有 Chrome/Edge 視窗正在使用 .browser_profile（ProcessSingleton 鎖定），"
                "請先關閉該瀏覽器視窗後再重試。"
            )
            backend_app._task_state.finished_at = backend_app._now_iso()
            backend_app._task_state.add_log("error", backend_app._task_state.error)
    except scraper.BrowserNotFoundError as exc:
        logger.warning("單篇回應抓取失敗（找不到瀏覽器）：%s", exc)
        if backend_app._task_state.task_id == task_id:
            backend_app._task_state.status = "failed"
            backend_app._task_state.error = "本機找不到 Google Chrome 或 Microsoft Edge，請先安裝瀏覽器。"
            backend_app._task_state.finished_at = backend_app._now_iso()
            backend_app._task_state.add_log("error", backend_app._task_state.error)
    except Exception:
        logger.exception("單篇回應抓取任務發生未預期錯誤")
        if backend_app._task_state.task_id == task_id:
            backend_app._task_state.status = "failed"
            backend_app._task_state.error = "單篇回應爬取過程發生未預期錯誤，請查看系統記錄。"
            backend_app._task_state.finished_at = backend_app._now_iso()
            backend_app._task_state.add_log("error", backend_app._task_state.error)
    finally:
        if backend_app.scrape_lock.locked():
            backend_app.scrape_lock.release()


@router.post("/api/replies/scrape", status_code=202)
async def start_replies_scrape(payload: RepliesScrapeRequest) -> dict[str, str]:
    """啟動單篇 Threads 貼文回應深度爬取任務。"""
    from backend import app as backend_app

    try:
        username, post_code, canonical_url = config.validate_post_url(payload.post_url)
    except ValueError as exc:
        raise _api_error(400, str(exc), "VALIDATION_ERROR") from exc

    if backend_app._is_busy():
        raise _api_error(
            409,
            "目前已有登入或爬取任務正在執行中，請等待完成或先停止目前任務。",
            "TASK_BUSY",
        )

    await backend_app.scrape_lock.acquire()
    try:
        browsers = await asyncio.to_thread(config.detect_browsers)
        if not any(browsers.values()):
            raise _api_error(
                503,
                "本機找不到 Google Chrome 或 Microsoft Edge，無法執行爬取任務。",
                "BROWSER_NOT_FOUND",
            )
        task_id = uuid.uuid4().hex[:12]
        backend_app._reset_task_state(
            task_id=task_id,
            task_type="replies_scrape",
            stage="launching_browser",
            progress_pct=5,
            result_username=username,
            result_id=post_code,
            init_message=f"已建立貼文 {post_code} 回應深度爬取任務，正在啟動瀏覽器...",
        )
        backend_app._active_bg_task = asyncio.create_task(
            _run_replies_scrape_task(task_id, canonical_url, post_code, payload)
        )
        return {
            "task_id": task_id,
            "status": "running",
            "post_code": post_code,
            "canonical_url": canonical_url,
        }
    except Exception:
        if backend_app.scrape_lock.locked():
            backend_app.scrape_lock.release()
        raise


@router.get("/api/replies")
async def list_replies() -> list[dict[str, Any]]:
    """列出本地 收藏資料/_replies/ 中所有已存單篇回應快取摘要清單。"""
    return await asyncio.to_thread(exporter.list_cached_replies)


@router.get("/api/replies/{post_code}")
async def get_replies_detail(post_code: str) -> dict[str, Any]:
    """取得指定貼文代碼的主貼文與完整回應樹狀資料。"""
    try:
        valid_code = config.validate_post_code(post_code)
    except ValueError as exc:
        raise _api_error(400, str(exc), "VALIDATION_ERROR") from exc

    try:
        return await asyncio.to_thread(exporter.load_replies_payload, valid_code)
    except FileNotFoundError as exc:
        raise _api_error(
            404,
            f"找不到貼文 {valid_code} 的回應快取資料。",
            "NOT_FOUND",
        ) from exc


@router.get("/api/replies/{post_code}/export")
async def export_replies(
    post_code: str,
    format: str = Query(default="json"),
) -> Response:
    """匯出指定貼文回應之 JSON、縮排 Markdown、CSV 或 Excel (.xlsx) 檔案。"""
    try:
        valid_code = config.validate_post_code(post_code)
    except ValueError as exc:
        raise _api_error(400, str(exc), "VALIDATION_ERROR") from exc

    fmt = (format or "").strip().lower()
    if fmt not in ("json", "md", "csv", "xlsx"):
        raise _api_error(
            400,
            "匯出格式僅支援 json、md、csv 或 xlsx。",
            "VALIDATION_ERROR",
        )

    try:
        payload = await asyncio.to_thread(exporter.load_replies_payload, valid_code)
    except FileNotFoundError as exc:
        raise _api_error(
            404,
            f"找不到貼文 {valid_code} 的回應快取資料。",
            "NOT_FOUND",
        ) from exc

    filename = f"replies_{valid_code}.{fmt}"
    quoted_name = urllib.parse.quote(filename)
    headers = {
        "Content-Disposition": (
            f'attachment; filename="{filename}"; '
            f"filename*=UTF-8''{quoted_name}"
        )
    }

    if fmt == "csv":
        content_bytes = await asyncio.to_thread(exporter.render_replies_csv, payload)
        return Response(
            content=content_bytes,
            media_type="text/csv; charset=utf-8",
            headers=headers,
        )

    if fmt == "xlsx":
        content_bytes = await asyncio.to_thread(exporter.render_replies_xlsx, payload)
        return Response(
            content=content_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers=headers,
        )

    if fmt == "md":
        md_text = await asyncio.to_thread(exporter.render_replies_md, payload)
        return Response(
            content=md_text.encode("utf-8"),
            media_type="text/markdown; charset=utf-8",
            headers=headers,
        )

    json_bytes = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    return Response(
        content=json_bytes,
        media_type="application/json; charset=utf-8",
        headers=headers,
    )


@router.delete("/api/replies/{post_code}")
async def delete_replies(post_code: str) -> dict[str, Any]:
    """刪除指定貼文代碼的本地回應快取資料夾；若任務進行中回傳 409 TASK_BUSY。"""
    from backend import app as backend_app

    try:
        valid_code = config.validate_post_code(post_code)
    except ValueError as exc:
        raise _api_error(400, str(exc), "VALIDATION_ERROR") from exc

    if backend_app._is_busy():
        raise _api_error(
            409,
            "目前有爬取任務正在執行中，請先等待完成或停止後再刪除快取。",
            "TASK_BUSY",
        )

    try:
        await asyncio.to_thread(exporter.delete_replies_cache, valid_code)
    except FileNotFoundError as exc:
        raise _api_error(
            404,
            f"找不到貼文 {valid_code} 的回應快取資料。",
            "NOT_FOUND",
        ) from exc

    return {"deleted": True, "post_code": valid_code}


# ---------------------------------------------------------------------------
# Phase 4：趨勢關鍵字 Top 10 & 自訂關注關鍵字 (/api/trends/*)
# ---------------------------------------------------------------------------


class TrendsFetchRequest(BaseModel):
    """POST /api/trends/fetch 官方趨勢榜單擷取請求驗證模型。"""

    headless: bool = True
    include_posts: bool = True
    sort: str = "top"
    limit_per_keyword: int = Field(default=10, ge=1, le=50)
    max_idle: int = Field(default=5, ge=1, le=50)

    @field_validator("sort")
    @classmethod
    def _normalize_sort(cls, value: str) -> str:
        norm = (value or "").strip().lower()
        if norm not in ("top", "recent"):
            raise ValueError("sort 僅允許 top 或 recent")
        return norm


class TrendKeywordPostsRequest(BaseModel):
    """POST /api/trends/keyword-posts 單一關鍵字貼文擷取請求驗證模型。"""

    keyword: str
    sort: str = "top"
    limit: int = Field(default=10, ge=1, le=50)
    max_idle: int = Field(default=5, ge=1, le=50)
    headless: bool = True

    @field_validator("keyword")
    @classmethod
    def _check_keyword(cls, value: str) -> str:
        return config.validate_keyword(value)

    @field_validator("sort")
    @classmethod
    def _normalize_sort(cls, value: str) -> str:
        norm = (value or "").strip().lower()
        if norm not in ("top", "recent"):
            raise ValueError("sort 僅允許 top 或 recent")
        return norm


async def _run_trends_fetch_task(task_id: str, req: TrendsFetchRequest) -> None:
    """背景執行官方趨勢 Top 10 擷取並同步更新共用 TaskState。"""
    from backend import app as backend_app
    from backend.core import scraper, trends_scraper

    try:
        on_progress = backend_app._make_progress_callback(task_id, [], False)
        payload = await trends_scraper.scrape_official_trends_async(
            include_posts=req.include_posts,
            sort=req.sort,
            limit_per_keyword=req.limit_per_keyword,
            max_idle=req.max_idle,
            headless=req.headless,
            cancel_event=backend_app._cancel_event,
            on_progress=on_progress,
        )
        kw_count = len(payload.get("keywords") or [])
        backend_app._task_state.stage = "done"
        backend_app._task_state.progress_pct = 100
        if backend_app._cancel_event.is_set() or backend_app._task_state.status == "cancelling":
            backend_app._task_state.status = "cancelled"
            backend_app._task_state.add_log("info", f"趨勢擷取已中斷，已保存 {kw_count} 個關鍵字結果")
        else:
            backend_app._task_state.status = "completed"
            if not payload.get("official_available", True):
                backend_app._task_state.add_log(
                    "info",
                    "此帳號目前未開放官方趨勢榜單，請改用自訂關注關鍵字擷取。",
                )
            else:
                backend_app._task_state.add_log("info", f"趨勢榜單擷取完成，共 {kw_count} 個關鍵字。")
    except scraper.BrowserProfileLockedError as exc:
        backend_app._task_state.status = "failed"
        backend_app._task_state.error = str(exc)
        backend_app._task_state.add_log("error", f"瀏覽器設定檔鎖定：{exc}")
    except scraper.BrowserNotFoundError as exc:
        backend_app._task_state.status = "failed"
        backend_app._task_state.error = str(exc)
        backend_app._task_state.add_log("error", f"找不到瀏覽器：{exc}")
    except Exception as exc:
        logger.exception("背景趨勢擷取任務發生例外")
        backend_app._task_state.status = "failed"
        backend_app._task_state.error = f"執行趨勢擷取時發生未預期錯誤：{exc}"
        backend_app._task_state.add_log("error", backend_app._task_state.error)
    finally:
        backend_app._task_state.finished_at = backend_app._now_iso()
        backend_app._active_bg_task = None
        backend_app._active_scrape_username = None
        if backend_app.scrape_lock.locked():
            backend_app.scrape_lock.release()


async def _run_keyword_posts_task(task_id: str, req: TrendKeywordPostsRequest) -> None:
    """背景執行單一關鍵字熱門或最新貼文擷取並更新 TaskState。"""
    from backend import app as backend_app
    from backend.core import scraper, trends_scraper

    try:
        on_progress = backend_app._make_progress_callback(task_id, [], False)
        await trends_scraper.scrape_keyword_posts_async(
            req.keyword,
            sort=req.sort,
            limit=req.limit,
            max_idle=req.max_idle,
            headless=req.headless,
            cancel_event=backend_app._cancel_event,
            on_progress=on_progress,
        )
        backend_app._task_state.stage = "done"
        backend_app._task_state.progress_pct = 100
        if backend_app._cancel_event.is_set() or backend_app._task_state.status == "cancelling":
            backend_app._task_state.status = "cancelled"
            backend_app._task_state.add_log("info", f"關鍵字「{req.keyword}」擷取已中斷並保存已完成結果")
        else:
            backend_app._task_state.status = "completed"
            backend_app._task_state.add_log("info", f"關鍵字「{req.keyword}」（{req.sort}）貼文擷取完成。")
    except scraper.BrowserProfileLockedError as exc:
        backend_app._task_state.status = "failed"
        backend_app._task_state.error = str(exc)
        backend_app._task_state.add_log("error", f"瀏覽器設定檔鎖定：{exc}")
    except scraper.BrowserNotFoundError as exc:
        backend_app._task_state.status = "failed"
        backend_app._task_state.error = str(exc)
        backend_app._task_state.add_log("error", f"找不到瀏覽器：{exc}")
    except Exception as exc:
        logger.exception("背景關鍵字貼文任務發生例外")
        backend_app._task_state.status = "failed"
        backend_app._task_state.error = f"執行關鍵字貼文擷取時發生未預期錯誤：{exc}"
        backend_app._task_state.add_log("error", backend_app._task_state.error)
    finally:
        backend_app._task_state.finished_at = backend_app._now_iso()
        backend_app._active_bg_task = None
        backend_app._active_scrape_username = None
        if backend_app.scrape_lock.locked():
            backend_app.scrape_lock.release()


@router.get("/api/trends")
async def get_trends_cache() -> dict[str, Any]:
    """取得最新快取的趨勢榜單與關鍵字文章；無快取回傳預設空結構。"""
    from backend.core import trends_scraper

    return await asyncio.to_thread(trends_scraper.load_trends_cache)


@router.post("/api/trends/fetch", status_code=202)
async def start_trends_fetch(req: TrendsFetchRequest) -> dict[str, Any]:
    """啟動背景任務擷取官方 Top 10 趨勢榜單。"""
    from backend import app as backend_app

    if backend_app.scrape_lock.locked() or backend_app._is_busy():
        raise _api_error(409, "目前已有任務正在執行中，請稍候或先中斷目前任務。", "TASK_BUSY")

    await backend_app.scrape_lock.acquire()
    try:
        if backend_app._active_bg_task is not None and not backend_app._active_bg_task.done():
            raise _api_error(409, "目前已有任務正在執行中，請稍候再試。", "TASK_BUSY")

        task_id = f"trends_{uuid.uuid4().hex[:10]}"
        backend_app._reset_task_state(
            task_id=task_id,
            task_type="trends_fetch",
            stage="fetching_trends",
            progress_pct=5,
            result_id="official_trends",
            init_message="已建立官方趨勢 Top 10 擷取任務",
        )
        backend_app._active_scrape_username = "official_trends"
        backend_app._active_bg_task = asyncio.create_task(_run_trends_fetch_task(task_id, req))
        return {"task_id": task_id, "status": "running", "sort": req.sort}
    except Exception:
        if backend_app.scrape_lock.locked():
            backend_app.scrape_lock.release()
        raise


@router.post("/api/trends/keyword-posts", status_code=202)
async def start_keyword_posts_scrape(req: TrendKeywordPostsRequest) -> dict[str, Any]:
    """啟動背景任務擷取指定關鍵字前 N 篇熱門或最新貼文。"""
    from backend import app as backend_app

    if backend_app.scrape_lock.locked() or backend_app._is_busy():
        raise _api_error(409, "目前已有任務正在執行中，請稍候或先中斷目前任務。", "TASK_BUSY")

    await backend_app.scrape_lock.acquire()
    try:
        if backend_app._active_bg_task is not None and not backend_app._active_bg_task.done():
            raise _api_error(409, "目前已有任務正在執行中，請稍候再試。", "TASK_BUSY")

        task_id = f"kw_{uuid.uuid4().hex[:10]}"
        backend_app._reset_task_state(
            task_id=task_id,
            task_type="trend_posts",
            stage="scraping_keyword_posts",
            progress_pct=5,
            result_id=req.keyword,
            init_message=f"已建立關鍵字「{req.keyword}」（{req.sort}）擷取任務",
        )
        backend_app._active_scrape_username = req.keyword
        backend_app._active_bg_task = asyncio.create_task(_run_keyword_posts_task(task_id, req))
        return {
            "task_id": task_id,
            "status": "running",
            "keyword": req.keyword,
            "sort": req.sort,
        }
    except Exception:
        if backend_app.scrape_lock.locked():
            backend_app.scrape_lock.release()
        raise


# ---------------------------------------------------------------------------
# Phase 4：純記憶體輕量 LLM 爆文與輿論非同步分析 (/api/analytics/llm/*)
# ---------------------------------------------------------------------------


class LlmConfigRequest(BaseModel):
    """POST /api/analytics/llm/config 設定與純記憶體 API Key 更新請求。"""

    provider: str
    model: str
    base_url: str | None = None
    is_local_ollama: bool = False
    api_key: str | None = None
    clear_key: bool = False

    @field_validator("provider")
    @classmethod
    def _normalize_provider(cls, value: str) -> str:
        norm = (value or "").strip().lower()
        if norm not in ("gemini", "openai_compatible"):
            raise ValueError("provider 僅允許 gemini 或 openai_compatible")
        return norm


class LlmAnalyzeRequest(BaseModel):
    """POST /api/analytics/llm/analyze 非同步分析請求。"""

    source_type: str
    source_id: str
    analysis_mode: Literal["auto", "viral", "sentiment", "strategy", "needs"] = "auto"
    top_n: int | Literal["ALL"] = Field(default=50)
    custom_prompt: str | None = Field(default=None, max_length=1500)

    @field_validator("source_type")
    @classmethod
    def _normalize_source_type(cls, value: str) -> str:
        norm = (value or "").strip().lower()
        if norm not in ("account", "trend", "replies"):
            raise ValueError("source_type 僅允許 account、trend 或 replies")
        return norm


@router.get("/api/analytics/llm/config")
async def get_llm_config_endpoint() -> dict[str, Any]:
    """查詢目前 LLM 設定狀態（絕不回傳明文 API Key）。"""
    from backend.core import analytics

    return await analytics.get_llm_config()


@router.post("/api/analytics/llm/config")
async def update_llm_config_endpoint(req: LlmConfigRequest) -> dict[str, Any]:
    """更新 LLM 設定與純記憶體 API Key。"""
    from backend.core import analytics

    try:
        return await analytics.update_llm_config(
            provider=req.provider,
            model=req.model,
            base_url=req.base_url,
            is_local_ollama=req.is_local_ollama,
            api_key=req.api_key,
            clear_key=req.clear_key,
        )
    except ValueError as exc:
        raise _api_error(400, str(exc), "VALIDATION_ERROR") from exc


@router.post("/api/analytics/llm/analyze", status_code=202)
async def start_llm_analyze_endpoint(req: LlmAnalyzeRequest) -> dict[str, Any]:
    """發起背景非同步 LLM 爆文或輿論分析任務（獨立 _llm_lock）。"""
    from backend.core import analytics

    try:
        llm_task_id = await analytics.start_llm_analysis_task(
            source_type=req.source_type,
            source_id=req.source_id,
            analysis_mode=req.analysis_mode,
            top_n=req.top_n,
            custom_prompt=req.custom_prompt,
        )
    except FileNotFoundError as exc:
        raise _api_error(404, str(exc), "NOT_FOUND") from exc
    except RuntimeError as exc:
        if str(exc) == "LLM_BUSY":
            raise _api_error(409, "目前已有 AI 分析任務進行中，請稍候或先取消。", "LLM_BUSY") from exc
        raise _api_error(400, str(exc), "VALIDATION_ERROR") from exc
    except ValueError as exc:
        raise _api_error(400, str(exc), "VALIDATION_ERROR") from exc

    return {"llm_task_id": llm_task_id, "status": "running"}


@router.get("/api/analytics/llm/status")
async def get_llm_status_endpoint() -> dict[str, Any]:
    """查詢目前 LLM 背景分析任務進度、報告與錯誤資訊。"""
    from backend.core import analytics

    return analytics.get_llm_status()


@router.post("/api/analytics/llm/cancel")
async def cancel_llm_analyze_endpoint() -> dict[str, Any]:
    """冪等取消進行中的 LLM 背景分析任務。"""
    from backend.core import analytics

    return await analytics.cancel_llm_analysis_task()


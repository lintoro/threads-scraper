"""Threads 帳號貼文匯出工具 v2.0 FastAPI 後端與本機安全防護層。"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import re
import urllib.parse
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.core import analytics, config, exporter, scraper
from backend.routers import extensions

# 確保 Windows 註冊表異常時仍維持正確的靜態資源 MIME 類型，避免 X-Content-Type-Options: nosniff 阻擋載入
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")

logger = logging.getLogger(__name__)

_MAX_REQUEST_BODY_BYTES = 65536
_ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})
_LOCAL_ORIGIN_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_WRITE_METHODS = frozenset({"POST", "DELETE", "PUT", "PATCH"})
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_STRICT_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' https: data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)


class ApiError(Exception):
    """統一 API 業務與安全錯誤，輸出 {"detail": ..., "code": ...} 格式。"""

    def __init__(self, status_code: int, detail: str, code: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.code = code


@dataclass
class TaskState:
    """單一執行中的登入或抓取任務狀態快照（保留最後一次結果直到下次任務啟動）。"""

    task_id: str | None = None
    task_type: Literal[
        "idle",
        "login",
        "scrape",
        "trends_fetch",
        "trend_posts",
        "replies_scrape",
    ] = "idle"
    status: Literal[
        "idle",
        "running",
        "waiting_confirm",
        "cancelling",
        "completed",
        "cancelled",
        "failed",
    ] = "idle"
    stage: Literal[
        "idle",
        "launching_browser",
        "waiting_login",
        "scraping_tab",
        "waiting_confirm",
        "expanding_threads",
        "fetching_trends",
        "scraping_keyword_posts",
        "scraping_replies",
        "expanding_reply_depth",
        "exporting",
        "done",
    ] = "idle"
    progress_pct: int = 0
    current_tab: str | None = None
    loaded_count: int = 0
    oldest_ts: int | None = None
    logs: deque[dict[str, str]] = field(default_factory=lambda: deque(maxlen=200))
    error: str | None = None
    result_username: str | None = None
    result_id: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    confirm_prompt: str | None = None
    confirm_count: int | None = None
    confirm_action: str | None = None

    def add_log(self, level: str, message: str) -> None:
        """附加一筆格式化的執行記錄至環狀緩衝區。"""
        if not message:
            return
        norm_level = level if level in ("info", "warn", "error") else "info"
        self.logs.append(
            {
                "ts": datetime.now(tz=config.TAIPEI_TZ).isoformat(),
                "level": norm_level,
                "message": str(message),
            }
        )

    def to_dict(self, is_busy: bool = False) -> dict[str, Any]:
        """序列化為前端輪詢與測試使用之 JSON 字典。"""
        return {
            "task_id": self.task_id,
            "task_type": self.task_type,
            "status": self.status,
            "stage": self.stage,
            "progress_pct": self.progress_pct,
            "current_tab": self.current_tab,
            "loaded_count": self.loaded_count,
            "oldest_ts": self.oldest_ts,
            "logs": list(self.logs),
            "error": self.error,
            "result_username": self.result_username,
            "result_id": self.result_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "confirm_prompt": self.confirm_prompt,
            "confirm_count": self.confirm_count,
            "confirm_action": self.confirm_action,
            "is_busy": is_busy,
        }


scrape_lock = asyncio.Lock()
_task_state = TaskState()
_cancel_event = asyncio.Event()
_force_skip_expand_event = asyncio.Event()
_confirm_event = asyncio.Event()
_confirm_decision: str | None = None
_CONFIRM_TIMEOUT_SEC = 600.0
_active_bg_task: asyncio.Task[None] | None = None
_active_scrape_username: str | None = None
_uvicorn_server: Any = None


def register_uvicorn_server(server: Any) -> None:
    """註冊目前執行中的 Uvicorn Server 實例，供安全關閉端點觸發優雅退出。"""
    global _uvicorn_server
    _uvicorn_server = server


def _now_iso() -> str:
    """取得台灣時區 ISO8601 時間字串。"""
    return datetime.now(tz=config.TAIPEI_TZ).isoformat()


def _is_busy() -> bool:
    """檢查目前是否有任務持有瀏覽器鎖或仍在背景執行中。"""
    if scrape_lock.locked():
        return True
    return bool(_active_bg_task is not None and not _active_bg_task.done())


def _reset_task_state(
    task_id: str,
    task_type: Literal[
        "login",
        "scrape",
        "trends_fetch",
        "trend_posts",
        "replies_scrape",
    ],
    stage: Literal[
        "launching_browser",
        "waiting_login",
        "scraping_tab",
        "waiting_confirm",
        "expanding_threads",
        "fetching_trends",
        "scraping_keyword_posts",
        "scraping_replies",
        "expanding_reply_depth",
        "exporting",
        "done",
    ],
    progress_pct: int,
    result_username: str | None = None,
    init_message: str = "",
    result_id: str | None = None,
) -> None:
    """重設單一任務狀態、取消事件與確認同步原語。"""
    global _task_state, _confirm_decision
    _cancel_event.clear()
    _force_skip_expand_event.clear()
    _confirm_event.clear()
    _confirm_decision = None
    _task_state = TaskState(
        task_id=task_id,
        task_type=task_type,
        status="running",
        stage=stage,
        progress_pct=progress_pct,
        result_username=result_username,
        result_id=result_id,
        started_at=_now_iso(),
    )
    if init_message:
        _task_state.add_log("info", init_message)


def _compute_progress_pct(
    task_type: str,
    stage: str,
    event: dict[str, Any],
    tabs: list[str],
    will_expand: bool,
    current_pct: int,
) -> int:
    """依 SDD §6.2 權重公式計算任務進度百分比（0 ~ 100）。"""
    if task_type == "login":
        return 0
    if stage == "launching_browser":
        return max(current_pct, 5)
    if stage == "scraping_tab":
        scrape_max = 70 if will_expand else 90
        total_tabs = max(1, int(event.get("total_tabs") or len(tabs) or 1))
        tab_name = event.get("current_tab") or event.get("tab")
        if "tab_index" in event:
            tab_idx = max(0, min(total_tabs - 1, int(event["tab_index"])))
        elif tab_name in tabs:
            tab_idx = tabs.index(str(tab_name))
        else:
            tab_idx = 0
        span = (scrape_max - 10) / total_tabs
        base_pct = 10 + span * tab_idx
        sub_ratio = event.get("tab_progress")
        if isinstance(sub_ratio, (int, float)):
            clamped = max(0.0, min(1.0, float(sub_ratio)))
            computed = round(base_pct + span * clamped)
        else:
            computed = round(base_pct + span * 0.5)
        return max(current_pct, min(scrape_max, computed))
    if stage == "expanding_threads":
        total = int(event.get("total_threads") or event.get("total") or 0)
        idx = int(event.get("expand_index") or event.get("index") or 0)
        if total > 0:
            ratio = max(0.0, min(1.0, idx / total))
            computed = 70 + round(25 * ratio)
        else:
            computed = 70
        return max(current_pct, min(95, computed))
    if stage == "exporting":
        return max(current_pct, 95)
    if stage == "done":
        return 100
    return current_pct


def _apply_progress_event(
    task_id: str,
    tabs: list[str],
    will_expand: bool,
    event: dict[str, Any],
) -> None:
    """將核心層回報的進度事件套用至全域 TaskState。"""
    if _task_state.task_id != task_id:
        return

    stage = event.get("stage")
    if stage in (
        "idle",
        "launching_browser",
        "waiting_login",
        "scraping_tab",
        "waiting_confirm",
        "expanding_threads",
        "fetching_trends",
        "scraping_keyword_posts",
        "scraping_replies",
        "expanding_reply_depth",
        "exporting",
        "done",
    ):
        _task_state.stage = stage

    tab_name = event.get("current_tab") or event.get("tab")
    if tab_name is not None:
        _task_state.current_tab = str(tab_name)

    if "loaded_count" in event and event["loaded_count"] is not None:
        _task_state.loaded_count = int(event["loaded_count"])

    if "oldest_ts" in event and event["oldest_ts"] is not None:
        _task_state.oldest_ts = int(event["oldest_ts"])

    if isinstance(event.get("progress_pct"), (int, float)) and _task_state.task_type != "login":
        raw_pct = max(0, min(100, int(event["progress_pct"])))
        _task_state.progress_pct = max(_task_state.progress_pct, raw_pct)
    else:
        _task_state.progress_pct = _compute_progress_pct(
            _task_state.task_type,
            _task_state.stage,
            event,
            tabs,
            will_expand,
            _task_state.progress_pct,
        )

    msg = event.get("message") or event.get("log")
    if msg:
        level = str(event.get("level") or "info")
        _task_state.add_log(level, str(msg))


class ScrapeRequest(BaseModel):
    """POST /api/scrape 請求參數驗證模型。"""

    username: str = Field(..., min_length=1, max_length=64)
    tabs: list[Literal["threads", "replies", "media", "reposts"]] = Field(
        default_factory=lambda: ["threads"],
        min_length=1,
    )
    since: str | None = None
    until: str | None = None
    expand_threads: bool = False
    max_idle: int = Field(default=6, ge=1, le=50)
    headless: bool = True
    confirm_threshold: int = Field(default=500, ge=0, le=50000)
    mode: Literal["overwrite", "incremental", "backfill"] = "overwrite"

    @field_validator("username")
    @classmethod
    def _check_username(cls, value: str) -> str:
        return config.validate_username(value)

    @field_validator("tabs")
    @classmethod
    def _deduplicate_tabs(
        cls, value: list[Literal["threads", "replies", "media", "reposts"]]
    ) -> list[Literal["threads", "replies", "media", "reposts"]]:
        deduped = list(dict.fromkeys(value))
        if not deduped:
            raise ValueError("至少須選擇一個抓取分頁")
        return deduped

    @field_validator("since", "until", mode="before")
    @classmethod
    def _normalize_date_str(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise TypeError("日期格式必須為 YYYY-MM-DD 字串")
        trimmed = value.strip()
        if not trimmed:
            return None
        if not _DATE_RE.match(trimmed):
            raise ValueError("日期格式須為 YYYY-MM-DD")
        try:
            datetime.strptime(trimmed, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError(f"無效的日期：{trimmed}") from exc
        return trimmed

    @model_validator(mode="after")
    def _check_date_order(self) -> ScrapeRequest:
        if self.since is not None and self.until is not None and self.since > self.until:
            raise ValueError("起始日期 (since) 不可晚於結束日期 (until)")
        return self


class ConfirmRequest(BaseModel):
    """POST /api/task/confirm 請求參數驗證模型。"""

    action: Literal["continue", "stop", "reset"]


def _make_confirm_callback(task_id: str) -> Callable[[int], Awaitable[bool]]:
    """建立爬蟲達門檻時的非同步確認回呼，等待前端使用者決定或逾時停止。"""

    async def on_confirm(count: int) -> bool:
        global _confirm_decision
        if _task_state.task_id != task_id or _cancel_event.is_set():
            return False

        _confirm_decision = None
        _confirm_event.clear()

        prompt = (
            f"目前已擷取 {count} 則貼文，數量較多，後續解析可能需要大量時間。"
            "建議重設日期區間或確認是否繼續？"
        )
        _task_state.status = "waiting_confirm"
        _task_state.stage = "waiting_confirm"
        _task_state.confirm_count = count
        _task_state.confirm_prompt = prompt
        _task_state.confirm_action = None
        _task_state.add_log("warn", prompt)

        try:
            await asyncio.wait_for(_confirm_event.wait(), timeout=_CONFIRM_TIMEOUT_SEC)
            decision = _confirm_decision or "stop"
        except TimeoutError:
            decision = "stop"
            if _task_state.task_id == task_id:
                _task_state.add_log(
                    "warn",
                    "等待使用者確認逾時（10 分鐘），自動停止並保存已擷取資料。",
                )

        if _task_state.task_id != task_id or _cancel_event.is_set():
            if _task_state.task_id == task_id:
                _task_state.confirm_prompt = None
                _task_state.confirm_count = None
            return False

        if decision == "continue":
            _task_state.status = "running"
            _task_state.stage = (
                "scraping_replies"
                if _task_state.task_type == "replies_scrape"
                else "scraping_tab"
            )
            _task_state.confirm_prompt = None
            _task_state.confirm_count = None
            _task_state.confirm_action = None
            _task_state.add_log("info", f"使用者確認繼續抓取（目前已擷取 {count} 則）。")
            return True

        # stop 或 reset：記錄 confirm_action 供前端辨識，並讓爬蟲優雅停止存檔
        _task_state.status = "cancelling"
        _task_state.confirm_action = decision
        _task_state.confirm_prompt = None
        _task_state.confirm_count = None
        action_label = "重設區間" if decision == "reset" else "停止並儲存"
        _task_state.add_log("info", f"使用者選擇「{action_label}」，正在保存已擷取的貼文...")
        return False

    return on_confirm


def _make_progress_callback(
    task_id: str, tabs: list[str], will_expand: bool
) -> Callable[..., None]:
    """建立相容 scraper.py 同步呼叫與事件字典格式之進度回呼。"""

    def on_progress(
        stage_or_event: str | dict[str, Any],
        message: str = "",
        *,
        level: str = "info",
        current_tab: str | None = None,
        loaded_count: int | None = None,
        oldest_ts: int | None = None,
        progress_pct: int | None = None,
        **extra: Any,
    ) -> None:
        if isinstance(stage_or_event, dict):
            event = dict(stage_or_event)
        else:
            event = {
                "stage": stage_or_event,
                "message": message,
                "level": level,
                "current_tab": current_tab,
                "loaded_count": loaded_count,
                "oldest_ts": oldest_ts,
                "progress_pct": progress_pct,
                **extra,
            }
        _apply_progress_event(task_id, tabs, will_expand, event)

    return on_progress


async def _run_login_task(task_id: str) -> None:
    """背景執行獨立互動式 Threads 登入視窗任務。"""
    on_progress = _make_progress_callback(task_id, [], False)

    try:
        await scraper.run_interactive_login(
            cancel_event=_cancel_event,
            on_progress=on_progress,
            timeout_sec=600,
        )
        if _task_state.task_id != task_id:
            return
        _task_state.stage = "done"
        _task_state.progress_pct = 0
        _task_state.finished_at = _now_iso()
        if _cancel_event.is_set():
            _task_state.status = "cancelled"
            _task_state.add_log("info", "已取消互動式登入視窗。")
        else:
            _task_state.status = "completed"
            _task_state.add_log("info", "登入視窗已關閉，登入態設定完成。")
    except scraper.BrowserProfileLockedError as exc:
        logger.warning("登入視窗啟動失敗（Profile 被鎖定）：%s", exc)
        if _task_state.task_id == task_id:
            _task_state.status = "failed"
            _task_state.error = (
                "偵測到既有 Chrome/Edge 視窗正在使用 .browser_profile（ProcessSingleton 鎖定），"
                "請先關閉該瀏覽器視窗後再重試。"
            )
            _task_state.finished_at = _now_iso()
            _task_state.add_log("error", _task_state.error)
    except scraper.BrowserNotFoundError as exc:
        logger.warning("登入視窗啟動失敗（找不到瀏覽器）：%s", exc)
        if _task_state.task_id == task_id:
            _task_state.status = "failed"
            _task_state.error = "本機找不到 Google Chrome 或 Microsoft Edge，請先安裝瀏覽器。"
            _task_state.finished_at = _now_iso()
            _task_state.add_log("error", _task_state.error)
    except Exception:
        logger.exception("互動式登入任務發生未預期錯誤")
        if _task_state.task_id == task_id:
            _task_state.status = "failed"
            _task_state.error = "開啟登入視窗時發生未預期錯誤，請查看系統記錄。"
            _task_state.finished_at = _now_iso()
            _task_state.add_log("error", _task_state.error)
    finally:
        if scrape_lock.locked():
            scrape_lock.release()


async def _run_scrape_task(task_id: str, req: ScrapeRequest) -> None:
    """背景執行 Threads 帳號爬取任務並即時同步 TaskState。"""
    global _active_scrape_username
    will_expand = bool(req.expand_threads and "threads" in req.tabs)
    on_progress = _make_progress_callback(task_id, list(req.tabs), will_expand)
    on_confirm = _make_confirm_callback(task_id)

    try:
        result = await scraper.scrape_account_async(
            username=req.username,
            tabs=list(req.tabs),
            since=req.since,
            until=req.until,
            expand_threads=req.expand_threads,
            max_idle=req.max_idle,
            headless=req.headless,
            confirm_threshold=req.confirm_threshold,
            mode=req.mode,
            force_skip_expand_event=_force_skip_expand_event,
            cancel_event=_cancel_event,
            on_progress=on_progress,
            on_confirm=on_confirm,
            output_base=None,
        )
        if _task_state.task_id != task_id:
            return
        _task_state.stage = "done"
        _task_state.progress_pct = 100
        _task_state.finished_at = _now_iso()
        was_cancelled = _cancel_event.is_set() or (
            isinstance(result, dict) and bool(result.get("cancelled"))
        )
        if was_cancelled:
            _task_state.status = "cancelled"
            _task_state.add_log("info", f"任務已中斷並保存 @{req.username} 已擷取的貼文。")
        else:
            _task_state.status = "completed"
            _task_state.add_log("info", f"@{req.username} 貼文擷取與匯出完成。")
    except scraper.BrowserProfileLockedError as exc:
        logger.warning("抓取失敗（Profile 被鎖定）：%s", exc)
        if _task_state.task_id == task_id:
            _task_state.status = "failed"
            _task_state.error = (
                "偵測到既有 Chrome/Edge 視窗正在使用 .browser_profile（ProcessSingleton 鎖定），"
                "請先關閉該瀏覽器視窗後再重試。"
            )
            _task_state.finished_at = _now_iso()
            _task_state.add_log("error", _task_state.error)
    except scraper.BrowserNotFoundError as exc:
        logger.warning("抓取失敗（找不到瀏覽器）：%s", exc)
        if _task_state.task_id == task_id:
            _task_state.status = "failed"
            _task_state.error = "本機找不到 Google Chrome 或 Microsoft Edge，請先安裝瀏覽器。"
            _task_state.finished_at = _now_iso()
            _task_state.add_log("error", _task_state.error)
    except Exception:
        logger.exception("抓取任務發生未預期錯誤")
        if _task_state.task_id == task_id:
            _task_state.status = "failed"
            _task_state.error = "爬取過程發生未預期錯誤，請查看系統記錄。"
            _task_state.finished_at = _now_iso()
            _task_state.add_log("error", _task_state.error)
    finally:
        _active_scrape_username = None
        if scrape_lock.locked():
            scrape_lock.release()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """FastAPI 生命週期管理：結束時設定取消旗標並強制關閉殘留 Playwright 瀏覽器。"""
    try:
        yield
    finally:
        if _active_bg_task is not None and not _active_bg_task.done():
            _cancel_event.set()
            _force_skip_expand_event.set()
            _confirm_event.set()
        await scraper.close_active_browsers(timeout=3.0)
        await analytics.cancel_llm_analysis_task()
        analytics.clear_runtime_llm_key()


app = FastAPI(
    title="Threads 帳號貼文匯出工具 v2.0",
    version="2.0.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


def _apply_security_headers(response: Response, path: str) -> None:
    """套用本機防護安全標頭與嚴格 CSP。"""
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    response.headers["Permissions-Policy"] = (
        "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
    )
    response.headers["Content-Security-Policy"] = _STRICT_CSP
    if path == "/" or path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"


def _extract_valid_host(raw_host: str) -> str | None:
    """解析 Host 標頭主機名；格式不合法或不在白名單內回傳 None。"""
    cleaned = raw_host.strip().lower()
    if not cleaned:
        return None
    if cleaned.startswith("["):
        end_idx = cleaned.find("]")
        if end_idx == -1:
            return None
        host_part = cleaned[: end_idx + 1]
        rest = cleaned[end_idx + 1 :]
        if rest and (not rest.startswith(":") or not rest[1:].isdigit()):
            return None
    else:
        if ":" in cleaned:
            host_part, port_part = cleaned.split(":", 1)
            if not port_part.isdigit():
                return None
        else:
            host_part = cleaned
    return host_part if host_part in _ALLOWED_HOSTS else None


def _is_local_origin_or_referer(header_val: str) -> bool:
    """驗證 Origin 或 Referer 標頭是否為本機 HTTP/HTTPS 同源位址。"""
    try:
        parsed = urllib.parse.urlparse(header_val.strip())
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if not parsed.hostname:
        return False
    return parsed.hostname.lower() in _LOCAL_ORIGIN_HOSTS


def _json_error_response(status_code: int, detail: str, code: str, path: str) -> JSONResponse:
    """建立附帶安全標頭的標準錯誤 JSON 回應。"""
    resp = JSONResponse(status_code=status_code, content={"detail": detail, "code": code})
    _apply_security_headers(resp, path)
    return resp


@app.middleware("http")
async def local_security_middleware(request: Request, call_next: Any) -> Response:
    """本機三層安全中介層：Host 隔離、寫入跨站防護、64 KB 上限與安全標頭。"""
    path = request.url.path

    if _extract_valid_host(request.headers.get("host") or "") is None:
        return _json_error_response(
            403, "拒絕來自非本機 Host 的請求。", "FORBIDDEN_HOST", path
        )

    content_length_raw = request.headers.get("content-length")
    if content_length_raw is not None:
        try:
            content_len = int(content_length_raw)
        except ValueError:
            return _json_error_response(
                400, "無效的 Content-Length 標頭。", "VALIDATION_ERROR", path
            )
        if content_len > _MAX_REQUEST_BODY_BYTES or content_len < 0:
            return _json_error_response(
                413, "請求內容超過安全大小上限（64 KB）。", "PAYLOAD_TOO_LARGE", path
            )

    if request.method in _WRITE_METHODS:
        origin = request.headers.get("origin")
        if origin is not None and not _is_local_origin_or_referer(origin):
            return _json_error_response(
                403, "拒絕非本機來源 (Origin) 的寫入請求。", "FORBIDDEN_ORIGIN", path
            )
        referer = request.headers.get("referer")
        if referer is not None and not _is_local_origin_or_referer(referer):
            return _json_error_response(
                403, "拒絕非本機參照 (Referer) 的寫入請求。", "FORBIDDEN_ORIGIN", path
            )
        if request.headers.get("x-requested-with") != "XMLHttpRequest":
            return _json_error_response(
                403,
                "缺少 X-Requested-With: XMLHttpRequest 安全標頭。",
                "CSRF_HEADER_REQUIRED",
                path,
            )
        body = await request.body()
        if len(body) > _MAX_REQUEST_BODY_BYTES:
            return _json_error_response(
                413, "請求內容超過安全大小上限（64 KB）。", "PAYLOAD_TOO_LARGE", path
            )

    response = await call_next(request)
    _apply_security_headers(response, path)
    return response


def _status_to_error_code(status_code: int) -> str:
    """依 HTTP 狀態碼對應預設錯誤代碼。"""
    mapping = {
        400: "VALIDATION_ERROR",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        409: "CONFLICT",
        413: "PAYLOAD_TOO_LARGE",
        503: "SERVICE_UNAVAILABLE",
    }
    return mapping.get(status_code, "HTTP_ERROR")


@app.exception_handler(ApiError)
async def _handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
    return _json_error_response(exc.status_code, exc.detail, exc.code, request.url.path)


@app.exception_handler(RequestValidationError)
async def _handle_validation_error(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    messages: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(part) for part in err.get("loc", []) if part != "body")
        msg = str(err.get("msg") or "參數驗證失敗")
        messages.append(f"{loc}: {msg}" if loc else msg)
    detail = "；".join(messages) if messages else "請求參數驗證失敗。"
    return _json_error_response(400, detail, "VALIDATION_ERROR", request.url.path)


@app.exception_handler(StarletteHTTPException)
async def _handle_http_exception(
    request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    return _json_error_response(
        exc.status_code,
        str(exc.detail or "請求錯誤"),
        _status_to_error_code(exc.status_code),
        request.url.path,
    )


@app.exception_handler(Exception)
async def _handle_unexpected_error(request: Request, _exc: Exception) -> JSONResponse:
    logger.exception("API 端點發生未預期例外")
    return _json_error_response(
        500, "伺服器發生未預期錯誤。", "INTERNAL_ERROR", request.url.path
    )


app.mount(
    "/static",
    StaticFiles(directory=config.RESOURCE_DIR / "static"),
    name="static",
)
app.include_router(extensions.router)


@app.get("/", include_in_schema=False)
async def serve_dashboard() -> HTMLResponse:
    """回傳單頁式前端儀表板 HTML。"""
    index_path = config.RESOURCE_DIR / "static" / "index.html"
    if not index_path.is_file():
        raise ApiError(404, "找不到前端儀表板靜態頁面。", "STATIC_NOT_FOUND")
    content = await asyncio.to_thread(index_path.read_text, "utf-8")
    return HTMLResponse(content=content)


@app.get("/api/health")
async def get_health() -> dict[str, Any]:
    """檢查本機 Chrome / Edge 環境、登入態與目前鎖定狀態（絕不啟動瀏覽器）。"""
    browsers = await asyncio.to_thread(config.detect_browsers)
    has_profile = await asyncio.to_thread(config.has_login_profile)
    browser_ready = any(browsers.values())
    return {
        "status": "ok",
        "browsers": browsers,
        "browser_ready": browser_ready,
        "has_login_profile": has_profile,
        "is_busy": _is_busy(),
    }


@app.post("/api/auth/login", status_code=202)
async def start_login() -> dict[str, str]:
    """開啟獨立互動式瀏覽器視窗供使用者登入 Threads。"""
    global _active_bg_task

    if _is_busy():
        raise ApiError(
            409,
            "目前已有登入或爬取任務正在執行中，請等待完成或先停止目前任務。",
            "TASK_BUSY",
        )

    # 在同一 event loop tick 內原子取得鎖，防止併發請求產生 TOCTOU
    await scrape_lock.acquire()
    try:
        browsers = await asyncio.to_thread(config.detect_browsers)
        if not any(browsers.values()):
            raise ApiError(
                503,
                "本機找不到 Google Chrome 或 Microsoft Edge，無法開啟登入視窗。",
                "BROWSER_NOT_FOUND",
            )
        task_id = uuid.uuid4().hex[:12]
        _reset_task_state(
            task_id=task_id,
            task_type="login",
            stage="launching_browser",
            progress_pct=0,
            init_message="正在啟動獨立瀏覽器視窗，請在視窗中登入 Threads...",
        )
        _active_bg_task = asyncio.create_task(_run_login_task(task_id))
        return {"task_id": task_id, "status": "running"}
    except Exception:
        if scrape_lock.locked():
            scrape_lock.release()
        raise


@app.post("/api/scrape", status_code=202)
async def start_scrape(payload: ScrapeRequest) -> dict[str, str]:
    """啟動 Threads 指定帳號之背景爬取任務。"""
    global _active_bg_task, _active_scrape_username

    if _is_busy():
        raise ApiError(
            409,
            "目前已有登入或爬取任務正在執行中，請等待完成或先停止目前任務。",
            "TASK_BUSY",
        )

    # 在同一 event loop tick 內原子取得鎖，防止併發請求產生 TOCTOU
    await scrape_lock.acquire()
    try:
        browsers = await asyncio.to_thread(config.detect_browsers)
        if not any(browsers.values()):
            raise ApiError(
                503,
                "本機找不到 Google Chrome 或 Microsoft Edge，無法執行爬取任務。",
                "BROWSER_NOT_FOUND",
            )
        task_id = uuid.uuid4().hex[:12]
        _active_scrape_username = payload.username
        _reset_task_state(
            task_id=task_id,
            task_type="scrape",
            stage="launching_browser",
            progress_pct=5,
            result_username=payload.username,
            init_message=f"已建立 @{payload.username} 爬取任務，正在啟動瀏覽器...",
        )
        _active_bg_task = asyncio.create_task(_run_scrape_task(task_id, payload))
        return {
            "task_id": task_id,
            "status": "running",
            "username": payload.username,
        }
    except Exception:
        _active_scrape_username = None
        if scrape_lock.locked():
            scrape_lock.release()
        raise


@app.post("/api/task/cancel")
async def cancel_current_task() -> dict[str, Any]:
    """安全中斷進行中之登入或爬取任務（無任務執行時冪等回傳 200；二次呼叫可略過展開立即存檔）。"""
    if _is_busy():
        if _cancel_event.is_set() and _task_state.stage == "expanding_threads":
            _force_skip_expand_event.set()
            _task_state.add_log("warn", "收到第二次停止請求，將略過剩餘串文展開並立即寫入檔案...")
        else:
            _cancel_event.set()
            if _task_state.status in ("running", "waiting_confirm"):
                _task_state.status = "cancelling"
                _task_state.confirm_prompt = None
                _task_state.confirm_count = None
                _task_state.add_log(
                    "warn",
                    "已停止繼續捲動，將在完成已擷取貼文的整理／串文展開後存檔（展開期間再按一次可略過展開立即存檔）...",
                )
        _confirm_event.set()
        return {
            "status": _task_state.status,
            "task_id": _task_state.task_id,
            "cancelling": True,
        }
    return {
        "status": _task_state.status,
        "task_id": _task_state.task_id,
        "cancelling": False,
    }


@app.post("/api/task/confirm")
async def confirm_current_task(payload: ConfirmRequest) -> dict[str, str]:
    """回應爬蟲達門檻暫停時的繼續、停止或重設區間確認。"""
    global _confirm_decision
    if _task_state.status != "waiting_confirm":
        raise ApiError(
            409,
            "目前沒有等待確認的任務。",
            "NOT_WAITING_CONFIRM",
        )
    _confirm_decision = payload.action
    _confirm_event.set()
    return {"status": "accepted", "action": payload.action}


@app.get("/api/status")
async def get_task_status() -> dict[str, Any]:
    """查詢目前或最後一次任務之即時狀態、進度與記錄。"""
    return _task_state.to_dict(is_busy=_is_busy())


@app.get("/api/accounts")
async def list_accounts() -> list[dict[str, Any]]:
    """列出本地 收藏資料/ 中所有已快取的帳號摘要清單。"""
    return await asyncio.to_thread(exporter.list_cached_accounts)


@app.get("/api/accounts/{username}")
async def get_account_detail(username: str) -> dict[str, Any]:
    """取得指定帳號的完整快取 JSON 資料。"""
    try:
        valid_user = config.validate_username(username)
    except ValueError as exc:
        raise ApiError(400, str(exc), "VALIDATION_ERROR") from exc

    try:
        return await asyncio.to_thread(exporter.load_account_payload, valid_user)
    except FileNotFoundError as exc:
        raise ApiError(
            404, f"找不到帳號 @{valid_user} 的快取資料。", "ACCOUNT_NOT_FOUND"
        ) from exc


@app.get("/api/accounts/{username}/export")
async def export_account(
    username: str,
    format: str = Query(default="json"),
) -> Response:
    """匯出指定帳號之 JSON、Markdown、離線 HTML、CSV 或 Excel (.xlsx) 檔案。"""
    try:
        valid_user = config.validate_username(username)
    except ValueError as exc:
        raise ApiError(400, str(exc), "VALIDATION_ERROR") from exc

    fmt = (format or "").strip().lower()
    if fmt not in ("json", "md", "html", "csv", "xlsx"):
        raise ApiError(
            400,
            "匯出格式僅支援 json、md、html、csv 或 xlsx。",
            "VALIDATION_ERROR",
        )

    try:
        payload = await asyncio.to_thread(exporter.load_account_payload, valid_user)
    except FileNotFoundError as exc:
        raise ApiError(
            404, f"找不到帳號 @{valid_user} 的快取資料。", "ACCOUNT_NOT_FOUND"
        ) from exc

    filename = f"threads_{valid_user}.{fmt}"
    quoted_name = urllib.parse.quote(filename)
    headers = {
        "Content-Disposition": (
            f'attachment; filename="{filename}"; '
            f"filename*=UTF-8''{quoted_name}"
        )
    }

    if fmt == "csv":
        content_bytes = await asyncio.to_thread(exporter.render_csv, payload)
        return Response(
            content=content_bytes,
            media_type="text/csv; charset=utf-8",
            headers=headers,
        )

    if fmt == "xlsx":
        content_bytes = await asyncio.to_thread(exporter.render_xlsx, payload)
        return Response(
            content=content_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers=headers,
        )

    if fmt == "json":
        content_bytes = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        return Response(
            content=content_bytes,
            media_type="application/json; charset=utf-8",
            headers=headers,
        )

    if fmt == "md":
        md_text = await asyncio.to_thread(exporter.render_markdown, payload)
        return Response(
            content=md_text.encode("utf-8"),
            media_type="text/markdown; charset=utf-8",
            headers=headers,
        )

    html_text = await asyncio.to_thread(exporter.render_html, payload)
    return Response(
        content=html_text.encode("utf-8"),
        media_type="text/html; charset=utf-8",
        headers=headers,
    )


@app.delete("/api/accounts/{username}")
async def delete_account(username: str) -> dict[str, Any]:
    """刪除指定帳號的本地快取資料夾；若該帳號正在爬取中回傳 409。"""
    try:
        valid_user = config.validate_username(username)
    except ValueError as exc:
        raise ApiError(400, str(exc), "VALIDATION_ERROR") from exc

    if _is_busy() and _active_scrape_username == valid_user:
        raise ApiError(
            409,
            f"帳號 @{valid_user} 目前正在執行抓取任務中，無法刪除快取。",
            "TASK_BUSY",
        )

    try:
        await asyncio.to_thread(exporter.delete_account_cache, valid_user)
    except FileNotFoundError as exc:
        raise ApiError(
            404, f"找不到帳號 @{valid_user} 的快取資料。", "ACCOUNT_NOT_FOUND"
        ) from exc

    return {"deleted": True, "username": valid_user}


async def _trigger_graceful_shutdown() -> None:
    """短暫延遲讓 HTTP 回應送達前端後，通知 Uvicorn 優雅退出。"""
    await asyncio.sleep(0.25)
    if _uvicorn_server is not None:
        _uvicorn_server.should_exit = True


@app.post("/api/system/shutdown")
async def shutdown_system() -> dict[str, str]:
    """安全關閉本機服務：先中止進行中任務並清理瀏覽器，再優雅結束伺服器。"""
    if _is_busy():
        _cancel_event.set()
        _force_skip_expand_event.set()
        _confirm_event.set()
        _task_state.add_log("warn", "收到安全關閉指令，正在中止任務並結束服務...")
    asyncio.create_task(_trigger_graceful_shutdown())
    return {"status": "shutting_down"}

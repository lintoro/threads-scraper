"""Threads 帳號貼文匯出工具 v3.0 擴充 API 路由模組。

本模組掛載 v3.0 擴充功能端點：
- 掛載健康檢查：GET /api/extensions/ping
- 數據視覺化與整合報表匯出：GET /api/analytics/stats、POST /api/analytics/export
- 後續 Phase 3~4 將依序掛載單篇回應爬蟲（/api/replies/*）、趨勢關鍵字（/api/trends/*）與 LLM 分析端點。

注意：為避免模組載入期循環匯入，需要存取 `backend.app`（如 `ApiError`、`scrape_lock`、`_task_state`）時，
一律採用函式內延遲匯入。
"""

from __future__ import annotations

import asyncio
import json
import re
import urllib.parse
from typing import Any, Literal

from fastapi import APIRouter, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator

from backend.core import config, exporter

router = APIRouter()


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

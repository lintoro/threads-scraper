"""Threads 帳號貼文匯出工具 v3.0 擴充 API 路由模組。

本模組於 Phase 1 提供掛載驗證端點，後續 Phase 2~4 將依序掛載趨勢關鍵字（/api/trends/*）、
單篇回應爬蟲（/api/replies/*）與數據視覺化／LLM 分析（/api/analytics/*）端點。
注意：為避免循環匯入，後續於路由處理函式內需要存取 `scrape_lock` 或 `_task_state` 時，
一律採用函式內延遲匯入（`from backend import app as backend_app`）。
"""

from __future__ import annotations

from fastapi import APIRouter

router = APIRouter()


@router.get("/api/extensions/ping")
async def ping_extensions() -> dict[str, str]:
    """回傳 v3.0 擴充路由掛載狀態，供健康檢查與自動化測試驗證。"""
    return {"status": "ok", "version": "3.0-phase1"}

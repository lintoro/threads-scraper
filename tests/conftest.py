"""pytest 共用測試夾具與安全隔離設定。

確保所有測試均導向暫存目錄 (tmp_path)，絕對不觸及真實的「收藏資料/」或「.browser_profile/」，
且全面封鎖真實 Playwright 瀏覽器啟動。
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from backend import app as backend_app
from backend.core import config, scraper


@pytest.fixture(autouse=True)
def isolate_workspace_and_block_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[Path, None, None]:
    """自動隔離 DATA_DIR、BROWSER_PROFILE_DIR 與 TaskState，並封鎖真實瀏覽器啟動。"""
    fake_data_dir = tmp_path / "收藏資料"
    fake_profile_dir = tmp_path / ".browser_profile"
    monkeypatch.setattr(config, "DATA_DIR", fake_data_dir)
    monkeypatch.setattr(config, "BROWSER_PROFILE_DIR", fake_profile_dir)

    def _forbid_real_browser(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("自動化測試嚴禁啟動真實 Playwright 瀏覽器！")

    monkeypatch.setattr(scraper, "async_playwright", _forbid_real_browser)

    # 重設後端全域任務狀態，避免測試間互相污染
    _reset_backend_state()
    yield tmp_path
    _reset_backend_state()


def _reset_backend_state() -> None:
    """清理 backend.app 全域任務狀態與鎖。"""
    backend_app._task_state = backend_app.TaskState()
    backend_app._cancel_event = asyncio.Event()
    backend_app._force_skip_expand_event = asyncio.Event()
    backend_app._confirm_event = asyncio.Event()
    backend_app._confirm_decision = None
    backend_app._active_bg_task = None
    backend_app._active_scrape_username = None
    if backend_app.scrape_lock.locked():
        backend_app.scrape_lock.release()


@pytest.fixture()
def api_client() -> Generator[TestClient, None, None]:
    """建立綁定本機 Host (http://127.0.0.1) 的 FastAPI TestClient。"""
    with TestClient(backend_app.app, base_url="http://127.0.0.1") as client:
        yield client


@pytest.fixture()
def sample_collected_posts() -> dict[str, dict[str, Any]]:
    """提供涵蓋多種分類與邊界情境的範例貼文資料字典。"""
    return {
        "threads:101": {
            "id": "101",
            "code": "C_POST_101",
            "category": "threads",
            "category_label": "串文",
            "url": "https://www.threads.com/@demo_user/post/C_POST_101",
            "username": "demo_user",
            "published_at": "2026-03-10T12:00:00+08:00",
            "timestamp": 1773115200,
            "text": "第一篇正常串文內容",
            "like_count": 42,
            "reply_count": 5,
            "repost_count": 3,
            "media_urls": [
                "https://cdn.example.com/a.jpg",
                "https://cdn.example.com/b.mp4",
            ],
            "reply_to_url": None,
            "quoted_post_url": "https://www.threads.com/@other_user/post/Q_999",
            "is_reply": False,
        },
        "replies:102": {
            "id": "102",
            "code": "C_POST_102",
            "category": "replies",
            "category_label": "回覆",
            "url": "https://www.threads.com/@demo_user/post/C_POST_102",
            "username": "demo_user",
            "published_at": "2026-03-09T09:30:00+08:00",
            "timestamp": 1773019800,
            "text": "=HYPERLINK(\"http://evil.example\",\"click\")",
            "like_count": 10,
            "reply_count": 1,
            "repost_count": 0,
            "media_urls": [],
            "reply_to_url": "https://www.threads.com/@parent_user/post/P_001",
            "quoted_post_url": None,
            "is_reply": True,
        },
    }

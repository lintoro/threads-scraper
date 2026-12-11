"""測試 FastAPI 後端安全防禦中介層、任務狀態機、驗證規則與帳號匯出 API。"""

from __future__ import annotations

import asyncio
import csv
import io
import time
import zipfile
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend import app as backend_app
from backend.core import config, exporter, scraper

_XHR_HEADERS = {"X-Requested-With": "XMLHttpRequest"}


def _wait_until_not_busy(client: TestClient, timeout: float = 2.0) -> dict[str, Any]:
    """輪詢 /api/status 直到背景任務完成釋放鎖（僅限測試快速 mock 任務）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get("/api/status")
        data = resp.json()
        if not data.get("is_busy"):
            return data
        time.sleep(0.01)
    raise TimeoutError("背景測試任務未在期限內結束")


class TestLocalSecurityMiddleware:
    """測試 Host 白名單、CSRF 寫入防護、Body 上限與安全標頭。"""

    @pytest.mark.parametrize(
        "bad_host",
        ["evil.com", "testserver", "127.0.0.1.nip.io", "192.168.1.10:8000", ""],
    )
    def test_forbidden_host_returns_403(
        self, api_client: TestClient, bad_host: str
    ) -> None:
        """非本機 Host 標頭必須回傳 403 FORBIDDEN_HOST。"""
        resp = api_client.get("/api/health", headers={"Host": bad_host})
        assert resp.status_code == 403
        assert resp.json()["code"] == "FORBIDDEN_HOST"

    @pytest.mark.parametrize(
        "good_host",
        ["127.0.0.1", "127.0.0.1:8000", "localhost", "localhost:8000", "[::1]:8000"],
    )
    def test_allowed_local_hosts_pass(
        self, api_client: TestClient, good_host: str
    ) -> None:
        """合法本機 Host（含 port）應正常通過。"""
        resp = api_client.get("/api/health", headers={"Host": good_host})
        assert resp.status_code == 200

    def test_write_requests_require_xhr_header(self, api_client: TestClient) -> None:
        """POST 與 DELETE 缺乏 X-Requested-With: XMLHttpRequest 應回傳 403。"""
        post_resp = api_client.post("/api/task/cancel")
        assert post_resp.status_code == 403
        assert post_resp.json()["code"] == "CSRF_HEADER_REQUIRED"

        del_resp = api_client.delete("/api/accounts/demo_user")
        assert del_resp.status_code == 403
        assert del_resp.json()["code"] == "CSRF_HEADER_REQUIRED"

    @pytest.mark.parametrize(
        "bad_origin",
        ["https://evil.example", "http://192.168.1.5:8000", "null"],
    )
    def test_cross_origin_rejected(
        self, api_client: TestClient, bad_origin: str
    ) -> None:
        """非同源 Origin 必須回傳 403 FORBIDDEN_ORIGIN。"""
        resp = api_client.post(
            "/api/task/cancel",
            headers={**_XHR_HEADERS, "Origin": bad_origin},
        )
        assert resp.status_code == 403
        assert resp.json()["code"] == "FORBIDDEN_ORIGIN"

    def test_local_origin_allowed(self, api_client: TestClient) -> None:
        """本機同源 Origin 搭配 X-Requested-With 應正常放行。"""
        resp = api_client.post(
            "/api/task/cancel",
            headers={**_XHR_HEADERS, "Origin": "http://localhost:8000"},
        )
        assert resp.status_code == 200

    def test_body_exceeding_64kb_returns_413(self, api_client: TestClient) -> None:
        """超過 64 KB 的請求主體必須回傳 413 PAYLOAD_TOO_LARGE。"""
        oversized = b"x" * (65 * 1024)
        resp = api_client.post(
            "/api/scrape",
            content=oversized,
            headers={**_XHR_HEADERS, "Content-Type": "application/json"},
        )
        assert resp.status_code == 413
        assert resp.json()["code"] == "PAYLOAD_TOO_LARGE"

    def test_security_headers_csp_and_no_store(self, api_client: TestClient) -> None:
        """首頁與 API 回應皆須包含嚴格 CSP、no-store 與防嗅探/嵌入標頭。"""
        for path in ("/", "/api/health"):
            resp = api_client.get(path)
            assert resp.status_code == 200
            assert resp.headers.get("Cache-Control") == "no-store"
            assert resp.headers.get("X-Content-Type-Options") == "nosniff"
            assert resp.headers.get("X-Frame-Options") == "DENY"
            csp = resp.headers.get("Content-Security-Policy", "")
            assert "default-src 'self'" in csp
            assert "frame-ancestors 'none'" in csp
            assert "cdn" not in csp.lower()


class TestBasicEndpoints:
    """測試首頁、健康檢查與任務狀態端點。"""

    def test_root_returns_dashboard_html(self, api_client: TestClient) -> None:
        """GET / 應回傳單頁式 HTML 儀表板。"""
        resp = api_client.get("/")
        assert resp.status_code == 200
        assert "text/html" in resp.headers.get("content-type", "")
        assert "Threads" in resp.text

    def test_health_and_initial_status(
        self, api_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GET /api/health 與 GET /api/status 應正確反映環境與閒置狀態。"""
        monkeypatch.setattr(
            config, "detect_browsers", lambda: {"chrome": True, "msedge": False}
        )
        health = api_client.get("/api/health").json()
        assert health == {
            "status": "ok",
            "browsers": {"chrome": True, "msedge": False},
            "browser_ready": True,
            "has_login_profile": False,
            "is_busy": False,
        }

        status = api_client.get("/api/status").json()
        assert status["status"] == "idle"
        assert status["stage"] == "idle"
        assert status["progress_pct"] == 0
        assert status["is_busy"] is False
        assert status["logs"] == []


class TestScrapeAndTaskLifecycle:
    """測試 POST /api/scrape 參數驗證、並發鎖定 409 與取消冪等性。"""

    @pytest.mark.parametrize(
        "payload",
        [
            {"username": "../bad"},
            {"username": "CON"},
            {"username": "user."},
            {"username": ""},
            {"username": "valid_user", "since": "2026-03-10", "until": "2026-03-01"},
            {"username": "valid_user", "since": "2026/03/01"},
            {"username": "valid_user", "since": "2026-02-30"},
            {"username": "valid_user", "max_idle": 0},
            {"username": "valid_user", "max_idle": 51},
            {"username": "valid_user", "confirm_threshold": -1},
            {"username": "valid_user", "confirm_threshold": 50001},
            {"username": "valid_user", "tabs": []},
            {"username": "valid_user", "tabs": ["invalid_tab"]},
        ],
    )
    def test_scrape_validation_errors_return_400(
        self, api_client: TestClient, payload: dict[str, Any]
    ) -> None:
        """所有非法請求參數應將 422 統一轉為 400 VALIDATION_ERROR。"""
        resp = api_client.post("/api/scrape", json=payload, headers=_XHR_HEADERS)
        assert resp.status_code == 400
        body = resp.json()
        assert body["code"] == "VALIDATION_ERROR"
        assert isinstance(body["detail"], str) and body["detail"]

    def test_scrape_returns_503_when_no_browser_found(
        self, api_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """本機找不到 Chrome 或 Edge 時應回傳 503 BROWSER_NOT_FOUND。"""
        monkeypatch.setattr(
            config, "detect_browsers", lambda: {"chrome": False, "msedge": False}
        )
        resp = api_client.post(
            "/api/scrape",
            json={"username": "valid_user"},
            headers=_XHR_HEADERS,
        )
        assert resp.status_code == 503
        assert resp.json()["code"] == "BROWSER_NOT_FOUND"

    def test_scrape_success_and_busy_conflict_409_and_cancel(
        self, api_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """成功建立抓取任務應回 202，進行中再請求應回 409，取消後釋放鎖。"""
        monkeypatch.setattr(
            config, "detect_browsers", lambda: {"chrome": True, "msedge": False}
        )

        gate = asyncio.Event()

        async def fake_scrape_account_async(
            *,
            username: str,
            tabs: list[str],
            since: str | None,
            until: str | None,
            expand_threads: bool,
            max_idle: int,
            cancel_event: asyncio.Event,
            on_progress: Any,
            output_base: Any = None,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            on_progress(
                "scraping_tab",
                f"測試抓取 @{username}",
                current_tab=tabs[0],
                loaded_count=3,
                progress_pct=45,
            )
            while not gate.is_set() and not cancel_event.is_set():
                await asyncio.sleep(0.01)
            return {
                "username": username,
                "total_posts": 3,
                "paths": {},
                "cancelled": cancel_event.is_set(),
            }

        monkeypatch.setattr(scraper, "scrape_account_async", fake_scrape_account_async)

        # 1) 啟動任務成功回 202
        start_resp = api_client.post(
            "/api/scrape",
            json={"username": "@Demo_User", "tabs": ["threads", "reposts"]},
            headers=_XHR_HEADERS,
        )
        assert start_resp.status_code == 202
        start_body = start_resp.json()
        assert start_body["status"] == "running"
        assert start_body["username"] == "demo_user"
        assert start_body["task_id"]

        # 2) 忙碌時再度發起抓取或登入皆應回 409 TASK_BUSY
        busy_scrape = api_client.post(
            "/api/scrape",
            json={"username": "another_user"},
            headers=_XHR_HEADERS,
        )
        assert busy_scrape.status_code == 409
        assert busy_scrape.json()["code"] == "TASK_BUSY"

        busy_login = api_client.post("/api/auth/login", headers=_XHR_HEADERS)
        assert busy_login.status_code == 409
        assert busy_login.json()["code"] == "TASK_BUSY"

        # 3) 放行模擬任務並驗證完成狀態
        gate.set()
        final_status = _wait_until_not_busy(api_client)
        assert final_status["status"] == "completed"
        assert final_status["stage"] == "done"
        assert final_status["progress_pct"] == 100
        assert final_status["loaded_count"] == 3

        # 4) 閒置時呼叫 /api/task/cancel 具備冪等性 (200)
        idle_cancel_1 = api_client.post("/api/task/cancel", headers=_XHR_HEADERS)
        idle_cancel_2 = api_client.post("/api/task/cancel", headers=_XHR_HEADERS)
        assert idle_cancel_1.status_code == 200
        assert idle_cancel_1.json()["cancelling"] is False
        assert idle_cancel_2.status_code == 200
        assert idle_cancel_2.json()["cancelling"] is False

    def test_active_task_cancel_transitions_to_cancelled(
        self, api_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """進行中任務呼叫 /api/task/cancel 應中斷任務並收斂為 cancelled。"""
        monkeypatch.setattr(
            config, "detect_browsers", lambda: {"chrome": True, "msedge": False}
        )

        async def fake_wait_until_cancelled(
            *,
            cancel_event: asyncio.Event,
            on_progress: Any,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            on_progress("scraping_tab", "抓取進行中", current_tab="threads", loaded_count=1)
            while not cancel_event.is_set():
                await asyncio.sleep(0.01)
            return {"username": "demo_user", "total_posts": 1, "paths": {}, "cancelled": True}

        monkeypatch.setattr(scraper, "scrape_account_async", fake_wait_until_cancelled)

        resp = api_client.post(
            "/api/scrape",
            json={"username": "demo_user"},
            headers=_XHR_HEADERS,
        )
        assert resp.status_code == 202

        cancel_resp = api_client.post("/api/task/cancel", headers=_XHR_HEADERS)
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["cancelling"] is True

        final_status = _wait_until_not_busy(api_client)
        assert final_status["status"] == "cancelled"
        assert final_status["stage"] == "done"

    def test_login_endpoint_and_profile_locked_error(
        self, api_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """POST /api/auth/login 應回 202，遇到 BrowserProfileLockedError 時狀態轉為 failed 並明確提示。"""
        monkeypatch.setattr(
            config, "detect_browsers", lambda: {"chrome": False, "msedge": True}
        )

        async def fake_locked_login(**_kwargs: Any) -> None:
            raise scraper.BrowserProfileLockedError("ProcessSingleton locked")

        monkeypatch.setattr(scraper, "run_interactive_login", fake_locked_login)

        resp = api_client.post("/api/auth/login", headers=_XHR_HEADERS)
        assert resp.status_code == 202
        assert resp.json()["status"] == "running"

        final_status = _wait_until_not_busy(api_client)
        assert final_status["status"] == "failed"
        assert final_status["task_type"] == "login"
        assert "ProcessSingleton" in (final_status["error"] or "")

    def test_scrape_passes_headless_and_confirm_threshold(
        self, api_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """POST /api/scrape 應接受 headless 與 confirm_threshold 並正確傳遞給核心層。"""
        monkeypatch.setattr(
            config, "detect_browsers", lambda: {"chrome": True, "msedge": False}
        )
        captured: dict[str, Any] = {}

        async def fake_scrape(**kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            return {"username": kwargs["username"], "total_posts": 0, "paths": {}, "cancelled": False}

        monkeypatch.setattr(scraper, "scrape_account_async", fake_scrape)

        resp = api_client.post(
            "/api/scrape",
            json={
                "username": "demo_user",
                "headless": False,
                "confirm_threshold": 120,
            },
            headers=_XHR_HEADERS,
        )
        assert resp.status_code == 202
        final_status = _wait_until_not_busy(api_client)
        assert final_status["status"] == "completed"
        assert captured["headless"] is False
        assert captured["confirm_threshold"] == 120
        assert callable(captured["on_confirm"])

    def test_confirm_not_waiting_returns_409_and_invalid_action_returns_400(
        self, api_client: TestClient
    ) -> None:
        """未處於 waiting_confirm 時呼叫 /api/task/confirm 應回 409，無效 action 應回 400。"""
        not_waiting = api_client.post(
            "/api/task/confirm",
            json={"action": "continue"},
            headers=_XHR_HEADERS,
        )
        assert not_waiting.status_code == 409
        assert not_waiting.json()["code"] == "NOT_WAITING_CONFIRM"

        invalid_action = api_client.post(
            "/api/task/confirm",
            json={"action": "skip"},
            headers=_XHR_HEADERS,
        )
        assert invalid_action.status_code == 400
        assert invalid_action.json()["code"] == "VALIDATION_ERROR"

    @pytest.mark.parametrize("action", ["continue", "stop", "reset"])
    def test_confirm_actions_wake_waiting_task(
        self,
        api_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        action: str,
    ) -> None:
        """模擬任務進入 waiting_confirm 後，continue/stop/reset 應正確喚醒並更新狀態。"""
        monkeypatch.setattr(
            config, "detect_browsers", lambda: {"chrome": True, "msedge": False}
        )
        decisions: list[bool] = []

        async def fake_scrape_with_confirm(
            *,
            username: str,
            on_confirm: Any,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            should_continue = await on_confirm(500)
            decisions.append(should_continue)
            return {
                "username": username,
                "total_posts": 500,
                "paths": {},
                "cancelled": not should_continue,
            }

        monkeypatch.setattr(scraper, "scrape_account_async", fake_scrape_with_confirm)

        start_resp = api_client.post(
            "/api/scrape",
            json={"username": "demo_user", "confirm_threshold": 500},
            headers=_XHR_HEADERS,
        )
        assert start_resp.status_code == 202

        # 等待任務進入 waiting_confirm
        deadline = time.monotonic() + 2.0
        status_data: dict[str, Any] = {}
        while time.monotonic() < deadline:
            status_data = api_client.get("/api/status").json()
            if status_data.get("status") == "waiting_confirm":
                break
            time.sleep(0.01)

        assert status_data["status"] == "waiting_confirm"
        assert status_data["stage"] == "waiting_confirm"
        assert status_data["confirm_count"] == 500
        assert status_data["confirm_prompt"]

        confirm_resp = api_client.post(
            "/api/task/confirm",
            json={"action": action},
            headers=_XHR_HEADERS,
        )
        assert confirm_resp.status_code == 200
        assert confirm_resp.json() == {"status": "accepted", "action": action}

        final_status = _wait_until_not_busy(api_client)
        if action == "continue":
            assert decisions == [True]
            assert final_status["status"] == "completed"
            assert final_status["confirm_action"] is None
        else:
            assert decisions == [False]
            assert final_status["status"] == "cancelled"
            assert final_status["confirm_action"] == action


class TestAccountsEndpoints:
    """測試帳號快取清單、詳細 payload、4 種格式匯出與刪除端點。"""

    def test_accounts_list_detail_exports_and_delete(
        self,
        api_client: TestClient,
        sample_collected_posts: dict[str, dict[str, Any]],
    ) -> None:
        """驗證帳號清單、完整讀取、4 種格式匯出下載與 DELETE 行為。"""
        exporter.save_all_formats(
            config.DATA_DIR / "demo_user" / "threads_demo_user",
            "demo_user",
            sample_collected_posts,
        )

        # 清單
        list_resp = api_client.get("/api/accounts")
        assert list_resp.status_code == 200
        accounts = list_resp.json()
        assert len(accounts) == 1
        assert accounts[0]["username"] == "demo_user"
        assert accounts[0]["total_posts"] == 2

        # 完整 payload
        detail_resp = api_client.get("/api/accounts/demo_user")
        assert detail_resp.status_code == 200
        detail = detail_resp.json()
        assert detail["username"] == "demo_user"
        assert len(detail["posts"]) == 2

        # 5 種匯出格式驗證
        expected_types = {
            "json": "application/json",
            "md": "text/markdown",
            "html": "text/html",
            "csv": "text/csv",
            "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        }
        for fmt, mime_prefix in expected_types.items():
            exp_resp = api_client.get(f"/api/accounts/demo_user/export?format={fmt}")
            assert exp_resp.status_code == 200
            assert mime_prefix in exp_resp.headers.get("content-type", "")
            disp = exp_resp.headers.get("content-disposition", "")
            assert "attachment" in disp
            assert f"threads_demo_user.{fmt}" in disp

            if fmt == "csv":
                assert exp_resp.content.startswith(b"\xef\xbb\xbf")
                rows = list(csv.reader(io.StringIO(exp_resp.content.decode("utf-8-sig"))))
                # 確認 102 筆的 =HYPERLINK 已被跳脫
                assert rows[2][3].startswith("'=")
            elif fmt == "xlsx":
                with zipfile.ZipFile(io.BytesIO(exp_resp.content), "r") as zf:
                    assert "xl/worksheets/sheet1.xml" in zf.namelist()

        # 不支援的匯出格式回 400
        bad_fmt = api_client.get("/api/accounts/demo_user/export?format=pdf")
        assert bad_fmt.status_code == 400
        assert bad_fmt.json()["code"] == "VALIDATION_ERROR"

        # 刪除存在帳號回 200，之後再查與再刪皆回 404
        del_resp = api_client.delete("/api/accounts/demo_user", headers=_XHR_HEADERS)
        assert del_resp.status_code == 200
        assert del_resp.json() == {"deleted": True, "username": "demo_user"}

        not_found_get = api_client.get("/api/accounts/demo_user")
        assert not_found_get.status_code == 404
        assert not_found_get.json()["code"] == "ACCOUNT_NOT_FOUND"

        not_found_del = api_client.delete("/api/accounts/demo_user", headers=_XHR_HEADERS)
        assert not_found_del.status_code == 404
        assert not_found_del.json()["code"] == "ACCOUNT_NOT_FOUND"

    def test_delete_active_scraping_account_returns_409(
        self,
        api_client: TestClient,
        sample_collected_posts: dict[str, dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """當目標帳號正在執行抓取任務時，DELETE 必須拒絕並回傳 409 TASK_BUSY。"""
        exporter.save_all_formats(
            config.DATA_DIR / "demo_user" / "threads_demo_user",
            "demo_user",
            sample_collected_posts,
        )
        monkeypatch.setattr(
            config, "detect_browsers", lambda: {"chrome": True, "msedge": False}
        )

        gate = asyncio.Event()

        async def fake_hold(**_kwargs: Any) -> dict[str, Any]:
            while not gate.is_set():
                await asyncio.sleep(0.01)
            return {"username": "demo_user", "total_posts": 0, "paths": {}, "cancelled": False}

        monkeypatch.setattr(scraper, "scrape_account_async", fake_hold)

        start_resp = api_client.post(
            "/api/scrape",
            json={"username": "demo_user"},
            headers=_XHR_HEADERS,
        )
        assert start_resp.status_code == 202
        assert backend_app._active_scrape_username == "demo_user"

        conflict_del = api_client.delete("/api/accounts/demo_user", headers=_XHR_HEADERS)
        assert conflict_del.status_code == 409
        assert conflict_del.json()["code"] == "TASK_BUSY"
        assert (config.DATA_DIR / "demo_user").is_dir()

        gate.set()
        _wait_until_not_busy(api_client)


class TestSystemShutdown:
    """測試安全關閉端點 /api/system/shutdown。"""

    def test_shutdown_requires_xhr_header_and_sets_should_exit(
        self, api_client: TestClient
    ) -> None:
        """缺少 X-Requested-With 應回 403；合法呼叫應回 200 並觸發 server.should_exit。"""
        no_xhr = api_client.post("/api/system/shutdown")
        assert no_xhr.status_code == 403

        class DummyServer:
            should_exit = False

        dummy = DummyServer()
        backend_app.register_uvicorn_server(dummy)
        try:
            resp = api_client.post("/api/system/shutdown", headers=_XHR_HEADERS)
            assert resp.status_code == 200
            assert resp.json() == {"status": "shutting_down"}
            time.sleep(0.35)
            assert dummy.should_exit is True
        finally:
            backend_app.register_uvicorn_server(None)


class TestSpecialSymbolUsernamesInApi:
    """測試帳號含句點與底線（如 rise.nishino_01）於 API 各端點之完整相容性。"""

    def test_dotted_and_underscored_username_full_lifecycle(
        self,
        api_client: TestClient,
        sample_collected_posts: dict[str, dict[str, Any]],
    ) -> None:
        """含 . 與 _ 的帳號在 GET 詳情、匯出 .xlsx/.csv 與 DELETE 皆應正常運作。"""
        username = "rise.nishino_01"
        exporter.save_all_formats(
            exporter.account_json_path(username),
            username,
            sample_collected_posts,
        )

        detail_resp = api_client.get(f"/api/accounts/{username}")
        assert detail_resp.status_code == 200
        assert detail_resp.json()["username"] == username

        xlsx_resp = api_client.get(f"/api/accounts/{username}/export?format=xlsx")
        assert xlsx_resp.status_code == 200
        assert f"threads_{username}.xlsx" in xlsx_resp.headers["content-disposition"]

        del_resp = api_client.delete(f"/api/accounts/{username}", headers=_XHR_HEADERS)
        assert del_resp.status_code == 200
        assert del_resp.json() == {"deleted": True, "username": username}


class TestModesAndForceSkipExpandApi:
    """測試 mode 參數驗證與二次取消略過串文展開機制。"""

    def test_scrape_mode_validation_and_forwarding(
        self,
        api_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """mode 僅接受 overwrite/incremental/backfill，無效值回 400。"""
        bad = api_client.post(
            "/api/scrape",
            json={"username": "demo_user", "mode": "invalid_mode"},
            headers=_XHR_HEADERS,
        )
        assert bad.status_code == 400
        assert bad.json()["code"] == "VALIDATION_ERROR"

        captured: dict[str, Any] = {}
        monkeypatch.setattr(
            config, "detect_browsers", lambda: {"chrome": True, "msedge": False}
        )

        async def fake_scrape(**kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            return {
                "username": kwargs["username"],
                "total_posts": 0,
                "paths": {},
                "cancelled": False,
            }

        monkeypatch.setattr(scraper, "scrape_account_async", fake_scrape)
        ok = api_client.post(
            "/api/scrape",
            json={"username": "demo_user", "mode": "incremental"},
            headers=_XHR_HEADERS,
        )
        assert ok.status_code == 202
        _wait_until_not_busy(api_client)
        assert captured["mode"] == "incremental"

    def test_second_cancel_during_expanding_sets_force_skip_event(
        self,
        api_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """展開長串文期間再次呼叫 /api/task/cancel 應設定 _force_skip_expand_event。"""
        monkeypatch.setattr(
            config, "detect_browsers", lambda: {"chrome": True, "msedge": False}
        )
        expanding_started = asyncio.Event()
        skip_seen = False

        async def fake_scrape(
            *,
            on_progress: Any,
            force_skip_expand_event: asyncio.Event,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            nonlocal skip_seen
            on_progress("expanding_threads", "展開測試串文中...")
            expanding_started.set()
            while not force_skip_expand_event.is_set():
                await asyncio.sleep(0.01)
            skip_seen = True
            return {"username": "demo_user", "total_posts": 1, "paths": {}, "cancelled": True}

        monkeypatch.setattr(scraper, "scrape_account_async", fake_scrape)
        start = api_client.post(
            "/api/scrape",
            json={"username": "demo_user", "expand_threads": True},
            headers=_XHR_HEADERS,
        )
        assert start.status_code == 202

        for _ in range(50):
            if backend_app._task_state.stage == "expanding_threads":
                break
            time.sleep(0.01)

        # 第一次停止：只設定 _cancel_event
        c1 = api_client.post("/api/task/cancel", headers=_XHR_HEADERS)
        assert c1.status_code == 200
        assert backend_app._cancel_event.is_set() is True
        assert backend_app._force_skip_expand_event.is_set() is False

        # 第二次停止：設定 _force_skip_expand_event 解除阻塞
        c2 = api_client.post("/api/task/cancel", headers=_XHR_HEADERS)
        assert c2.status_code == 200
        _wait_until_not_busy(api_client)
        assert skip_seen is True

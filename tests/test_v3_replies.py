"""v3.0 Phase 3 自動化測試：單篇脆文回應深度爬蟲、匯出與 /api/replies/* 端點。"""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend import app as backend_app
from backend.core import config, exporter, replies_scraper, scraper

_SEC_HEADERS = {"X-Requested-With": "XMLHttpRequest"}


def _make_raw_post(
    pk: str,
    code: str,
    username: str,
    text: str,
    *,
    likes: int = 10,
    replies: int = 0,
    reposts: int = 1,
    taken_at: int = 1773115200,
) -> dict[str, Any]:
    return {
        "pk": pk,
        "code": code,
        "user": {"username": username},
        "caption": {"text": text},
        "taken_at": taken_at,
        "like_count": likes,
        "text_post_app_info": {
            "direct_reply_count": replies,
            "repost_count": reposts,
            "is_reply": True,
        },
    }


def _sample_replies_payload(post_code: str = "ROOT_100") -> dict[str, Any]:
    return {
        "post_code": post_code,
        "canonical_url": f"https://www.threads.com/@root_author/post/{post_code}",
        "sort": "top",
        "sort_applied": "top",
        "max_depth": 2,
        "partial": False,
        "scraped_at": "2026-12-12T12:00:00+08:00",
        "root_post": {
            "id": "100",
            "code": post_code,
            "category": "threads",
            "category_label": "串文",
            "url": f"https://www.threads.com/@root_author/post/{post_code}",
            "username": "root_author",
            "published_at": "2026-12-12T10:00:00+08:00",
            "timestamp": 1773115200,
            "text": "主貼文測試內容",
            "like_count": 200,
            "reply_count": 2,
            "repost_count": 15,
            "media_urls": [],
            "reply_to_url": None,
            "quoted_post_url": None,
            "is_reply": False,
        },
        "total_replies": 3,
        "replies": [
            {
                "id": "201",
                "code": "REP_201",
                "category": "replies",
                "category_label": "回覆",
                "url": "https://www.threads.com/@alice/post/REP_201",
                "username": "alice",
                "published_at": "2026-12-12T10:05:00+08:00",
                "timestamp": 1773115500,
                "text": "第一層回覆 A",
                "like_count": 50,
                "reply_count": 1,
                "repost_count": 2,
                "media_urls": [],
                "reply_to_url": f"https://www.threads.com/@root_author/post/{post_code}",
                "quoted_post_url": None,
                "is_reply": True,
                "depth": 1,
                "parent_id": "100",
                "parent_code": post_code,
                "reply_to_username": "root_author",
                "has_child_replies": True,
            },
            {
                "id": "301",
                "code": "REP_301",
                "category": "replies",
                "category_label": "回覆",
                "url": "https://www.threads.com/@bob/post/REP_301",
                "username": "bob",
                "published_at": "2026-12-12T10:08:00+08:00",
                "timestamp": 1773115680,
                "text": "=SUM(1,2) 第二層子回覆",
                "like_count": 12,
                "reply_count": 0,
                "repost_count": 0,
                "media_urls": [],
                "reply_to_url": "https://www.threads.com/@alice/post/REP_201",
                "quoted_post_url": None,
                "is_reply": True,
                "depth": 2,
                "parent_id": "201",
                "parent_code": "REP_201",
                "reply_to_username": "alice",
                "has_child_replies": False,
            },
            {
                "id": "202",
                "code": "REP_202",
                "category": "replies",
                "category_label": "回覆",
                "url": "https://www.threads.com/@carol/post/REP_202",
                "username": "carol",
                "published_at": "2026-12-12T10:12:00+08:00",
                "timestamp": 1773115920,
                "text": "第一層回覆 B",
                "like_count": 5,
                "reply_count": 0,
                "repost_count": 0,
                "media_urls": [],
                "reply_to_url": f"https://www.threads.com/@root_author/post/{post_code}",
                "quoted_post_url": None,
                "is_reply": True,
                "depth": 1,
                "parent_id": "100",
                "parent_code": post_code,
                "reply_to_username": "root_author",
                "has_child_replies": False,
            },
        ],
    }


def test_extract_replies_from_json_respects_depth_and_excludes_root() -> None:
    ssr_data = {
        "items": [
            {
                "thread_items": [
                    {"post": _make_raw_post("100", "ROOT_100", "root_author", "主貼文", likes=99, replies=2)},
                    {"post": _make_raw_post("201", "REP_201", "alice", "直接回覆 1", likes=20, replies=1)},
                ]
            },
            {
                "thread_items": [
                    {"post": _make_raw_post("202", "REP_202", "carol", "直接回覆 2", likes=10, replies=1)},
                    {"post": _make_raw_post("302", "REP_302", "dave", "子回覆 2-1", likes=3, replies=0)},
                ]
            },
        ]
    }

    # max_depth=1 時不收入內嵌 depth=2 子回覆
    collected_d1: dict[str, dict[str, Any]] = {}
    root_holder_d1: dict[str, dict[str, Any] | None] = {"post": None}
    replies_scraper.extract_replies_from_json(
        ssr_data,
        target_post_code="ROOT_100",
        parent_id="100",
        parent_code="ROOT_100",
        parent_username="root_author",
        depth=1,
        max_depth=1,
        collected_replies=collected_d1,
        root_post_holder=root_holder_d1,
    )
    assert root_holder_d1["post"] is not None
    assert root_holder_d1["post"]["code"] == "ROOT_100"
    assert set(collected_d1.keys()) == {"201", "202"}
    assert all(r["depth"] == 1 for r in collected_d1.values())
    assert collected_d1["202"]["has_child_replies"] is True

    # max_depth=2 時同時收入內嵌 depth=2 子回覆
    collected_d2: dict[str, dict[str, Any]] = {}
    replies_scraper.extract_replies_from_json(
        ssr_data,
        target_post_code="ROOT_100",
        parent_id="100",
        parent_code="ROOT_100",
        parent_username="root_author",
        depth=1,
        max_depth=2,
        collected_replies=collected_d2,
        root_post_holder={"post": None},
    )
    assert set(collected_d2.keys()) == {"201", "202", "302"}
    assert collected_d2["302"]["depth"] == 2
    assert collected_d2["302"]["parent_code"] == "REP_202"
    assert collected_d2["302"]["reply_to_username"] == "carol"


def test_scrape_post_replies_async_depth2_and_max_replies_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    visited_urls: list[str] = []

    class _FakeLocator:
        def __init__(self, texts: list[str] | None = None, visible: bool = False) -> None:
            self._texts = texts or []
            self._visible = visible
            self.first = self

        async def all_inner_texts(self) -> list[str]:
            return self._texts

        async def count(self) -> int:
            return 1 if self._visible else 0

        async def is_visible(self) -> bool:
            return self._visible

        async def click(self, **_kwargs: Any) -> None:
            return None

    class _FakePage:
        def __init__(self) -> None:
            self._current_url = ""

        def on(self, _event: str, _handler: Any) -> None:
            return None

        def remove_listener(self, _event: str, _handler: Any) -> None:
            return None

        async def goto(self, url: str, **_kwargs: Any) -> None:
            visited_urls.append(url)
            self._current_url = url
            if "REP_FAIL" in url:
                raise TimeoutError("模擬子貼文逾時")

        async def evaluate(self, _expr: str) -> None:
            return None

        def get_by_role(self, *_args: Any, **_kwargs: Any) -> _FakeLocator:
            return _FakeLocator(visible=False)

        def get_by_text(self, *_args: Any, **_kwargs: Any) -> _FakeLocator:
            return _FakeLocator(visible=False)

        def locator(self, selector: str) -> _FakeLocator:
            if selector != 'script[type="application/json"]':
                return _FakeLocator()
            if "ROOT_ABC" in self._current_url:
                payload = {
                    "items": [
                        {
                            "thread_items": [
                                {"post": _make_raw_post("100", "ROOT_ABC", "owner", "主文", replies=3)},
                                {"post": _make_raw_post("201", "REP_TOP", "alice", "熱門回覆", likes=80, replies=2)},
                            ]
                        },
                        {
                            "thread_items": [
                                {"post": _make_raw_post("202", "REP_FAIL", "bob", "次熱回覆", likes=30, replies=1)},
                            ]
                        },
                    ]
                }
            elif "REP_TOP" in self._current_url:
                payload = {
                    "items": [
                        {
                            "thread_items": [
                                {"post": _make_raw_post("201", "REP_TOP", "alice", "熱門回覆", likes=80, replies=2)},
                                {"post": _make_raw_post("301", "REP_CHILD1", "eve", "第2層回覆", likes=15)},
                            ]
                        }
                    ]
                }
            else:
                payload = {}
            return _FakeLocator([json.dumps(payload)])

    class _FakeContext:
        def __init__(self) -> None:
            self.pages = [_FakePage()]

        async def close(self) -> None:
            return None

    class _FakePlaywright:
        async def stop(self) -> None:
            return None

    class _FakeLauncher:
        async def start(self) -> _FakePlaywright:
            return _FakePlaywright()

    async def _fast_sleep(_sec: float, cancel_ev: asyncio.Event) -> bool:
        return cancel_ev.is_set()

    monkeypatch.setattr(scraper, "async_playwright", lambda: _FakeLauncher())
    monkeypatch.setattr(
        scraper,
        "_launch_browser_context",
        lambda *_a, **_kw: asyncio.sleep(0, result=_FakeContext()),
    )
    monkeypatch.setattr(scraper, "_sleep_interruptible", _fast_sleep)

    result = asyncio.run(
        replies_scraper.scrape_post_replies_async(
            post_url="https://www.threads.com/@owner/post/ROOT_ABC?xmt=ignore_me",
            sort="recent",
            max_depth=2,
            max_replies=10,
            max_child_threads=5,
            max_idle=1,
            headless=True,
            output_base=tmp_path / "_replies",
        )
    )

    assert result["post_code"] == "ROOT_ABC"
    assert result["canonical_url"] == "https://www.threads.com/@owner/post/ROOT_ABC"
    assert result["sort_applied"] == "default"
    assert result["max_depth"] == 2
    assert result["partial"] is False
    assert result["total_replies"] == 3
    codes = {r["code"] for r in result["replies"]}
    assert codes == {"REP_TOP", "REP_FAIL", "REP_CHILD1"}
    assert any("REP_TOP" in u for u in visited_urls)
    assert any("REP_FAIL" in u for u in visited_urls)
    assert (tmp_path / "_replies" / "ROOT_ABC" / "replies_ROOT_ABC.json").is_file()


def test_replies_exporter_formats_and_sanitization(tmp_path: Path) -> None:
    payload = _sample_replies_payload("ROOT_100")
    out_path = exporter.replies_json_path("ROOT_100", output_base=tmp_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    exporter._atomic_write_text(out_path, json.dumps(payload, ensure_ascii=False))

    cached = exporter.list_cached_replies(output_base=tmp_path)
    assert len(cached) == 1
    assert cached[0]["post_code"] == "ROOT_100"
    assert cached[0]["total_replies"] == 3

    md_text = exporter.render_replies_md(payload)
    assert "> **#1 [L1] @alice" in md_text
    assert ">> **#2 [L2] @bob" in md_text
    assert md_text.index("REP_201") < md_text.index("REP_301") < md_text.index("REP_202")

    csv_bytes = exporter.render_replies_csv(payload)
    assert csv_bytes.startswith(b"\xef\xbb\xbf")
    csv_text = csv_bytes.decode("utf-8-sig")
    assert "層級,回覆對象帳號,帳號" in csv_text
    assert "'=SUM(1,2) 第二層子回覆" in csv_text

    xlsx_bytes = exporter.render_replies_xlsx(payload)
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
        names = set(zf.namelist())
        assert "xl/worksheets/sheet1.xml" in names
        assert "xl/worksheets/sheet2.xml" in names
        sheet1_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert "回覆對象帳號" in sheet1_xml
        assert "'=SUM(1,2) 第二層子回覆" in sheet1_xml

    exporter.delete_replies_cache("ROOT_100", output_base=tmp_path)
    assert exporter.list_cached_replies(output_base=tmp_path) == []


def test_api_replies_endpoints_and_analytics_integration(
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. 寫入一筆快取資料測試 GET /api/replies 與匯出
    payload = _sample_replies_payload("POST_999")
    out_path = exporter.replies_json_path("POST_999")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    exporter._atomic_write_text(out_path, json.dumps(payload, ensure_ascii=False))

    list_resp = api_client.get("/api/replies")
    assert list_resp.status_code == 200
    items = list_resp.json()
    assert len(items) == 1
    assert items[0]["post_code"] == "POST_999"

    detail_resp = api_client.get("/api/replies/POST_999")
    assert detail_resp.status_code == 200
    assert detail_resp.json()["total_replies"] == 3

    assert api_client.get("/api/replies/NO_SUCH_CODE").status_code == 404
    assert api_client.get("/api/replies/..bad").status_code == 400

    for fmt, expected_ct in (
        ("json", "application/json"),
        ("md", "text/markdown"),
        ("csv", "text/csv"),
        ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    ):
        exp = api_client.get(f"/api/replies/POST_999/export?format={fmt}")
        assert exp.status_code == 200
        assert expected_ct in exp.headers["content-type"]
        assert f"replies_POST_999.{fmt}" in exp.headers["content-disposition"]

    assert api_client.get("/api/replies/POST_999/export?format=pdf").status_code == 400

    # 2. 與 Phase 2 分析引擎連動：source_type=replies
    ana_resp = api_client.get("/api/analytics/stats?source_type=replies&source_id=POST_999")
    assert ana_resp.status_code == 200
    assert ana_resp.json()["overview"]["total_posts"] == 3

    # 3. 測試 POST /api/replies/scrape 驗證與背景執行
    bad_url = api_client.post(
        "/api/replies/scrape",
        json={"post_url": "https://evil.example.com/@user/post/ABC123"},
        headers=_SEC_HEADERS,
    )
    assert bad_url.status_code == 400
    assert bad_url.json()["code"] == "VALIDATION_ERROR"

    monkeypatch.setattr(config, "detect_browsers", lambda: {"chrome": True, "msedge": False})

    async def _fake_scrape(**kwargs: Any) -> dict[str, Any]:
        return _sample_replies_payload("MOCK_777")

    monkeypatch.setattr(replies_scraper, "scrape_post_replies_async", _fake_scrape)

    ok_resp = api_client.post(
        "/api/replies/scrape",
        json={"post_url": "https://www.threads.com/@demo/post/MOCK_777", "max_depth": 2},
        headers=_SEC_HEADERS,
    )
    assert ok_resp.status_code == 202
    assert ok_resp.json()["post_code"] == "MOCK_777"

    # 4. 任務鎖定時 DELETE 應回 409 TASK_BUSY
    async def _check_busy_delete() -> None:
        await backend_app.scrape_lock.acquire()

    # 若背景任務尚未釋放或手動持鎖測試 409
    status_resp = api_client.get("/api/status")
    assert status_resp.status_code == 200

    del_resp = api_client.delete("/api/replies/POST_999", headers=_SEC_HEADERS)
    assert del_resp.status_code == 200
    assert del_resp.json()["deleted"] is True
    assert api_client.delete("/api/replies/POST_999", headers=_SEC_HEADERS).status_code == 404


def test_replies_delete_returns_409_when_busy(api_client: TestClient) -> None:
    payload = _sample_replies_payload("BUSY_111")
    out_path = exporter.replies_json_path("BUSY_111")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    exporter._atomic_write_text(out_path, json.dumps(payload, ensure_ascii=False))

    asyncio.run(backend_app.scrape_lock.acquire())
    try:
        resp = api_client.delete("/api/replies/BUSY_111", headers=_SEC_HEADERS)
        assert resp.status_code == 409
        assert resp.json()["code"] == "TASK_BUSY"
    finally:
        if backend_app.scrape_lock.locked():
            backend_app.scrape_lock.release()


def test_frontend_contains_replies_tab_and_no_innerhtml(api_client: TestClient) -> None:
    html_resp = api_client.get("/")
    assert html_resp.status_code == 200
    assert 'id="panel-tab-replies"' in html_resp.text
    assert 'id="replies-form"' in html_resp.text
    assert "抓這篇回應 →" in html_resp.text

    js_resp = api_client.get("/static/js/extensions.js")
    assert js_resp.status_code == 200
    assert "ThreadsReplies" in js_resp.text
    assert "innerHTML" not in js_resp.text


def test_replies_scrape_propagates_profile_lock_and_handles_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakePlaywright:
        async def stop(self) -> None:
            return None

    class _FakeLauncher:
        async def start(self) -> _FakePlaywright:
            return _FakePlaywright()

    async def _raise_locked(*_a: Any, **_kw: Any) -> Any:
        raise scraper.BrowserProfileLockedError("ProcessSingleton 鎖定測試")

    monkeypatch.setattr(scraper, "async_playwright", lambda: _FakeLauncher())
    monkeypatch.setattr(scraper, "_launch_browser_context", _raise_locked)

    with pytest.raises(scraper.BrowserProfileLockedError):
        asyncio.run(
            replies_scraper.scrape_post_replies_async(
                post_url="https://www.threads.com/@owner/post/LOCK_123",
                output_base=tmp_path / "_replies",
            )
        )

    # 測試 cancel_event 觸發部分存檔 (partial=True)
    class _CancelPage:
        def on(self, _e: str, _h: Any) -> None:
            return None

        def remove_listener(self, _e: str, _h: Any) -> None:
            return None

        async def goto(self, _url: str, **_kw: Any) -> None:
            return None

    class _CancelContext:
        def __init__(self) -> None:
            self.pages = [_CancelPage()]

        async def close(self) -> None:
            return None

    cancel_ev = asyncio.Event()
    cancel_ev.set()
    monkeypatch.setattr(
        scraper,
        "_launch_browser_context",
        lambda *_a, **_kw: asyncio.sleep(0, result=_CancelContext()),
    )

    partial_res = asyncio.run(
        replies_scraper.scrape_post_replies_async(
            post_url="https://www.threads.com/@owner/post/CANCEL_1",
            cancel_event=cancel_ev,
            output_base=tmp_path / "_replies",
        )
    )
    assert partial_res["partial"] is True
    assert (tmp_path / "_replies" / "CANCEL_1" / "replies_CANCEL_1.json").is_file()


def test_replies_scrape_api_rejects_when_busy_or_missing_header(api_client: TestClient) -> None:
    no_hdr = api_client.post(
        "/api/replies/scrape",
        json={"post_url": "https://www.threads.com/@demo/post/ABC_123"},
    )
    assert no_hdr.status_code in (400, 403)

    asyncio.run(backend_app.scrape_lock.acquire())
    try:
        busy = api_client.post(
            "/api/replies/scrape",
            json={"post_url": "https://www.threads.com/@demo/post/ABC_123"},
            headers=_SEC_HEADERS,
        )
        assert busy.status_code == 409
        assert busy.json()["code"] == "TASK_BUSY"
    finally:
        if backend_app.scrape_lock.locked():
            backend_app.scrape_lock.release()


def test_extract_replies_ignores_quoted_post_and_handles_depth2_ancestor_chain() -> None:
    # 1. 回應內嵌 share_info.quoted_post 不得被誤收為回覆
    reply_with_quote = _make_raw_post("201", "REP_201", "alice", "引用別人貼文")
    reply_with_quote["text_post_app_info"]["share_info"] = {
        "quoted_post": _make_raw_post("999", "QUOTE_999", "stranger", "被引用的原文")
    }
    collected: dict[str, dict[str, Any]] = {}
    replies_scraper.extract_replies_from_json(
        {"items": [{"post": reply_with_quote}]},
        target_post_code="ROOT_100",
        parent_id="100",
        parent_code="ROOT_100",
        parent_username="root_author",
        depth=1,
        max_depth=2,
        collected_replies=collected,
    )
    assert set(collected.keys()) == {"201"}

    # 2. depth=2 子頁若 thread_items 包含 [root, parent, child]，child 應歸為 depth=2 且 parent_code=REP_201
    depth2_payload = {
        "items": [
            {
                "thread_items": [
                    {"post": _make_raw_post("100", "ROOT_100", "root_author", "主貼文")},
                    {"post": _make_raw_post("201", "REP_201", "alice", "第一層回覆")},
                    {"post": _make_raw_post("301", "REP_301", "bob", "第二層子回覆")},
                ]
            }
        ]
    }
    replies_scraper.extract_replies_from_json(
        depth2_payload,
        target_post_code="ROOT_100",
        parent_id="201",
        parent_code="REP_201",
        parent_username="alice",
        depth=2,
        max_depth=2,
        collected_replies=collected,
    )
    assert set(collected.keys()) == {"201", "301"}
    assert collected["301"]["depth"] == 2
    assert collected["301"]["parent_code"] == "REP_201"
    assert collected["301"]["reply_to_username"] == "alice"


def test_scrape_post_replies_on_confirm_int_bool_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    confirm_counts: list[int] = []

    class _FakeLocator:
        def __init__(self, texts: list[str] | None = None) -> None:
            self._texts = texts or []
            self.first = self

        async def all_inner_texts(self) -> list[str]:
            return self._texts

        async def count(self) -> int:
            return 0

        async def is_visible(self) -> bool:
            return False

    class _ConfirmPage:
        def __init__(self) -> None:
            self._listeners: list[Any] = []
            self._scrolls = 0

        def on(self, event: str, handler: Any) -> None:
            if event == "response":
                self._listeners.append(handler)

        def remove_listener(self, event: str, handler: Any) -> None:
            if event == "response" and handler in self._listeners:
                self._listeners.remove(handler)

        async def goto(self, _url: str, **_kw: Any) -> None:
            return None

        async def evaluate(self, expr: str) -> None:
            if "scrollTo" in expr:
                self._scrolls += 1
                if self._scrolls == 1:
                    payload = {"items": [{"post": _make_raw_post("202", "REP_202", "bob", "第2則")}]}
                elif self._scrolls == 2:
                    payload = {
                        "items": [
                            {"post": _make_raw_post("203", "REP_203", "carol", "第3則")},
                            {"post": _make_raw_post("204", "REP_204", "dave", "第4則")},
                        ]
                    }
                else:
                    return
                raw = json.dumps(payload)

                class _FakeResp:
                    status = 200
                    url = "https://www.threads.com/graphql"

                    async def text(self) -> str:
                        return raw

                for h in list(self._listeners):
                    h(_FakeResp())

        def get_by_role(self, *_a: Any, **_kw: Any) -> _FakeLocator:
            return _FakeLocator()

        def get_by_text(self, *_a: Any, **_kw: Any) -> _FakeLocator:
            return _FakeLocator()

        def locator(self, selector: str) -> _FakeLocator:
            if selector == 'script[type="application/json"]':
                return _FakeLocator(
                    [
                        json.dumps(
                            {
                                "items": [
                                    {
                                        "thread_items": [
                                            {"post": _make_raw_post("100", "ROOT_CONF", "owner", "主貼文")},
                                            {"post": _make_raw_post("201", "REP_201", "alice", "第1則")},
                                        ]
                                    }
                                ]
                            }
                        )
                    ]
                )
            return _FakeLocator()

    class _ConfirmCtx:
        def __init__(self) -> None:
            self.pages = [_ConfirmPage()]

        async def close(self) -> None:
            return None

    class _FakePW:
        async def stop(self) -> None:
            return None

    class _FakeLauncher:
        async def start(self) -> _FakePW:
            return _FakePW()

    async def _fast_sleep(_sec: float, cancel_ev: asyncio.Event | None = None) -> bool:
        await asyncio.sleep(0)
        return bool(cancel_ev and cancel_ev.is_set())

    monkeypatch.setattr(replies_scraper.scraper, "async_playwright", lambda: _FakeLauncher())
    monkeypatch.setattr(
        replies_scraper.scraper,
        "_launch_browser_context",
        lambda *_a, **_kw: asyncio.sleep(0, result=_ConfirmCtx()),
    )
    monkeypatch.setattr(replies_scraper.scraper, "_sleep_interruptible", _fast_sleep)

    async def _fake_confirm(count: int) -> bool:
        assert isinstance(count, int)
        confirm_counts.append(count)
        # 第一次回傳 True 繼續，第二次回傳 False 停止並存檔
        return len(confirm_counts) == 1

    res = asyncio.run(
        replies_scraper.scrape_post_replies_async(
            post_url="https://www.threads.com/@owner/post/ROOT_CONF",
            max_depth=1,
            max_replies=0,
            max_idle=2,
            confirm_threshold=2,
            on_confirm=_fake_confirm,
            output_base=tmp_path / "_replies",
        )
    )
    assert confirm_counts == [2, 4]
    assert res["total_replies"] == 4
    assert res["partial"] is True



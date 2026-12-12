"""v3.0 Phase 1 自動化測試：擴充設定驗證、多工作表 XLSX 匯出與靜態／擴充路由掛載。

測試範圍：
1. config.validate_post_url：多網域支援、Query 與尾隨斜線剝除、正規化輸出與非法輸入攔截。
2. config.validate_post_code：合法長度與字元檢查、路徑遍歷攔截與 get_replies_dir() 隔離驗證。
3. config.validate_keyword：中英文與 #標籤支援、控制字元／路徑字元／超長攔截。
4. exporter._build_workbook_xlsx：多工作表輸出、工作表名稱過濾與 <=31 字元截斷、公式注入跳脫及 render_xlsx 回歸相容。
5. FastAPI 擴充掛載與 TaskState：/api/extensions/ping、/static/js/*.js (含 nosniff 標頭) 與 TaskState 新增欄位。
"""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend import app as backend_app
from backend.core import config, exporter

_XLSX_NS = {
    "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}


class TestValidatePostUrl:
    """測試 backend.core.config.validate_post_url 網址正規化與資安驗證。"""

    @pytest.mark.parametrize(
        ("raw_url", "expected_user", "expected_code"),
        [
            (
                "https://www.threads.com/@demo_user/post/C_POST_101",
                "demo_user",
                "C_POST_101",
            ),
            (
                "https://threads.com/@Demo.User/post/D8x-9_zQ/",
                "demo.user",
                "D8x-9_zQ",
            ),
            (
                "https://www.threads.net/@alice_tw/post/AbCd1234?xmt=AQGz12345&utm_source=ig_web",
                "alice_tw",
                "AbCd1234",
            ),
            (
                "  https://threads.net/@Bob_99/post/XYZ_9876/?xmt=test_token  ",
                "bob_99",
                "XYZ_9876",
            ),
        ],
    )
    def test_valid_post_urls_normalized(
        self,
        raw_url: str,
        expected_user: str,
        expected_code: str,
    ) -> None:
        """應支援 threads.com / threads.net（有無 www），剝除 Query 與尾隨 / 並回傳標準網址。"""
        username, post_code, canonical_url = config.validate_post_url(raw_url)
        assert username == expected_user
        assert post_code == expected_code
        assert canonical_url == f"https://www.threads.com/@{expected_user}/post/{expected_code}"

    @pytest.mark.parametrize(
        "invalid_url",
        [
            "",
            "   ",
            "not-a-url",
            "http://evil.example.com/@demo_user/post/C_POST_101",
            "https://threads.com.evil.org/@demo_user/post/C_POST_101",
            "https://instagram.com/@demo_user/post/C_POST_101",
            "ftp://www.threads.com/@demo_user/post/C_POST_101",
            "javascript:alert(1)",
            "https://www.threads.com/@demo_user/post/",
            "https://www.threads.com/@demo_user/post",
            "https://www.threads.com/@demo_user",
            "https://www.threads.com/@demo_user/post/..",
            "https://www.threads.com/@demo_user/post/abc..def",
            "https://www.threads.com/@../post/C_POST_101",
            "https://www.threads.com/@CON/post/C_POST_101",
            "https://www.threads.com/@demo_user/post/ab",
        ],
    )
    def test_invalid_post_urls_rejected(self, invalid_url: str) -> None:
        """非法網域、空貼文代碼、含路徑遍歷或非法帳號應拋出 ValueError。"""
        with pytest.raises(ValueError):
            config.validate_post_url(invalid_url)


class TestValidatePostCodeAndRepliesIsolation:
    """測試 backend.core.config.validate_post_code 與 get_replies_dir() 路徑隔離。"""

    @pytest.mark.parametrize(
        "valid_code",
        [
            "Abcd",
            "C_POST_101",
            "D8x-9_zQ",
            "A" * 32,
        ],
    )
    def test_valid_post_codes_accepted(self, valid_code: str) -> None:
        """4~32 字元英數字、底線與連字號應通過驗證。"""
        assert config.validate_post_code(valid_code) == valid_code

    @pytest.mark.parametrize(
        "invalid_code",
        [
            "",
            "   ",
            "abc",
            "A" * 33,
            "..",
            "....",
            "../etc",
            "a..b",
            "abc/def",
            "abc\\def",
            "post code",
            "代碼1234",
            "abc.def",
        ],
    )
    def test_invalid_post_codes_rejected(self, invalid_code: str) -> None:
        """含 ..、斜線、空白、非允許字元或長度越界（<4 或 >32）皆應拋出 ValueError。"""
        with pytest.raises(ValueError):
            config.validate_post_code(invalid_code)

    def test_get_replies_dir_isolated_by_monkeypatched_data_dir(
        self,
        tmp_path: Path,
    ) -> None:
        """get_replies_dir() 必須跟隨 monkeypatch 後的 DATA_DIR，絕不指向真實收藏資料目錄。"""
        replies_dir = config.get_replies_dir()
        expected_dir = tmp_path / "收藏資料" / "_replies"
        assert replies_dir == expected_dir
        assert replies_dir.resolve().is_relative_to(tmp_path.resolve())

        real_project_data = (Path(__file__).resolve().parent.parent / "收藏資料").resolve()
        assert not replies_dir.resolve().is_relative_to(real_project_data)


class TestValidateKeyword:
    """測試 backend.core.config.validate_keyword 關鍵字與標籤驗證。"""

    @pytest.mark.parametrize(
        ("raw_kw", "expected_kw"),
        [
            ("台灣AI", "台灣AI"),
            ("  #Threads趨勢  ", "#Threads趨勢"),
            ("#AI_Agent 2026", "#AI_Agent 2026"),
            ("OpenAI GPT-5", "OpenAI GPT-5"),
            ("關" * 64, "關" * 64),
        ],
    )
    def test_valid_keywords_accepted(self, raw_kw: str, expected_kw: str) -> None:
        """正常中英文、空白間隔與 #標籤應通過並去除首尾空白。"""
        assert config.validate_keyword(raw_kw) == expected_kw

    @pytest.mark.parametrize(
        "invalid_kw",
        [
            "",
            "   ",
            "\x00",
            "\x07\x1f",
            "bad\x00keyword",
            "line1\nline2",
            "tab\there",
            "path/traversal",
            "back\\slash",
            "..",
            "foo..bar",
            "長" * 65,
        ],
    )
    def test_invalid_keywords_rejected(self, invalid_kw: str) -> None:
        """空字串、控制字元、斜線、反斜線、連續句點 .. 與超過 64 字應拋出 ValueError。"""
        with pytest.raises(ValueError):
            config.validate_keyword(invalid_kw)


class TestBuildWorkbookXlsx:
    """測試 backend.core.exporter._build_workbook_xlsx 多工作表與 render_xlsx 回歸相容。"""

    def test_multi_sheet_workbook_sanitizes_names_and_escapes_formulas(self) -> None:
        """多工作表應過濾非法名稱字元、截斷 <=31 字元、跳脫公式注入並建立超連結。"""
        long_dirty_name = "統計\\報表/測試?名稱*[2026]:超長標題超過三十一個字元上限驗證ABCDE"
        sheets: list[dict[str, Any]] = [
            {
                "name": long_dirty_name,
                "headers": ("項目", "數值", "連結"),
                "col_widths": (20, 12, 36),
                "numeric_cols": {1},
                "hyperlink_cols": {2},
                "rows": [
                    ["=SUM(A1:A5)", 128, "https://www.threads.com/@demo_user/post/C_POST_101"],
                    ["+cmd|' /C calc'!A0", 0, "javascript:alert(1)"],
                ],
            },
            {
                "name": "高頻詞彙Top20",
                "headers": ("關鍵字", "出現次數"),
                "col_widths": (24, 12),
                "numeric_cols": {1},
                "hyperlink_cols": set(),
                "rows": [
                    ["@AI趨勢", 42],
                    ["正常詞彙", 15],
                ],
            },
        ]

        raw_bytes = exporter._build_workbook_xlsx(sheets)
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            names = set(zf.namelist())
            assert "xl/workbook.xml" in names
            assert "xl/worksheets/sheet1.xml" in names
            assert "xl/worksheets/sheet2.xml" in names

            wb_root = ET.fromstring(zf.read("xl/workbook.xml").decode("utf-8"))
            sheet1_root = ET.fromstring(zf.read("xl/worksheets/sheet1.xml").decode("utf-8"))
            sheet1_rels = zf.read("xl/_rels/sheet1.xml.rels").decode("utf-8")
            sheet2_root = ET.fromstring(zf.read("xl/worksheets/sheet2.xml").decode("utf-8"))

        sheet_elems = wb_root.findall(".//main:sheets/main:sheet", _XLSX_NS)
        assert len(sheet_elems) == 2

        sheet1_name = sheet_elems[0].attrib["name"]
        assert len(sheet1_name) <= 31
        for forbidden_ch in ("\\", "/", "?", "*", "[", "]", ":"):
            assert forbidden_ch not in sheet1_name
        assert sheet_elems[1].attrib["name"] == "高頻詞彙Top20"

        # 驗證工作表 1 的公式注入跳脫、數值欄位與安全超連結過濾
        s1_rows = sheet1_root.findall(".//main:sheetData/main:row", _XLSX_NS)
        assert len(s1_rows) == 3
        s1_r2 = {c.attrib["r"]: c for c in s1_rows[1].findall("main:c", _XLSX_NS)}
        s1_r3 = {c.attrib["r"]: c for c in s1_rows[2].findall("main:c", _XLSX_NS)}

        assert s1_r2["A2"].findtext("main:is/main:t", default="", namespaces=_XLSX_NS) == "'=SUM(A1:A5)"
        assert s1_r2["B2"].attrib.get("t") == "n"
        assert s1_r2["B2"].findtext("main:v", default="", namespaces=_XLSX_NS) == "128"
        assert s1_r3["A3"].findtext("main:is/main:t", default="", namespaces=_XLSX_NS).startswith("'+cmd")

        s1_hyperlinks = sheet1_root.findall(".//main:hyperlinks/main:hyperlink", _XLSX_NS)
        assert [hl.attrib["ref"] for hl in s1_hyperlinks] == ["C2"]
        assert "https://www.threads.com/@demo_user/post/C_POST_101" in sheet1_rels
        assert "javascript:alert(1)" not in sheet1_rels

        # 驗證工作表 2 的 @ 開頭公式注入跳脫
        s2_rows = sheet2_root.findall(".//main:sheetData/main:row", _XLSX_NS)
        s2_r2 = {c.attrib["r"]: c for c in s2_rows[1].findall("main:c", _XLSX_NS)}
        assert s2_r2["A2"].findtext("main:is/main:t", default="", namespaces=_XLSX_NS) == "'@AI趨勢"
        assert s2_r2["B2"].findtext("main:v", default="", namespaces=_XLSX_NS) == "42"

    def test_render_xlsx_regression_compatibility(
        self,
        sample_collected_posts: dict[str, dict[str, Any]],
    ) -> None:
        """重構後的 render_xlsx 必須與既有單工作表輸出結構 100% 相容。"""
        payload = exporter.build_result_payload("demo_user", sample_collected_posts)
        raw_bytes = exporter.render_xlsx(payload)

        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            wb_root = ET.fromstring(zf.read("xl/workbook.xml").decode("utf-8"))
            sheet_root = ET.fromstring(zf.read("xl/worksheets/sheet1.xml").decode("utf-8"))

        sheet_elems = wb_root.findall(".//main:sheets/main:sheet", _XLSX_NS)
        assert len(sheet_elems) == 1
        assert sheet_elems[0].attrib["name"] == "Threads 貼文"

        rows = sheet_root.findall(".//main:sheetData/main:row", _XLSX_NS)
        assert len(rows) == 3
        headers = [
            c.findtext("main:is/main:t", default="", namespaces=_XLSX_NS)
            for c in rows[0].findall("main:c", _XLSX_NS)
        ]
        assert len(headers) == 11
        assert headers[0] == "分類"
        assert headers[-1] == "附帶媒體連結"


class TestPhase1ApiStaticAndTaskState:
    """測試擴充路由掛載、靜態 JS 資源安全標頭與 TaskState v3.0 擴充欄位。"""

    def test_extensions_ping_returns_200(self, api_client: TestClient) -> None:
        """GET /api/extensions/ping 應回傳 200 OK 與健康狀態 JSON。"""
        resp = api_client.get("/api/extensions/ping")
        assert resp.status_code == 200
        body = resp.json()
        assert body.get("status") == "ok"
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"

    @pytest.mark.parametrize(
        "static_path",
        [
            "/static/js/charts.js",
            "/static/js/extensions.js",
        ],
    )
    def test_static_js_assets_served_with_nosniff(
        self,
        api_client: TestClient,
        static_path: str,
    ) -> None:
        """靜態圖表與分頁擴充腳本應回傳 200 且具備 X-Content-Type-Options: nosniff。"""
        resp = api_client.get(static_path)
        assert resp.status_code == 200
        assert len(resp.text.strip()) > 0
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"

    def test_index_html_mounts_four_tabs_and_extension_scripts(
        self,
        api_client: TestClient,
    ) -> None:
        """首頁應包含四分頁導覽容器與 /static/js/charts.js、/static/js/extensions.js 引用。"""
        resp = api_client.get("/")
        assert resp.status_code == 200
        html_text = resp.text
        for tab_key in ("accounts", "trends", "replies", "analytics"):
            assert f'data-main-tab="{tab_key}"' in html_text
            assert f'id="panel-tab-{tab_key}"' in html_text
        assert "/static/js/charts.js" in html_text
        assert "/static/js/extensions.js" in html_text

    @pytest.mark.parametrize(
        ("new_task_type", "new_stage", "sample_result_id"),
        [
            ("trends_fetch", "fetching_trends", "latest"),
            ("trend_posts", "scraping_keyword_posts", "#台灣AI"),
            ("replies_scrape", "scraping_replies", "C_POST_101"),
            ("replies_scrape", "expanding_reply_depth", "C_POST_102"),
        ],
    )
    def test_task_state_supports_v3_types_stages_and_result_id(
        self,
        api_client: TestClient,
        new_task_type: str,
        new_stage: str,
        sample_result_id: str,
    ) -> None:
        """TaskState 應支援 v3.0 新增之 task_type、stage 與 result_id 並透過 /api/status 序列化。"""
        default_state = backend_app.TaskState()
        assert default_state.result_id is None
        assert "result_id" in default_state.to_dict()

        state = backend_app.TaskState(
            task_id="v3-test-id",
            task_type=new_task_type,  # type: ignore[arg-type]
            status="running",
            stage=new_stage,  # type: ignore[arg-type]
            progress_pct=45,
            result_id=sample_result_id,
        )
        serialized = state.to_dict(is_busy=True)
        assert serialized["task_type"] == new_task_type
        assert serialized["stage"] == new_stage
        assert serialized["result_id"] == sample_result_id
        assert serialized["is_busy"] is True

        backend_app._task_state = state
        resp = api_client.get("/api/status")
        assert resp.status_code == 200
        status_json = resp.json()
        assert status_json["task_type"] == new_task_type
        assert status_json["stage"] == new_stage
        assert status_json["result_id"] == sample_result_id

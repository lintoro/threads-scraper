"""驗證帳號安全檢查、CSV 匯出防護與快取 CRUD 功能。"""

from __future__ import annotations

import csv
import io
import json
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

import pytest

from backend.core import config, exporter


class TestValidateUsername:
    """測試 backend.core.config.validate_username 各種合法與非法輸入。"""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("alice", "alice"),
            ("@Alice_123.dev", "alice_123.dev"),
            ("  @Bob.Taiwan  ", "bob.taiwan"),
            ("a" * 30, "a" * 30),
            ("0_1.2", "0_1.2"),
        ],
    )
    def test_valid_usernames_normalized(self, raw: str, expected: str) -> None:
        """合法帳號應去除 @ 與空白並統一轉為小寫。"""
        assert config.validate_username(raw) == expected

    @pytest.mark.parametrize(
        "invalid_raw",
        [
            "",
            "   ",
            "@",
            "a" * 31,
            "user-name",
            "user name",
            "user/name",
            "user\\name",
            "中文帳號",
            ".",
            "..",
            "../foo",
            "..\\bar",
            "user..name",
            "user.",
            "a.b.",
            "CON",
            "con",
            "PRN",
            "AUX",
            "NUL",
            "nul",
            "COM1",
            "com9",
            "LPT1",
            "LPT9",
            "con.txt",
            "nul.json",
        ],
    )
    def test_invalid_usernames_rejected(self, invalid_raw: str) -> None:
        """非法字元、路徑遍歷、尾隨句點與 Windows 保留字應拋出 ValueError。"""
        with pytest.raises(ValueError):
            config.validate_username(invalid_raw)

    def test_non_string_username_rejected(self) -> None:
        """非字串型別應拋出 ValueError。"""
        with pytest.raises(ValueError):
            config.validate_username(12345)  # type: ignore[arg-type]


class TestRenderCsv:
    """測試 backend.core.exporter.render_csv 的編碼、欄位順序與公式注入跳脫。"""

    def test_utf8_bom_headers_and_media_join(
        self, sample_collected_posts: dict[str, dict[str, Any]]
    ) -> None:
        """CSV 應包含 UTF-8 BOM、正確欄位順序，並以換行連接 media_urls。"""
        payload = exporter.build_result_payload("demo_user", sample_collected_posts)
        raw_bytes = exporter.render_csv(payload)

        assert raw_bytes.startswith(b"\xef\xbb\xbf")

        decoded = raw_bytes.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(decoded)))
        expected_headers = [
            "category_label",
            "username",
            "published_at",
            "text",
            "like_count",
            "reply_count",
            "repost_count",
            "url",
            "reply_to_url",
            "quoted_post_url",
            "media_urls",
        ]
        assert rows[0] == expected_headers
        assert len(rows) == 3

        # 依 timestamp 降序，第一筆為 101，第二筆為 102
        first_row = rows[1]
        assert first_row[0] == "串文"
        assert first_row[1] == "demo_user"
        assert first_row[3] == "第一篇正常串文內容"
        assert first_row[4] == "42"
        assert first_row[9] == "https://www.threads.com/@other_user/post/Q_999"
        assert first_row[10] == "https://cdn.example.com/a.jpg\nhttps://cdn.example.com/b.mp4"

    @pytest.mark.parametrize(
        "dangerous_text",
        [
            "=SUM(A1:A10)",
            "+cmd|' /C calc'!A0",
            "-2+3",
            "@SUM(1+1)",
            "\tcmd",
            "\rcmd",
        ],
    )
    def test_formula_injection_escaped(self, dangerous_text: str) -> None:
        """凡以 =, +, -, @, \\t, \\r 開頭的欄位皆須在前方補單引號跳脫。"""
        payload = {
            "username": "demo_user",
            "posts": [
                {
                    "category": "threads",
                    "category_label": "串文",
                    "username": "demo_user",
                    "published_at": "2026-03-10T12:00:00+08:00",
                    "text": dangerous_text,
                    "like_count": 0,
                    "reply_count": 0,
                    "repost_count": 0,
                    "url": "https://www.threads.com/@demo_user/post/1",
                    "reply_to_url": "",
                    "quoted_post_url": "",
                    "media_urls": [],
                }
            ],
        }
        raw_bytes = exporter.render_csv(payload)
        rows = list(csv.reader(io.StringIO(raw_bytes.decode("utf-8-sig"))))
        assert rows[1][3] == f"'{dangerous_text}"


class TestCacheStorageAndCrud:
    """測試原子寫檔、快取列表、讀取與刪除 CRUD 操作。"""

    def test_save_all_formats_and_crud_lifecycle(
        self, sample_collected_posts: dict[str, dict[str, Any]]
    ) -> None:
        """應原子寫入 json/md/html 且無殘留暫存檔，並支援清單、載入與刪除。"""
        user_dir = config.DATA_DIR / "demo_user"
        paths = exporter.save_all_formats(
            user_dir / "threads_demo_user",
            "demo_user",
            sample_collected_posts,
        )

        assert set(paths.keys()) == {"json", "md", "html"}
        for p in paths.values():
            assert p.is_file()

        leftover_tmp = [f for f in user_dir.iterdir() if f.name.endswith(".tmp")]
        assert leftover_tmp == []

        # 驗證 JSON 內容依時間降序
        loaded_json = json.loads(paths["json"].read_text(encoding="utf-8"))
        assert loaded_json["total_posts"] == 2
        assert loaded_json["posts"][0]["id"] == "101"
        assert loaded_json["posts"][1]["id"] == "102"

        # 驗證 Markdown 與 HTML 內容
        md_content = paths["md"].read_text(encoding="utf-8")
        assert "# Threads 貼文彙整：@demo_user" in md_content
        assert "https://www.threads.com/@parent_user/post/P_001" in md_content

        html_content = paths["html"].read_text(encoding="utf-8")
        assert "<!DOCTYPE html>" in html_content
        assert "demo_user" in html_content

        # 再建立較新的第二個帳號，驗證 list_cached_accounts 依 scraped_at 降序
        other_dir = config.DATA_DIR / "newer_user"
        exporter.save_all_formats(
            other_dir / "threads_newer_user",
            "newer_user",
            {
                "threads:201": {
                    **sample_collected_posts["threads:101"],
                    "id": "201",
                    "username": "newer_user",
                }
            },
        )
        # 手動拉開 scraped_at 差距確保排序穩定
        newer_json_path = exporter.account_json_path("newer_user")
        newer_payload = json.loads(newer_json_path.read_text(encoding="utf-8"))
        newer_payload["scraped_at"] = "2099-01-01T00:00:00+08:00"
        newer_json_path.write_text(json.dumps(newer_payload), encoding="utf-8")

        accounts = exporter.list_cached_accounts()
        assert [a["username"] for a in accounts] == ["newer_user", "demo_user"]
        assert accounts[1]["total_posts"] == 2
        assert accounts[1]["category_counts"] == {"threads": 1, "replies": 1}

        # load_account_payload 應支援 @ 與大小寫正規化
        loaded = exporter.load_account_payload("@Demo_User")
        assert loaded["username"] == "demo_user"
        assert loaded["total_posts"] == 2

        # delete_account_cache 刪除後再讀取應拋出 FileNotFoundError
        exporter.delete_account_cache("demo_user")
        assert not user_dir.exists()
        with pytest.raises(FileNotFoundError):
            exporter.load_account_payload("demo_user")
        with pytest.raises(FileNotFoundError):
            exporter.delete_account_cache("demo_user")


class TestConfigHelpers:
    """測試登入態檢查等設定輔助函式。"""

    def test_has_login_profile_checks_non_empty_cookies(self) -> None:
        """只有存在且大小大於 0 的 Cookies 檔案才視為已有登入態。"""
        assert config.has_login_profile() is False

        cookies_path = config.BROWSER_PROFILE_DIR / "Default" / "Network" / "Cookies"
        cookies_path.parent.mkdir(parents=True, exist_ok=True)
        cookies_path.write_bytes(b"")
        assert config.has_login_profile() is False

        cookies_path.write_bytes(b"SQLite format 3\x00")
        assert config.has_login_profile() is True


class TestRenderXlsx:
    """測試 backend.core.exporter.render_xlsx 的 ZIP 結構、XML 屬性、防注入與超連結。"""

    def test_render_xlsx_structure_headers_frozen_pane_and_hyperlinks(
        self, sample_collected_posts: dict[str, dict[str, Any]]
    ) -> None:
        """render_xlsx 應輸出合法 .xlsx ZIP，含 11 欄標題、首列凍結、公式跳脫與超連結。"""
        payload = exporter.build_result_payload("demo_user", sample_collected_posts)
        raw_bytes = exporter.render_xlsx(payload)

        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            names = set(zf.namelist())
            assert {
                "[Content_Types].xml",
                "xl/workbook.xml",
                "xl/worksheets/sheet1.xml",
                "xl/styles.xml",
                "xl/_rels/sheet1.xml.rels",
            }.issubset(names)

            sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
            rels_xml = zf.read("xl/_rels/sheet1.xml.rels").decode("utf-8")

        ns = {
            "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
            "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
        }
        root = ET.fromstring(sheet_xml)

        # 驗證首列凍結屬性
        pane = root.find(".//main:sheetViews/main:sheetView/main:pane", ns)
        assert pane is not None
        assert pane.attrib.get("ySplit") == "1"
        assert pane.attrib.get("state") == "frozen"

        rows = root.findall(".//main:sheetData/main:row", ns)
        assert len(rows) == 3

        # 驗證標題列共 11 欄
        header_cells = rows[0].findall("main:c", ns)
        assert len(header_cells) == 11
        header_titles = [
            cell.findtext("main:is/main:t", default="", namespaces=ns)
            for cell in header_cells
        ]
        assert header_titles == [
            "分類",
            "作者",
            "發佈時間",
            "貼文內容",
            "愛心數",
            "留言數",
            "轉發數",
            "貼文連結",
            "回覆對象連結",
            "引用貼文連結",
            "附帶媒體連結",
        ]

        # 第一筆資料列（101）：inlineStr 內容、數值欄 t="n"
        first_cells = {
            c.attrib["r"]: c for c in rows[1].findall("main:c", ns)
        }
        assert first_cells["A2"].attrib.get("t") == "inlineStr"
        assert first_cells["A2"].findtext("main:is/main:t", default="", namespaces=ns) == "串文"
        assert first_cells["D2"].findtext("main:is/main:t", default="", namespaces=ns) == "第一篇正常串文內容"
        assert first_cells["E2"].attrib.get("t") == "n"
        assert first_cells["E2"].findtext("main:v", default="", namespaces=ns) == "42"

        # 第二筆資料列（102）：=HYPERLINK 公式注入已加上前綴單引號跳脫
        second_cells = {
            c.attrib["r"]: c for c in rows[2].findall("main:c", ns)
        }
        assert second_cells["D3"].findtext("main:is/main:t", default="", namespaces=ns).startswith("'=")

        # 驗證有效 http/https 連結有建立 <hyperlinks> 與對應關聯檔
        hyperlinks = root.findall(".//main:hyperlinks/main:hyperlink", ns)
        assert len(hyperlinks) == 4  # H2, J2, H3, I3
        hl_refs = {hl.attrib["ref"] for hl in hyperlinks}
        assert hl_refs == {"H2", "J2", "H3", "I3"}
        assert "https://www.threads.com/@demo_user/post/C_POST_101" in rels_xml
        assert "https://www.threads.com/@parent_user/post/P_001" in rels_xml

    @pytest.mark.parametrize(
        "dangerous_text",
        [
            "=SUM(A1:A10)",
            "+cmd|' /C calc'!A0",
            "-2+3",
            "@SUM(1+1)",
            "\tcmd",
            "\rcmd",
        ],
    )
    def test_render_xlsx_escapes_formula_and_filters_control_chars(
        self, dangerous_text: str
    ) -> None:
        """公式注入前綴應跳脫、非法 XML 控制字元應過濾且不報錯、非 http 連結不建超連結。"""
        payload = {
            "username": "demo_user",
            "posts": [
                {
                    "category": "threads",
                    "category_label": "串文",
                    "username": "demo_user",
                    "published_at": "2026-03-10T12:00:00+08:00",
                    "text": f"{dangerous_text}\x00\x07\x0b\x0c\x1f",
                    "like_count": 1,
                    "reply_count": 0,
                    "repost_count": 0,
                    "url": "javascript:alert(1)",
                    "reply_to_url": "",
                    "quoted_post_url": "",
                    "media_urls": [],
                }
            ],
        }
        raw_bytes = exporter.render_xlsx(payload)
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")

        ns = {"main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        root = ET.fromstring(sheet_xml)
        rows = root.findall(".//main:sheetData/main:row", ns)
        d2 = next(c for c in rows[1].findall("main:c", ns) if c.attrib["r"] == "D2")
        text_val = d2.findtext("main:is/main:t", default="", namespaces=ns)
        # XML 1.0 解析器會依規範將 \r 正規化為 \n
        expected = f"'{dangerous_text}".replace("\r", "\n")
        assert text_val == expected
        assert root.findall(".//main:hyperlinks/main:hyperlink", ns) == []


class TestDottedUsernameSaveAndLoad:
    """測試含句點帳號（如 rise.nishino）之存檔路徑、讀取與舊檔名相容性。"""

    def test_save_all_formats_preserves_dotted_username_and_loads(
        self, sample_collected_posts: dict[str, dict[str, Any]]
    ) -> None:
        """save_all_formats 不得因帳號含句點而截斷檔名。"""
        username = "rise.nishino"
        output_base = exporter.account_json_path(username)
        paths = exporter.save_all_formats(output_base, username, sample_collected_posts)

        assert paths["json"].name == "threads_rise.nishino.json"
        assert paths["md"].name == "threads_rise.nishino.md"
        assert paths["html"].name == "threads_rise.nishino.html"
        assert paths["json"].is_file()

        loaded = exporter.load_account_payload(username)
        assert loaded["username"] == username
        assert loaded["total_posts"] == 2

    def test_load_account_payload_fallbacks_to_legacy_truncated_json(
        self, sample_collected_posts: dict[str, dict[str, Any]]
    ) -> None:
        """若舊版已產生截斷檔名（如 threads_rise.json），仍可正常載入。"""
        legacy_dir = config.DATA_DIR / "rise.nishino"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        payload = exporter.build_result_payload("rise.nishino", sample_collected_posts)
        (legacy_dir / "threads_rise.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )

        loaded = exporter.load_account_payload("rise.nishino")
        assert loaded["username"] == "rise.nishino"
        assert loaded["total_posts"] == 2


class TestAtomicWriteText:
    """測試 _atomic_write_text 在 Windows 檔案鎖定時的重試與降級寫入。"""

    def test_retries_transient_permission_error_and_succeeds(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """os.replace 前幾次發生 PermissionError 時應重試並成功寫入。"""
        target = tmp_path / "out.html"
        real_replace = exporter.os.replace
        attempts = {"count": 0}

        def flaky_replace(src: Any, dst: Any) -> None:
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise PermissionError(5, "存取被拒。")
            real_replace(src, dst)

        monkeypatch.setattr(exporter.os, "replace", flaky_replace)
        monkeypatch.setattr(exporter.time, "sleep", lambda _sec: None)

        exporter._atomic_write_text(target, "<html>ok</html>")

        assert attempts["count"] == 3
        assert target.read_text(encoding="utf-8") == "<html>ok</html>"
        assert list(tmp_path.glob("*.tmp")) == []

    def test_fallbacks_to_direct_write_when_os_replace_keeps_failing(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """若 os.replace 連續失敗，應降級直接寫入目標檔並清除 .tmp 暫存檔。"""
        target = tmp_path / "out.html"
        target.write_text("old", encoding="utf-8")

        def always_locked(_src: Any, _dst: Any) -> None:
            raise PermissionError(5, "存取被拒。")

        monkeypatch.setattr(exporter.os, "replace", always_locked)
        monkeypatch.setattr(exporter.time, "sleep", lambda _sec: None)

        exporter._atomic_write_text(target, "<html>new</html>")

        assert target.read_text(encoding="utf-8") == "<html>new</html>"
        assert list(tmp_path.glob("*.tmp")) == []


"""v3.0 Phase 2 自動化測試：本地統計引擎口徑、多工作表分析報表、離線 HTML 跳脫與統計/匯出 API。

測試範圍：
1. analytics.compute_analytics_stats：
   - SDD §12.1 Schema 完整性、互動分數口徑 (likes + replies*3 + reposts*2)、中位數與平均數。
   - 字數去 URL 與前後空白分桶 (<50 / 50~200 / >200)、純文 vs 圖影、單篇 vs 串文特徵對比。
   - 台灣時區 (UTC+8) 7×24 熱力矩陣 (0=週一~6=週日)、每日時間序列、散點圖 <=300 採樣上限與高頻詞 Top 20。
   - 三種來源支援 (account / trend 去重合併 / replies 排除主貼文) 與 ValueError / FileNotFoundError 防護。
2. exporter 分析報表渲染：
   - render_analytics_xlsx：4 工作表與附帶 AI 報告時 5 工作表結構、公式注入跳脫。
   - render_analytics_html：單檔離線、</script> 跳脫 (<\\/)、XSS 惡意字串隔離、零外部 CDN 與零 innerHTML。
   - render_analytics_md：統計摘要與 AI 報告段落整合。
3. FastAPI /api/analytics/stats 與 /api/analytics/export：
   - GET stats 200 / 400 VALIDATION_ERROR / 404 NOT_FOUND。
   - POST export 四格式 (xlsx / html / md / json) 檔案下載、Content-Disposition、CSRF 防護與 25000 字上限驗證。
"""

from __future__ import annotations

import io
import json
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.core import analytics, config, exporter

_XHR_HEADERS = {"X-Requested-With": "XMLHttpRequest"}
_XLSX_NS = {
    "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}


def _seed_sample_account(username: str = "stat_user") -> dict[str, PathLikeOrAny]:
    """於隔離的 DATA_DIR 建立涵蓋純文/圖影、單篇/串文、不同字數桶與跨時段的測試帳號快取。"""
    # 2026-03-09 為週一 (weekday=0)，10:00+08:00 -> hour=10
    ts_mon_10 = int(datetime(2026, 3, 9, 10, 0, 0, tzinfo=config.TAIPEI_TZ).timestamp())
    # 2026-03-15 為週日 (weekday=6)，23:30+08:00 -> hour=23
    ts_sun_23 = int(datetime(2026, 3, 15, 23, 30, 0, tzinfo=config.TAIPEI_TZ).timestamp())
    # 2026-03-11 為週三 (weekday=2)，14:15+08:00 -> hour=14
    ts_wed_14 = int(datetime(2026, 3, 11, 14, 15, 0, tzinfo=config.TAIPEI_TZ).timestamp())

    medium_text = "台灣人工智慧開發實戰分享 " * 6  # 約 78 字 (50~200 中篇桶)
    long_text = "深度解析大型語言模型與檢索增強生成架構設計實務經驗總結 " * 10  # >200 長文桶

    collected: dict[str, dict[str, Any]] = {
        "threads:p1": {
            "id": "p1",
            "code": "CODE_P1",
            "category": "threads",
            "category_label": "串文",
            "url": f"https://www.threads.com/@{username}/post/CODE_P1",
            "username": username,
            "published_at": "2026-03-09T10:00:00+08:00",
            "timestamp": ts_mon_10,
            # URL 應在字數統計時被剔除，剩餘 "短篇測試 #台灣AI" (<50 短文桶)
            "text": "  短篇測試 #台灣AI https://example.com/very/long/path/that/should/not/count/1234567890  ",
            "like_count": 10,
            "reply_count": 2,
            "repost_count": 1,
            # engagement = 10 + 2*3 + 1*2 = 18
            "media_urls": [],
            "thread_parts_count": 1,
        },
        "media:p2": {
            "id": "p2",
            "code": "CODE_P2",
            "category": "media",
            "category_label": "影音內容",
            "url": f"https://www.threads.com/@{username}/post/CODE_P2",
            "username": username,
            "published_at": "2026-03-11T14:15:00+08:00",
            "timestamp": ts_wed_14,
            "text": medium_text,
            "like_count": 50,
            "reply_count": 10,
            "repost_count": 5,
            # engagement = 50 + 10*3 + 5*2 = 90
            "media_urls": ["https://cdn.example.com/img1.jpg"],
            "thread_parts_count": 1,
        },
        "threads:p3": {
            "id": "p3",
            "code": "CODE_P3",
            "category": "threads",
            "category_label": "串文",
            "url": f"https://www.threads.com/@{username}/post/CODE_P3",
            "username": username,
            "published_at": "2026-03-15T23:30:00+08:00",
            "timestamp": ts_sun_23,
            "text": f"{long_text} </script><script>alert('xss')</script>",
            "like_count": 100,
            "reply_count": 20,
            "repost_count": 10,
            # engagement = 100 + 20*3 + 10*2 = 180
            "media_urls": [],
            "thread_parts_count": 3,
        },
    }
    user_dir = config.DATA_DIR / username
    exporter.save_all_formats(user_dir / f"threads_{username}", username, collected)
    return collected


PathLikeOrAny = Any


class TestAnalyticsEngine:
    """驗證 backend.core.analytics.compute_analytics_stats 統計口徑與多來源讀取。"""

    def test_account_stats_schema_and_exact_formulas(self) -> None:
        """應精確計算互動分數、中位數、去 URL 字數分桶、特徵對比與台北時區 7x24 熱力矩陣。"""
        _seed_sample_account("stat_user")
        stats = analytics.compute_analytics_stats("account", "@Stat_User")

        required_keys = {
            "source_type",
            "source_id",
            "overview",
            "top_posts",
            "content_comparison",
            "word_length_buckets",
            "category_breakdown",
            "timeline",
            "heatmap_7x24",
            "heatmap_avg_7x24",
            "scatter_points",
            "top_keywords",
        }
        assert required_keys.issubset(stats.keys())
        assert stats["source_type"] == "account"
        assert stats["source_id"] == "stat_user"

        # 互動分數分別為 18, 90, 180 -> 總讚 160、總留言 32、總轉發 16、平均 96.0、中位數 90.0
        ov = stats["overview"]
        assert ov["total_posts"] == 3
        assert ov["total_likes"] == 160
        assert ov["total_replies"] == 32
        assert ov["total_reposts"] == 16
        assert ov["avg_engagement"] == pytest.approx(96.0)
        assert ov["median_engagement"] == pytest.approx(90.0)

        # Top posts 依 engagement_score 降序：p3 (180) -> p2 (90) -> p1 (18)
        top_posts = stats["top_posts"]
        assert [p["id"] for p in top_posts] == ["p3", "p2", "p1"]
        assert [p["engagement_score"] for p in top_posts] == [180, 90, 18]

        # 內容特徵對比：text_only 2 篇 (18, 180 -> avg 99.0)，with_media 1 篇 (90.0)
        # single_post 2 篇 (18, 90 -> avg 54.0)，thread_chain 1 篇 (180.0)
        comp = stats["content_comparison"]
        assert comp["text_only"]["count"] == 2
        assert comp["text_only"]["avg_engagement"] == pytest.approx(99.0)
        assert comp["with_media"]["count"] == 1
        assert comp["with_media"]["avg_engagement"] == pytest.approx(90.0)
        assert comp["single_post"]["count"] == 2
        assert comp["single_post"]["avg_engagement"] == pytest.approx(54.0)
        assert comp["thread_chain"]["count"] == 1
        assert comp["thread_chain"]["avg_engagement"] == pytest.approx(180.0)

        # 字數分桶：p1 去除長 URL 後應落入第一桶 (<50)，p2 落入中篇 (50~200)，p3 落入長文 (>200)
        buckets = stats["word_length_buckets"]
        assert len(buckets) == 3
        assert [b["count"] for b in buckets] == [1, 1, 1]
        assert [b["avg_engagement"] for b in buckets] == [
            pytest.approx(18.0),
            pytest.approx(90.0),
            pytest.approx(180.0),
        ]

        # 台北時區 7x24 熱力矩陣：週一 10 時 = 1 (avg 18)、週三 14 時 = 1 (avg 90)、週日 23 時 = 1 (avg 180)
        hm = stats["heatmap_7x24"]
        hm_avg = stats["heatmap_avg_7x24"]
        assert len(hm) == 7 and all(len(row) == 24 for row in hm)
        assert len(hm_avg) == 7 and all(len(row) == 24 for row in hm_avg)
        assert hm[0][10] == 1 and hm_avg[0][10] == pytest.approx(18.0)
        assert hm[2][14] == 1 and hm_avg[2][14] == pytest.approx(90.0)
        assert hm[6][23] == 1 and hm_avg[6][23] == pytest.approx(180.0)
        assert sum(sum(r) for r in hm) == 3

        # 時間序列依日期升序排列
        timeline = stats["timeline"]
        assert [t["date"] for t in timeline] == ["2026-03-09", "2026-03-11", "2026-03-15"]

    def test_scatter_points_capped_at_300(self) -> None:
        """當貼文數超過 300 篇時，scatter_points 最多採樣 300 點以確保前端繪圖流暢。"""
        base_ts = int(datetime(2026, 3, 1, 12, 0, 0, tzinfo=config.TAIPEI_TZ).timestamp())
        collected = {
            f"threads:{i}": {
                "id": str(i),
                "code": f"C_{i:04d}",
                "category": "threads",
                "category_label": "串文",
                "url": f"https://www.threads.com/@bulk_user/post/C_{i:04d}",
                "username": "bulk_user",
                "published_at": "2026-03-01T12:00:00+08:00",
                "timestamp": base_ts + i,
                "text": f"批次貼文測試內容 {i} #熱門關鍵字",
                "like_count": i,
                "reply_count": 0,
                "repost_count": 0,
                "media_urls": [],
            }
            for i in range(360)
        }
        user_dir = config.DATA_DIR / "bulk_user"
        exporter.save_all_formats(user_dir / "threads_bulk_user", "bulk_user", collected)

        stats = analytics.compute_analytics_stats("account", "bulk_user")
        assert stats["overview"]["total_posts"] == 360
        assert len(stats["scatter_points"]) == 300
        assert len(stats["top_posts"]) == 10
        assert len(stats["top_keywords"]) <= 20

    def test_trend_and_replies_sources_and_deduplication(self) -> None:
        """trend 應合併 posts_top 與 posts_recent 並依 id 去重；replies 僅統計 replies 不含 root_post。"""
        trends_dir = config.get_trends_dir()
        trends_dir.mkdir(parents=True, exist_ok=True)
        trends_payload = {
            "fetched_at": "2026-03-15T12:00:00+08:00",
            "official_available": True,
            "keywords": [
                {
                    "rank": 1,
                    "keyword": "#台灣AI",
                    "source": "official",
                    "description": "AI 討論",
                    "posts_top": [
                        {
                            "id": "dup_1",
                            "username": "u1",
                            "text": "熱門與最新重疊貼文",
                            "like_count": 20,
                            "reply_count": 1,
                            "repost_count": 0,
                            "timestamp": 1773115200,
                            "url": "https://www.threads.com/@u1/post/T1",
                        }
                    ],
                    "posts_recent": [
                        {
                            "id": "dup_1",
                            "username": "u1",
                            "text": "熱門與最新重疊貼文",
                            "like_count": 20,
                            "reply_count": 1,
                            "repost_count": 0,
                            "timestamp": 1773115200,
                            "url": "https://www.threads.com/@u1/post/T1",
                        },
                        {
                            "id": "only_recent_2",
                            "username": "u2",
                            "text": "僅在最新出現的貼文",
                            "like_count": 5,
                            "reply_count": 0,
                            "repost_count": 0,
                            "timestamp": 1773118800,
                            "url": "https://www.threads.com/@u2/post/T2",
                        },
                    ],
                }
            ],
        }
        (trends_dir / "latest_trends.json").write_text(
            json.dumps(trends_payload, ensure_ascii=False), encoding="utf-8"
        )

        trend_stats = analytics.compute_analytics_stats("trend", "#台灣AI")
        assert trend_stats["source_type"] == "trend"
        assert trend_stats["overview"]["total_posts"] == 2
        assert trend_stats["overview"]["total_likes"] == 25

        # 建立單篇回應快取：root_post 有 9999 讚，但統計時必須排除 root_post 只算 replies 陣列
        post_code = "C_ROOT_01"
        reply_dir = config.get_replies_dir() / post_code
        reply_dir.mkdir(parents=True, exist_ok=True)
        replies_payload = {
            "post_code": post_code,
            "canonical_url": f"https://www.threads.com/@host/post/{post_code}",
            "root_post": {
                "id": "root_999",
                "username": "host",
                "text": "主貼文不應計入回應統計",
                "like_count": 9999,
                "reply_count": 500,
                "repost_count": 100,
                "timestamp": 1773115200,
            },
            "total_replies": 2,
            "replies": [
                {
                    "id": "r1",
                    "username": "replier_a",
                    "text": "第一則留言贊同",
                    "like_count": 12,
                    "reply_count": 1,
                    "repost_count": 0,
                    "timestamp": 1773115500,
                    "url": "https://www.threads.com/@replier_a/post/R1",
                },
                {
                    "id": "r2",
                    "username": "replier_b",
                    "text": "第二則留言補充觀點",
                    "like_count": 8,
                    "reply_count": 0,
                    "repost_count": 0,
                    "timestamp": 1773115800,
                    "url": "https://www.threads.com/@replier_b/post/R2",
                },
            ],
        }
        (reply_dir / f"replies_{post_code}.json").write_text(
            json.dumps(replies_payload, ensure_ascii=False), encoding="utf-8"
        )

        reply_stats = analytics.compute_analytics_stats("replies", post_code)
        assert reply_stats["source_type"] == "replies"
        assert reply_stats["overview"]["total_posts"] == 2
        assert reply_stats["overview"]["total_likes"] == 20

    @pytest.mark.parametrize(
        ("bad_type", "bad_id", "expected_exc"),
        [
            ("unknown_type", "demo_user", ValueError),
            ("account", "../evil", ValueError),
            ("trend", "bad/keyword", ValueError),
            ("replies", "../etc", ValueError),
            ("account", "missing_user", FileNotFoundError),
            ("trend", "#不存在的關鍵字", FileNotFoundError),
            ("replies", "MISSING_01", FileNotFoundError),
        ],
    )
    def test_invalid_inputs_and_missing_cache_errors(
        self,
        bad_type: str,
        bad_id: str,
        expected_exc: type[Exception],
    ) -> None:
        """非法來源或路徑遍歷應拋 ValueError；無快取應拋 FileNotFoundError。"""
        with pytest.raises(expected_exc):
            analytics.compute_analytics_stats(bad_type, bad_id)


class TestAnalyticsReportExporters:
    """驗證 render_analytics_xlsx、render_analytics_html 與 render_analytics_md 報表匯出與安全跳脫。"""

    def test_render_analytics_xlsx_four_and_five_sheets_with_formula_escape(self) -> None:
        """未附 AI 報告應產出 4 張工作表，附 AI 報告應產出 5 張工作表，且公式字元須跳脫。"""
        _seed_sample_account("xlsx_user")
        stats = analytics.compute_analytics_stats("account", "xlsx_user")
        # 注入以 = 與 @ 開頭的高頻詞／預覽，確認試算表公式注入防護生效
        stats["top_keywords"] = [{"word": "=CMD|' /C calc'!A0", "count": 5, "avg_engagement": 20.0}]

        xlsx_4 = exporter.render_analytics_xlsx(stats)
        with zipfile.ZipFile(io.BytesIO(xlsx_4), "r") as zf:
            wb_root = ET.fromstring(zf.read("xl/workbook.xml").decode("utf-8"))
            sheet_names = [
                el.attrib["name"]
                for el in wb_root.findall(".//main:sheets/main:sheet", _XLSX_NS)
            ]
            assert sheet_names == [
                "統計總覽與特徵對比",
                "爆文排行榜Top10",
                "時段分布(7x24)",
                "高頻詞彙Top20",
            ]
            sheet4_xml = zf.read("xl/worksheets/sheet4.xml").decode("utf-8")
            assert "'=CMD" in sheet4_xml

        xlsx_5 = exporter.render_analytics_xlsx(
            stats,
            llm_report_markdown="# AI 爆文洞察\n\n=HYPERLINK(\"http://evil\",\"click\")",
        )
        with zipfile.ZipFile(io.BytesIO(xlsx_5), "r") as zf:
            wb_root5 = ET.fromstring(zf.read("xl/workbook.xml").decode("utf-8"))
            sheet_names5 = [
                el.attrib["name"]
                for el in wb_root5.findall(".//main:sheets/main:sheet", _XLSX_NS)
            ]
            assert sheet_names5 == [
                "統計總覽與特徵對比",
                "爆文排行榜Top10",
                "時段分布(7x24)",
                "高頻詞彙Top20",
                "AI洞察報告",
            ]
            sheet5_xml = zf.read("xl/worksheets/sheet5.xml").decode("utf-8")
            assert "'=HYPERLINK" in sheet5_xml

    def test_render_analytics_html_escapes_script_breakout_and_has_no_innerhtml(self) -> None:
        """離線 HTML 必須將 </ 跳脫為 <\\/，嚴禁外部 CDN 與 innerHTML，並安全隔離惡意 LLM 內容。"""
        _seed_sample_account("html_user")
        stats = analytics.compute_analytics_stats("account", "html_user")
        malicious_md = (
            "## 洞察結論\n"
            "</script><script>alert('pwned')</script>\n"
            "<img src=x onerror=alert(1)>\n"
            "[合法連結](https://www.threads.com/@html_user)\n"
            "[危險連結](javascript:alert(1))"
        )
        html_doc = exporter.render_analytics_html(stats, llm_report_markdown=malicious_md)

        assert "<!DOCTYPE html>" in html_doc
        # 整個 HTML 文件只能有結尾合法的 </script>，不得出現惡意提前閉合後的 <script>alert
        assert "</script><script>" not in html_doc
        assert "<img src=x" not in html_doc
        assert "innerHTML" not in html_doc
        assert "cdn." not in html_doc.lower()

    def test_render_analytics_md_contains_overview_and_optional_llm_report(self) -> None:
        """Markdown 報表應包含統計數據與選填的 AI 洞察報告。"""
        _seed_sample_account("md_user")
        stats = analytics.compute_analytics_stats("account", "md_user")
        md_text = exporter.render_analytics_md(stats, llm_report_markdown="### 核心爆文密碼\n- 議題明確")
        assert "md_user" in md_text
        assert "160" in md_text
        assert "核心爆文密碼" in md_text


class TestAnalyticsApiEndpoints:
    """透過 TestClient 驗證 GET /api/analytics/stats 與 POST /api/analytics/export。"""

    def test_get_stats_success_and_error_codes(self, api_client: TestClient) -> None:
        """GET /api/analytics/stats 正常回 200；非法參數回 400；無快取回 404。"""
        _seed_sample_account("api_stat_user")

        ok_resp = api_client.get(
            "/api/analytics/stats",
            params={"source_type": "account", "source_id": "api_stat_user"},
        )
        assert ok_resp.status_code == 200
        body = ok_resp.json()
        assert body["source_id"] == "api_stat_user"
        assert body["overview"]["total_posts"] == 3

        bad_resp = api_client.get(
            "/api/analytics/stats",
            params={"source_type": "account", "source_id": "../evil"},
        )
        assert bad_resp.status_code == 400
        assert bad_resp.json()["code"] == "VALIDATION_ERROR"

        bad_type_resp = api_client.get(
            "/api/analytics/stats",
            params={"source_type": "invalid", "source_id": "api_stat_user"},
        )
        assert bad_type_resp.status_code == 400
        assert bad_type_resp.json()["code"] == "VALIDATION_ERROR"

        not_found_resp = api_client.get(
            "/api/analytics/stats",
            params={"source_type": "account", "source_id": "nobody_here"},
        )
        assert not_found_resp.status_code == 404
        assert not_found_resp.json()["code"] == "NOT_FOUND"

    @pytest.mark.parametrize("export_fmt", ["xlsx", "html", "md", "json"])
    def test_post_analytics_export_all_formats(
        self,
        api_client: TestClient,
        export_fmt: str,
    ) -> None:
        """POST /api/analytics/export 四種格式皆應回傳 200 與 attachment 下載標頭。"""
        _seed_sample_account("export_user")
        resp = api_client.post(
            "/api/analytics/export",
            headers=_XHR_HEADERS,
            json={
                "source_type": "account",
                "source_id": "export_user",
                "format": export_fmt,
                "llm_report_markdown": "## 測試洞察\n- 表現優異",
            },
        )
        assert resp.status_code == 200
        disp = resp.headers.get("Content-Disposition", "")
        assert "attachment" in disp
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"
        assert len(resp.content) > 0

        if export_fmt == "xlsx":
            with zipfile.ZipFile(io.BytesIO(resp.content), "r") as zf:
                assert "xl/worksheets/sheet5.xml" in zf.namelist()
        elif export_fmt == "json":
            parsed = json.loads(resp.content.decode("utf-8"))
            assert parsed["source_id"] == "export_user" if "source_id" in parsed else "stats" in parsed

    def test_post_analytics_export_security_and_validation(
        self,
        api_client: TestClient,
    ) -> None:
        """缺乏 CSRF 標頭回 403；超長 llm_report_markdown 或非法格式回 400；無快取回 404。"""
        _seed_sample_account("sec_user")

        no_csrf = api_client.post(
            "/api/analytics/export",
            json={"source_type": "account", "source_id": "sec_user", "format": "md"},
        )
        assert no_csrf.status_code == 403
        assert no_csrf.json()["code"] == "CSRF_HEADER_REQUIRED"

        too_long = api_client.post(
            "/api/analytics/export",
            headers=_XHR_HEADERS,
            json={
                "source_type": "account",
                "source_id": "sec_user",
                "format": "md",
                "llm_report_markdown": "A" * 25001,
            },
        )
        assert too_long.status_code == 400
        assert too_long.json()["code"] == "VALIDATION_ERROR"

        missing = api_client.post(
            "/api/analytics/export",
            headers=_XHR_HEADERS,
            json={"source_type": "account", "source_id": "ghost_user", "format": "xlsx"},
        )
        assert missing.status_code == 404
        assert missing.json()["code"] == "NOT_FOUND"

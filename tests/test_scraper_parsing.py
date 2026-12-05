"""驗證 Threads 爬蟲時間解析、日期過濾與 JSON 結構化擷取契約。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from backend.core import scraper
from backend.core.config import TAIPEI_TZ
from backend.core.scraper import (
    TAB_ROUTES,
    deduplicate_cross_categories,
    extract_posts_from_json,
    filter_by_date,
    parse_date_bound,
    scrape_account_async,
)


class TestDateParsingAndFiltering:
    """測試台灣時區 UTC+8 日期邊界解析與貼文時間篩選。"""

    def test_parse_date_bound_taipei_timezone(self) -> None:
        """since 應為當日 00:00:00 (UTC+8)，until 應為 23:59:59 (UTC+8)。"""
        assert parse_date_bound(None) is None
        assert parse_date_bound("") is None

        since_ts = parse_date_bound("2026-03-15", end_of_day=False)
        until_ts = parse_date_bound("2026-03-15", end_of_day=True)

        expected_start = int(datetime(2026, 3, 15, 0, 0, 0, tzinfo=TAIPEI_TZ).timestamp())
        expected_end = int(datetime(2026, 3, 15, 23, 59, 59, tzinfo=TAIPEI_TZ).timestamp())

        assert since_ts == expected_start
        assert until_ts == expected_end
        assert until_ts - since_ts == 86399

    def test_filter_by_date_boundaries_and_none_timestamp(self) -> None:
        """應精準保留邊界內貼文，並於設定日期條件時略過 timestamp 為 None 者。"""
        since_ts = parse_date_bound("2026-03-10", end_of_day=False)
        until_ts = parse_date_bound("2026-03-12", end_of_day=True)
        assert since_ts is not None and until_ts is not None

        collected: dict[str, dict[str, Any]] = {
            "threads:before": {"id": "before", "timestamp": since_ts - 1},
            "threads:exact_start": {"id": "exact_start", "timestamp": since_ts},
            "threads:middle": {"id": "middle", "timestamp": since_ts + 3600},
            "threads:exact_end": {"id": "exact_end", "timestamp": until_ts},
            "threads:after": {"id": "after", "timestamp": until_ts + 1},
            "threads:missing_ts": {"id": "missing_ts", "timestamp": None},
        }

        filtered = filter_by_date(collected, since_ts, until_ts)
        assert set(filtered.keys()) == {
            "threads:exact_start",
            "threads:middle",
            "threads:exact_end",
        }

        # 未設定日期邊界時應完整保留
        assert filter_by_date(collected, None, None) is collected


class TestExtractPostsFromJson:
    """測試 SSR/GraphQL JSON 遞迴抽取與四大核心契約。"""

    def test_reposts_tab_keeps_original_author_and_filter_author_is_false(self) -> None:
        """reposts 分頁必須為 filter_author=False，且保留原作者名稱與原文連結。"""
        assert TAB_ROUTES["reposts"]["filter_author"] is False

        payload = {
            "thread_items": [
                {
                    "post": {
                        "pk": "9001",
                        "code": "ORIG_CODE",
                        "user": {"username": "original_creator"},
                        "caption": {"text": "這是一篇被目標帳號轉發的貼文"},
                        "taken_at": 1773115200,
                        "like_count": 88,
                        "text_post_app_info": {
                            "direct_reply_count": 4,
                            "repost_count": 12,
                        },
                    }
                }
            ]
        }

        collected: dict[str, dict[str, Any]] = {}
        added = extract_posts_from_json(
            payload,
            target_username="target_user",
            category="reposts",
            filter_author=TAB_ROUTES["reposts"]["filter_author"],
            collected=collected,
        )

        assert added == 1
        assert "reposts:9001" in collected
        record = collected["reposts:9001"]
        assert record["username"] == "original_creator"
        assert record["url"] == "https://www.threads.com/@original_creator/post/ORIG_CODE"
        assert record["category_label"] == "轉發"

    def test_dedup_key_scoped_by_category(self) -> None:
        """去重鍵 f'{category}:{id}' 應允許同一貼文 ID 跨分類共存不互蓋。"""
        post_json = {
            "post": {
                "pk": "555",
                "code": "SAME_555",
                "user": {"username": "Target_User"},
                "caption": {"text": "跨分類貼文"},
                "taken_at": 1773115200,
            }
        }
        collected: dict[str, dict[str, Any]] = {}

        added_threads = extract_posts_from_json(
            post_json, "target_user", "threads", True, collected
        )
        added_dup = extract_posts_from_json(
            post_json, "target_user", "threads", True, collected
        )
        added_reposts = extract_posts_from_json(
            post_json, "target_user", "reposts", False, collected
        )

        assert added_threads == 1
        assert added_dup == 0
        assert added_reposts == 1
        assert set(collected.keys()) == {"threads:555", "reposts:555"}

    def test_thread_roots_detected_only_on_consecutive_self_replies(self) -> None:
        """thread_roots 僅於前兩篇作者皆為目標作者時紀錄起點。"""
        payload = {
            "items": [
                {
                    "thread_items": [
                        {
                            "post": {
                                "pk": "10",
                                "code": "ROOT_10",
                                "user": {"username": "TargetUser"},
                                "caption": {"text": "串文第 1 篇"},
                                "taken_at": 1773115200,
                            }
                        },
                        {
                            "post": {
                                "pk": "11",
                                "code": "CONT_11",
                                "user": {"username": "targetuser"},
                                "caption": {"text": "串文第 2 篇（作者自回）"},
                                "taken_at": 1773115260,
                            }
                        },
                    ]
                },
                {
                    "thread_items": [
                        {
                            "post": {
                                "pk": "20",
                                "code": "SINGLE_20",
                                "user": {"username": "targetuser"},
                                "caption": {"text": "作者發問"},
                                "taken_at": 1773115300,
                            }
                        },
                        {
                            "post": {
                                "pk": "21",
                                "code": "OTHER_21",
                                "user": {"username": "stranger"},
                                "caption": {"text": "路人留言"},
                                "taken_at": 1773115360,
                            }
                        },
                    ]
                },
            ]
        }

        collected: dict[str, dict[str, Any]] = {}
        thread_roots: dict[str, str] = {}
        extract_posts_from_json(
            payload,
            target_username="targetuser",
            category="threads",
            filter_author=True,
            collected=collected,
            thread_roots=thread_roots,
        )

        assert thread_roots == {
            "threads:10": "https://www.threads.com/@targetuser/post/ROOT_10"
        }
        # 路人留言不應被收入
        assert "threads:21" not in collected
        assert "threads:10" in collected and "threads:11" in collected and "threads:20" in collected

    def test_reply_map_records_reply_to_url_only_in_replies_category(self) -> None:
        """replies 分頁應替 thread_items[1:] 記錄 thread_items[0] 的 reply_to_url。"""
        payload = {
            "thread_items": [
                {
                    "post": {
                        "pk": "300",
                        "code": "PARENT_300",
                        "user": {"username": "ParentAuthor"},
                        "caption": {"text": "原發問貼文"},
                        "taken_at": 1773115000,
                    }
                },
                {
                    "post": {
                        "pk": "301",
                        "code": "REPLY_301",
                        "user": {"username": "target_user"},
                        "caption": {"text": "目標帳號的回覆"},
                        "taken_at": 1773115100,
                        "text_post_app_info": {"is_reply": True},
                    }
                },
            ]
        }

        replies_collected: dict[str, dict[str, Any]] = {}
        extract_posts_from_json(
            payload, "target_user", "replies", True, replies_collected
        )
        assert "replies:301" in replies_collected
        assert (
            replies_collected["replies:301"]["reply_to_url"]
            == "https://www.threads.com/@parentauthor/post/PARENT_300"
        )
        assert replies_collected["replies:301"]["is_reply"] is True

        threads_collected: dict[str, dict[str, Any]] = {}
        extract_posts_from_json(
            payload, "target_user", "threads", True, threads_collected
        )
        assert threads_collected["threads:301"]["reply_to_url"] is None

    def test_quoted_post_url_and_media_dedup(self) -> None:
        """應正確組裝 quoted_post_url 並對多種來源的 media_urls 去重。"""
        payload = {
            "post": {
                "pk": "400",
                "code": "QUOTE_400",
                "user": {"username": "target_user"},
                "caption": {"text": "引用一篇貼文並附圖"},
                "taken_at": 1773115200,
                "image_versions2": {
                    "candidates": [{"url": "https://cdn.example.com/1.jpg"}]
                },
                "carousel_media": [
                    {
                        "image_versions2": {
                            "candidates": [{"url": "https://cdn.example.com/1.jpg"}]
                        },
                        "video_versions": [{"url": "https://cdn.example.com/2.mp4"}],
                    }
                ],
                "text_post_app_info": {
                    "share_info": {
                        "quoted_post": {
                            "code": "QUOTED_99",
                            "user": {"username": "quoted_author"},
                        }
                    }
                },
            }
        }

        collected: dict[str, dict[str, Any]] = {}
        extract_posts_from_json(payload, "target_user", "threads", True, collected)
        rec = collected["threads:400"]
        assert rec["quoted_post_url"] == "https://www.threads.com/@quoted_author/post/QUOTED_99"
        assert rec["media_urls"] == [
            "https://cdn.example.com/1.jpg",
            "https://cdn.example.com/2.mp4",
        ]


class TestScrapeAccountConfirmThreshold:
    """測試 scrape_account_async 達 confirm_threshold 時的暫停確認與存檔行為（Mock Playwright）。"""

    def test_confirm_threshold_continue_updates_next_threshold_and_false_stops_gracefully(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """達門檻時應呼叫 on_confirm(count)，True 更新下一門檻、False 優雅停止並存檔。"""
        launch_calls: list[dict[str, Any]] = []
        scroll_batches = [
            [("1", "C1"), ("2", "C2")],
            [("3", "C3"), ("4", "C4")],
            [("5", "C5"), ("6", "C6")],
        ]
        batch_idx = 0

        class FakeResponse:
            def __init__(self, payload: dict[str, Any]) -> None:
                self.url = "https://www.threads.com/graphql/query"
                self.status = 200
                self._payload = payload

            async def text(self) -> str:
                return json.dumps(self._payload)

        class FakeLocator:
            async def all_inner_texts(self) -> list[str]:
                return []

        class FakePage:
            def __init__(self) -> None:
                self._listeners: dict[str, list[Any]] = {}
                self._closed = False

            def locator(self, _selector: str) -> FakeLocator:
                return FakeLocator()

            def on(self, event: str, handler: Any) -> None:
                self._listeners.setdefault(event, []).append(handler)

            def remove_listener(self, event: str, handler: Any) -> None:
                handlers = self._listeners.get(event, [])
                if handler in handlers:
                    handlers.remove(handler)

            def is_closed(self) -> bool:
                return self._closed

            async def goto(self, *_args: Any, **_kwargs: Any) -> None:
                return None

            async def content(self) -> str:
                return "<html></html>"

            async def evaluate(self, script: str) -> None:
                nonlocal batch_idx
                if "scrollTo" in script and batch_idx < len(scroll_batches):
                    batch = scroll_batches[batch_idx]
                    batch_idx += 1
                    payload = {
                        "thread_items": [
                            {
                                "post": {
                                    "pk": pk,
                                    "code": code,
                                    "user": {"username": "demo_user"},
                                    "caption": {"text": f"測試貼文 {pk}"},
                                    "taken_at": 1773115200 + int(pk),
                                }
                            }
                            for pk, code in batch
                        ]
                    }
                    resp = FakeResponse(payload)
                    for handler in list(self._listeners.get("response", [])):
                        handler(resp)
                    await asyncio.sleep(0)

        class FakeContext:
            def __init__(self) -> None:
                self.pages = [FakePage()]

            def on(self, *_args: Any, **_kwargs: Any) -> None:
                return None

            async def close(self) -> None:
                self.pages[0]._closed = True

        class FakeChromium:
            async def launch_persistent_context(self, **kwargs: Any) -> FakeContext:
                launch_calls.append(kwargs)
                return FakeContext()

        class FakePlaywright:
            def __init__(self) -> None:
                self.chromium = FakeChromium()

            async def stop(self) -> None:
                return None

        class FakePlaywrightFactory:
            async def start(self) -> FakePlaywright:
                return FakePlaywright()

        async def fast_sleep(_sec: float, cancel_event: asyncio.Event) -> bool:
            await asyncio.sleep(0)
            return cancel_event.is_set()

        monkeypatch.setattr(scraper, "async_playwright", lambda: FakePlaywrightFactory())
        monkeypatch.setattr(scraper, "_sleep_interruptible", fast_sleep)

        confirm_counts: list[int] = []

        async def on_confirm(count: int) -> bool:
            confirm_counts.append(count)
            # 第一次達門檻 (2 則) 回傳 True 繼續，第二次達門檻 (4 則) 回傳 False 停止並存檔
            return len(confirm_counts) == 1

        output_json = tmp_path / "out" / "threads_demo_user.json"
        result = asyncio.run(
            scrape_account_async(
                username="demo_user",
                tabs=["threads"],
                since=None,
                until=None,
                expand_threads=False,
                max_idle=3,
                cancel_event=asyncio.Event(),
                on_progress=lambda *_a, **_kw: None,
                output_base=output_json,
                headless=True,
                confirm_threshold=2,
                on_confirm=on_confirm,
            )
        )

        assert launch_calls[0]["headless"] is True
        assert confirm_counts == [2, 4]
        assert result["cancelled"] is True
        assert result["total_posts"] == 4
        assert output_json.is_file()
        saved = json.loads(output_json.read_text(encoding="utf-8"))
        assert saved["total_posts"] == 4
        assert batch_idx == 2  # 第 3 批未再繼續捲動


class TestDeduplicateCrossCategories:
    """測試跨分類貼文自動去重邏輯（串文 > 回覆 > 影音內容 > 轉發）。"""

    def test_dedup_keeps_higher_priority_category_and_merges_media(self) -> None:
        """同 ID 貼文同時出現在串文與影音內容時，應只保留串文並合併 media_urls。"""
        collected: dict[str, dict[str, Any]] = {
            "media:100": {
                "id": "100",
                "category": "media",
                "text": "帶圖串文",
                "media_urls": ["https://cdn.example.com/a.jpg"],
            },
            "threads:100": {
                "id": "100",
                "category": "threads",
                "text": "帶圖串文",
                "media_urls": ["https://cdn.example.com/b.jpg"],
            },
            "media:200": {
                "id": "200",
                "category": "media",
                "text": "帶圖回覆",
                "media_urls": ["https://cdn.example.com/c.jpg"],
            },
            "replies:200": {
                "id": "200",
                "category": "replies",
                "text": "帶圖回覆",
                "media_urls": [],
            },
            "reposts:300": {
                "id": "300",
                "category": "reposts",
                "text": "他人轉發",
                "media_urls": [],
            },
        }
        deduped = deduplicate_cross_categories(collected)
        assert set(deduped.keys()) == {"threads:100", "replies:200", "reposts:300"}
        assert deduped["threads:100"]["media_urls"] == [
            "https://cdn.example.com/b.jpg",
            "https://cdn.example.com/a.jpg",
        ]
        assert deduped["replies:200"]["media_urls"] == ["https://cdn.example.com/c.jpg"]

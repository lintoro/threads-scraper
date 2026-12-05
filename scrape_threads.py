"""
Threads 帳號貼文匯出工具 CLI 相容層。
保留原有 CLI 參數介面，內部委派 backend.core.scraper 非同步引擎執行。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from backend.core.config import TAIPEI_TZ, configure_console_utf8
from backend.core.scraper import (
    TAB_ROUTES,
    build_post_record,
    extract_posts_from_json,
    filter_by_date,
    parse_date_bound,
    scrape_account_async,
)

__all__ = [
    "TAB_ROUTES",
    "TAIPEI_TZ",
    "build_post_record",
    "extract_posts_from_json",
    "filter_by_date",
    "main",
    "parse_date_bound",
]


def _cli_progress(
    stage: str,
    message: str,
    *,
    level: str = "info",
    current_tab: str | None = None,
    loaded_count: int | None = None,
    oldest_ts: int | None = None,
    progress_pct: int | None = None,
) -> None:
    """將引擎進度回報輸出至終端機。"""
    prefix = "[警告] " if level == "warn" else ("[錯誤] " if level == "error" else "")
    print(f"{prefix}{message}")


async def _run_cli(args: argparse.Namespace) -> None:
    """解析參數並執行非同步爬蟲任務。"""
    username = args.username.lstrip("@").strip()
    if args.tabs.strip().lower() == "all":
        tabs = list(TAB_ROUTES.keys())
    else:
        tabs = [t.strip().lower() for t in args.tabs.split(",") if t.strip().lower() in TAB_ROUTES]
        if not tabs:
            tabs = ["threads"]

    output_path = Path(args.output) if args.output else None
    cancel_event = asyncio.Event()

    async def _wait_for_terminal_enter() -> None:
        print("\n" + "=" * 50)
        print("請在開啟的瀏覽器視窗確認：")
        print("1. 若未登入 Threads，建議先手動登入（登入狀態會保留在 .browser_profile）。")
        print("2. 確認登入完成後，回到此處按下 [Enter] 開始自動擷取...")
        print("=" * 50)
        await asyncio.to_thread(input)

    headless = args.auto and not args.headed

    result = await scrape_account_async(
        username=username,
        tabs=tabs,
        since=args.since,
        until=args.until,
        expand_threads=args.expand_threads,
        max_idle=args.max_idle,
        cancel_event=cancel_event,
        on_progress=_cli_progress,
        output_base=output_path,
        wait_for_ready=None if args.auto else _wait_for_terminal_enter,
        headless=headless,
    )
    print(f"\n完成！符合條件共 {result['total_posts']} 篇，已產出：")
    for fmt, path_str in result["paths"].items():
        print(f"  - [{fmt.upper()}] {Path(path_str).resolve()}")


def main() -> None:
    """CLI 主進入點。"""
    configure_console_utf8()
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    parser = argparse.ArgumentParser(description="擷取指定 Threads 帳號四大分類並匯出 JSON / MD / HTML")
    parser.add_argument("username", nargs="?", default="sylvan0111", help="目標 Threads 帳號 (不含 @)")
    parser.add_argument("-o", "--output", default=None, help="輸出檔案路徑基底")
    parser.add_argument("--tabs", default="threads", help="要爬取的分類，逗號分隔：threads,replies,media,reposts 或 all")
    parser.add_argument("--since", default=None, help="起始日期 YYYY-MM-DD (含當日 00:00:00)")
    parser.add_argument("--until", default=None, help="結束日期 YYYY-MM-DD (含當日 23:59:59，留空則抓到最新)")
    parser.add_argument("--expand-threads", action="store_true", help="自動進入長串文展開並合併作者續篇")
    parser.add_argument("--max-idle", type=int, default=6, help="連續幾次捲動無新貼文後自動結束 (預設 6)")
    parser.add_argument("--auto", action="store_true", help="跳過手動按 Enter 確認，載入後直接自動捲動擷取")
    parser.add_argument("--headed", action="store_true", help="顯示瀏覽器視窗（預設為無頭背景執行）")
    args = parser.parse_args()

    try:
        asyncio.run(_run_cli(args))
    except KeyboardInterrupt:
        print("\n偵測到使用者中斷，程式已結束。")


if __name__ == "__main__":
    main()

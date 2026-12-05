"""
Threads 貼文匯出 CLI 相容層。
保留 python exporter.py <json_file> 介面，內部委派 backend.core.exporter 執行。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from backend.core.config import TAIPEI_TZ, configure_console_utf8
from backend.core.exporter import (
    CATEGORY_LABELS,
    build_result_payload,
    render_html,
    render_markdown,
    save_all_formats,
)

__all__ = [
    "CATEGORY_LABELS",
    "TAIPEI_TZ",
    "build_result_payload",
    "main",
    "render_html",
    "render_markdown",
    "save_all_formats",
]


def main() -> None:
    """CLI 主進入點：讀取既有 JSON 並重新產出 JSON / MD / HTML。"""
    configure_console_utf8()
    parser = argparse.ArgumentParser(description="將既有的 Threads JSON 轉換產出 MD 與 HTML")
    parser.add_argument("json_file", help="既有 JSON 檔案路徑")
    args = parser.parse_args()

    src = Path(args.json_file)
    data = json.loads(src.read_text(encoding="utf-8"))
    collected = {
        f"{p.get('category', 'threads')}:{p['id']}": p
        for p in data.get("posts", [])
        if p.get("id")
    }
    paths = save_all_formats(src, data.get("username", src.stem), collected)
    for fmt, p in paths.items():
        print(f"已產出 {fmt.upper()}: {p.resolve()}")


if __name__ == "__main__":
    main()

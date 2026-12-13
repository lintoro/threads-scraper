"""Threads 貼文資料儲存、帳號快取管理與多格式匯出器（JSON / MD / HTML / CSV / XLSX）。"""

from __future__ import annotations

import csv
import html
import io
import json
import math
import os
import re
import shutil
import time
import uuid
import zipfile
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from backend.core import config
from backend.core.config import TAIPEI_TZ, validate_username

CATEGORY_LABELS = {
    "threads": "串文",
    "replies": "回覆",
    "media": "影音內容",
    "reposts": "轉發",
}

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_XML_ILLEGAL_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_SHEET_NAME_INVALID_RE = re.compile(r"[\\/?*\[\]:\x00-\x1f]")
_MAX_EXCEL_SHEET_NAME_LEN = 31
_SPREADSHEET_HEADERS = (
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
)
_XLSX_COL_WIDTHS = (10, 18, 24, 55, 10, 10, 10, 36, 36, 36, 45)
_XLSX_NUMERIC_COLS = frozenset({4, 5, 6})  # 愛心數、留言數、轉發數 (0-based)
_XLSX_HYPERLINK_COLS = {7, 8, 9}  # 貼文連結、回覆對象連結、引用貼文連結 (0-based)
_WEEKDAY_LABELS = ("週一", "週二", "週三", "週四", "週五", "週六", "週日")
_SOURCE_TYPE_LABELS = {
    "account": "帳號貼文",
    "trend": "趨勢關鍵字",
    "replies": "單篇貼文回應",
}
_CSV_COLUMNS = (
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
)


def _atomic_write_text(target_path: Path, content: str, encoding: str = "utf-8") -> None:
    """使用同目錄暫存檔搭配 os.replace 原子寫入檔案，並重試 Windows 暫時性檔案鎖定。"""
    tmp_path = target_path.with_name(f".{target_path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp_path.write_text(content, encoding=encoding)
        last_err: PermissionError | None = None
        for attempt in range(5):
            try:
                os.replace(tmp_path, target_path)
                return
            except PermissionError as exc:
                last_err = exc
                if attempt < 4:
                    time.sleep(0.15)
        # 若防毒軟體或檔案總管預覽持續鎖定 .tmp 導致 os.replace 失敗，降級直接覆寫目標檔
        try:
            target_path.write_text(content, encoding=encoding)
        except PermissionError as exc:
            raise PermissionError(
                f"無法寫入檔案 {target_path}，請確認該檔案未在其他程式中開啟或被防毒軟體鎖定。"
            ) from (last_err or exc)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _sanitize_spreadsheet_cell(value: Any) -> str:
    """將欄位轉為字串並跳脫開頭公式字元，防範試算表公式注入。"""
    if value is None:
        return ""
    text = str(value)
    if text.startswith(_FORMULA_PREFIXES):
        return "'" + text
    return text


def _sanitize_csv_cell(value: Any) -> str:
    """CSV 欄位公式注入防護（委派共用試算表防護函式）。"""
    return _sanitize_spreadsheet_cell(value)


def build_result_payload(username: str, collected: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """依發佈時間降序整理貼文資料結構。"""
    posts = sorted(
        collected.values(),
        key=lambda x: x.get("timestamp") or 0,
        reverse=True,
    )
    counts: dict[str, int] = {}
    for p in posts:
        cat = p.get("category", "threads")
        counts[cat] = counts.get(cat, 0) + 1

    return {
        "username": username,
        "profile_url": f"https://www.threads.com/@{username}",
        "scraped_at": datetime.now(tz=TAIPEI_TZ).isoformat(),
        "total_posts": len(posts),
        "category_counts": counts,
        "posts": posts,
    }


def render_markdown(payload: dict[str, Any]) -> str:
    """將貼文資料渲染為易讀的 Markdown 文件。"""
    username = payload["username"]
    posts = payload["posts"]
    counts = payload.get("category_counts") or {}
    summary = " / ".join(
        f"{CATEGORY_LABELS.get(k, k)} {v} 篇" for k, v in counts.items()
    )

    lines = [
        f"# Threads 貼文彙整：@{username}",
        "",
        f"- **帳號網址**：{payload['profile_url']}",
        f"- **擷取時間**：{payload['scraped_at']}",
        f"- **總貼文數**：{payload['total_posts']} 篇" + (f"（{summary}）" if summary else ""),
        "",
        "---",
        "",
    ]

    for idx, post in enumerate(posts, start=1):
        cat_label = post.get("category_label") or CATEGORY_LABELS.get(post.get("category", "threads"), "串文")
        author = post.get("username") or username
        pub = post.get("published_at") or "未知時間"
        likes = post.get("like_count") if post.get("like_count") is not None else "-"
        replies = post.get("reply_count") if post.get("reply_count") is not None else "-"
        reposts = post.get("repost_count") if post.get("repost_count") is not None else "-"
        url = post.get("url") or ""
        text = (post.get("text") or "").strip() or "*(無文字內容)*"
        media_urls = post.get("media_urls") or []
        reply_to_url = post.get("reply_to_url")
        quoted_url = post.get("quoted_post_url")

        lines.append(f"## {idx}. [{cat_label}] @{author} · {pub}")
        lines.append("")
        lines.append(f"❤️ {likes}　💬 {replies}　🔁 {reposts}　｜　[查看原貼文]({url})")
        if reply_to_url:
            lines.append(f"- **回覆對象**：{reply_to_url}")
        if quoted_url:
            lines.append(f"- **引用貼文**：{quoted_url}")
        lines.append("")
        lines.append(text)
        lines.append("")
        if media_urls:
            lines.append("**附帶媒體連結：**")
            for m_idx, m_url in enumerate(media_urls, start=1):
                lines.append(f"- [媒體 {m_idx}]({m_url})")
            lines.append("")
        lines.append("---")
        lines.append("")

    return "\n".join(lines)


def render_html(payload: dict[str, Any]) -> str:
    """將貼文資料渲染為獨立離線、支援分類切換、搜尋與排序的單頁 HTML 閱讀器。"""
    username = html.escape(payload["username"])
    profile_url = html.escape(payload["profile_url"])
    scraped_at = html.escape(payload["scraped_at"])
    total_posts = payload["total_posts"]
    posts_json = json.dumps(payload["posts"], ensure_ascii=False).replace("</", "<\\/")

    return f"""<!DOCTYPE html>
<html lang="zh-Hant-TW">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>@{username} - Threads 貼文彙整 ({total_posts} 篇)</title>
  <style>
    :root {{
      --bg: #f8fafc;
      --card: #ffffff;
      --border: #e2e8f0;
      --text: #0f172a;
      --muted: #64748b;
      --accent: #2563eb;
      --accent-soft: #eff6ff;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft JhengHei", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.65;
    }}
    .container {{
      max-width: 840px;
      margin: 0 auto;
      padding: 28px 16px 60px;
    }}
    header {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 20px 24px;
      margin-bottom: 14px;
    }}
    header h1 {{ margin: 0 0 6px; font-size: 22px; }}
    header .meta {{
      color: var(--muted);
      font-size: 14px;
      display: flex;
      flex-wrap: wrap;
      gap: 14px;
    }}
    header a {{ color: var(--accent); text-decoration: none; }}
    header a:hover {{ text-decoration: underline; }}
    .tabs {{
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      margin-bottom: 10px;
    }}
    .tab-btn {{
      padding: 7px 14px;
      border: 1px solid var(--border);
      border-radius: 999px;
      background: var(--card);
      color: var(--text);
      font-size: 13px;
      cursor: pointer;
    }}
    .tab-btn.active {{
      background: var(--accent);
      color: #ffffff;
      border-color: var(--accent);
      font-weight: 600;
    }}
    .toolbar {{
      display: flex;
      gap: 10px;
      flex-wrap: wrap;
      margin-bottom: 18px;
      position: sticky;
      top: 10px;
      z-index: 10;
      background: rgba(248, 250, 252, 0.94);
      backdrop-filter: blur(6px);
      padding: 8px 0;
    }}
    .toolbar input {{
      flex: 1;
      min-width: 220px;
      padding: 10px 14px;
      border: 1px solid var(--border);
      border-radius: 10px;
      font-size: 14px;
      background: var(--card);
    }}
    .toolbar select {{
      padding: 10px 12px;
      border: 1px solid var(--border);
      border-radius: 10px;
      font-size: 14px;
      background: var(--card);
      cursor: pointer;
    }}
    .count-badge {{
      display: flex;
      align-items: center;
      padding: 0 12px;
      font-size: 13px;
      color: var(--muted);
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
    }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 18px 22px;
      margin-bottom: 14px;
    }}
    .card-header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px;
      margin-bottom: 10px;
      font-size: 13px;
      color: var(--muted);
    }}
    .badge {{
      display: inline-block;
      padding: 2px 8px;
      border-radius: 6px;
      font-size: 12px;
      font-weight: 600;
      background: var(--accent-soft);
      color: var(--accent);
      margin-right: 6px;
    }}
    .card-header a {{
      color: var(--accent);
      text-decoration: none;
      font-weight: 500;
    }}
    .card-header a:hover {{ text-decoration: underline; }}
    .card-text {{
      white-space: pre-wrap;
      word-break: break-word;
      font-size: 15px;
      margin-bottom: 12px;
    }}
    .extra-links {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-bottom: 10px;
    }}
    .media-link {{
      display: inline-block;
      font-size: 13px;
      padding: 4px 10px;
      background: var(--accent-soft);
      color: var(--accent);
      border-radius: 6px;
      text-decoration: none;
    }}
    .stats {{
      display: flex;
      gap: 16px;
      font-size: 13px;
      color: var(--muted);
      border-top: 1px solid var(--border);
      padding-top: 10px;
    }}
    mark {{
      background: #fef08a;
      padding: 0 2px;
      border-radius: 3px;
    }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <h1>Threads 貼文彙整：@{username}</h1>
      <div class="meta">
        <span>總計 <strong>{total_posts}</strong> 篇</span>
        <span>擷取時間：{scraped_at}</span>
        <span><a href="{profile_url}" target="_blank" rel="noopener">開啟原帳號頁面 ↗</a></span>
      </div>
    </header>

    <div id="tabs" class="tabs"></div>

    <div class="toolbar">
      <input id="search" type="search" placeholder="搜尋貼文或原作者關鍵字..." />
      <select id="sort">
        <option value="newest">最新發佈優先</option>
        <option value="oldest">最舊發佈優先</option>
        <option value="likes">按讚數最高</option>
        <option value="replies">留言數最多</option>
      </select>
      <div id="count" class="count-badge">顯示 {total_posts} 篇</div>
    </div>

    <main id="list"></main>
  </div>

  <script>
    const POSTS = {posts_json};
    const LABELS = {{"all":"全部","threads":"串文","replies":"回覆","media":"影音內容","reposts":"轉發"}};
    const tabsEl = document.getElementById("tabs");
    const listEl = document.getElementById("list");
    const searchEl = document.getElementById("search");
    const sortEl = document.getElementById("sort");
    const countEl = document.getElementById("count");
    let activeTab = "all";

    function escapeHtml(str) {{
      return (str || "").replace(/[&<>"']/g, m => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[m]));
    }}

    function highlightText(text, q) {{
      const safe = escapeHtml(text || "(無文字內容)");
      if (!q) return safe;
      const escapedQ = q.replace(/[.*+?^${{}}()|[\\]\\\\]/g, "\\\\$&");
      return safe.replace(new RegExp(escapedQ, "gi"), m => `<mark>${{m}}</mark>`);
    }}

    function renderTabs() {{
      const counts = {{ all: POSTS.length }};
      for (const p of POSTS) {{
        const c = p.category || "threads";
        counts[c] = (counts[c] || 0) + 1;
      }}
      const keys = ["all", "threads", "replies", "media", "reposts"].filter(k => k === "all" || counts[k]);
      tabsEl.innerHTML = keys.map(k => `
        <button class="tab-btn ${{activeTab === k ? "active" : ""}}" data-tab="${{k}}">
          ${{LABELS[k] || k}} (${{counts[k] || 0}})
        </button>
      `).join("");
      tabsEl.querySelectorAll(".tab-btn").forEach(btn => {{
        btn.addEventListener("click", () => {{
          activeTab = btn.dataset.tab;
          renderTabs();
          render();
        }});
      }});
    }}

    function render() {{
      const q = searchEl.value.trim();
      const mode = sortEl.value;
      let items = POSTS.filter(p => {{
        if (activeTab !== "all" && (p.category || "threads") !== activeTab) return false;
        if (!q) return true;
        const ql = q.toLowerCase();
        return (p.text || "").toLowerCase().includes(ql) || (p.username || "").toLowerCase().includes(ql);
      }});

      items.sort((a, b) => {{
        if (mode === "oldest") return (a.timestamp || 0) - (b.timestamp || 0);
        if (mode === "likes") return (b.like_count || 0) - (a.like_count || 0);
        if (mode === "replies") return (b.reply_count || 0) - (a.reply_count || 0);
        return (b.timestamp || 0) - (a.timestamp || 0);
      }});

      countEl.textContent = `顯示 ${{items.length}} 篇`;
      listEl.innerHTML = items.map((p, i) => {{
        const pub = p.published_at ? p.published_at.replace("T", " ").replace("+08:00", "") : "未知時間";
        const cat = p.category_label || LABELS[p.category] || "串文";
        const links = [];
        if (p.reply_to_url) links.push(`<a class="media-link" href="${{escapeHtml(p.reply_to_url)}}" target="_blank" rel="noopener">回覆對象原貼文 ↗</a>`);
        if (p.quoted_post_url) links.push(`<a class="media-link" href="${{escapeHtml(p.quoted_post_url)}}" target="_blank" rel="noopener">引用貼文 ↗</a>`);
        (p.media_urls || []).forEach((u, idx) => {{
          links.push(`<a class="media-link" href="${{escapeHtml(u)}}" target="_blank" rel="noopener">媒體連結 ${{idx + 1}} ↗</a>`);
        }});
        return `
          <article class="card">
            <div class="card-header">
              <span><span class="badge">${{escapeHtml(cat)}}</span>#${{i + 1}} · @${{escapeHtml(p.username || "")}} · ${{escapeHtml(pub)}}</span>
              <a href="${{escapeHtml(p.url)}}" target="_blank" rel="noopener">查看原貼文 ↗</a>
            </div>
            <div class="card-text">${{highlightText(p.text, q)}}</div>
            ${{links.length ? `<div class="extra-links">${{links.join("")}}</div>` : ""}}
            <div class="stats">
              <span>❤️ ${{p.like_count ?? "-"}}</span>
              <span>💬 ${{p.reply_count ?? "-"}}</span>
              <span>🔁 ${{p.repost_count ?? "-"}}</span>
            </div>
          </article>
        `;
      }}).join("");
    }}

    searchEl.addEventListener("input", render);
    sortEl.addEventListener("change", render);
    renderTabs();
    render();
  </script>
</body>
</html>
"""


def render_csv(payload: dict[str, Any]) -> bytes:
    """將貼文資料即時渲染為含 UTF-8 BOM 的 CSV 位元組，並防範 Excel 公式注入。"""
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(_CSV_COLUMNS)

    default_username = payload.get("username") or ""
    for post in payload.get("posts") or []:
        cat = post.get("category", "threads")
        cat_label = post.get("category_label") or CATEGORY_LABELS.get(cat, cat)
        media_joined = "\n".join(post.get("media_urls") or [])
        row = [
            cat_label,
            post.get("username") or default_username,
            post.get("published_at") or "",
            post.get("text") or "",
            post.get("like_count"),
            post.get("reply_count"),
            post.get("repost_count"),
            post.get("url") or "",
            post.get("reply_to_url") or "",
            post.get("quoted_post_url") or "",
            media_joined,
        ]
        writer.writerow([_sanitize_spreadsheet_cell(cell) for cell in row])

    return buf.getvalue().encode("utf-8-sig")


def _col_letter(col_idx_1based: int) -> str:
    """將 1-based 欄位索引轉為 Excel 欄名（如 1 -> A、11 -> K）。"""
    letters: list[str] = []
    n = col_idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(65 + rem))
    return "".join(reversed(letters))


def _clean_xml_text(text: str) -> str:
    """移除 XML 1.0 不允許的控制字元並執行 XML 跳脫。"""
    cleaned = _XML_ILLEGAL_CTRL_RE.sub("", text)
    return xml_escape(cleaned, {'"': "&quot;"})


def _build_xlsx_styles_xml() -> str:
    """建立含標題粗體灰底與超連結樣式的 xl/styles.xml。"""
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="3">'
        '<font><sz val="11"/><name val="Microsoft JhengHei"/></font>'
        '<font><b/><sz val="11"/><name val="Microsoft JhengHei"/></font>'
        '<font><u/><sz val="11"/><color rgb="FF0563C1"/><name val="Microsoft JhengHei"/></font>'
        "</fonts>"
        '<fills count="3">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FFE2E8F0"/></patternFill></fill>'
        "</fills>"
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="3">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>'
        '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
        "</cellXfs>"
        "</styleSheet>"
    )


def _sanitize_sheet_name(raw_name: Any, fallback_idx: int, used_lower: set[str]) -> str:
    """過濾 Excel 工作表非法字元（\\ / ? * [ ] : 與控制字元）、截斷至 <= 31 字元並確保不重名。"""
    text = "" if raw_name is None else str(raw_name)
    cleaned = _SHEET_NAME_INVALID_RE.sub("", text).strip().strip("'")
    cleaned = cleaned[:_MAX_EXCEL_SHEET_NAME_LEN].rstrip("'")
    if not cleaned:
        cleaned = f"Sheet{fallback_idx}"

    candidate = cleaned
    suffix_num = 2
    while candidate.lower() in used_lower:
        suffix = f"_{suffix_num}"
        max_base = _MAX_EXCEL_SHEET_NAME_LEN - len(suffix)
        base = cleaned[:max_base].rstrip("'") or "Sheet"
        candidate = f"{base[:max_base]}{suffix}"
        suffix_num += 1

    used_lower.add(candidate.lower())
    return candidate


def _build_worksheet_xml(
    headers: Sequence[str],
    col_widths: Sequence[int | float],
    numeric_cols: set[int] | frozenset[int] | Sequence[int],
    hyperlink_cols: set[int] | frozenset[int] | Sequence[int],
    rows: Sequence[Sequence[Any]],
    *,
    freeze_header: bool = True,
    outline_levels: Sequence[int] | None = None,
) -> tuple[str, str]:
    """組裝單一工作表的 sheet.xml 與 sheet.xml.rels XML 字串。"""
    numeric_col_set = set(numeric_cols)
    hyperlink_col_set = set(hyperlink_cols)

    effective_widths = list(col_widths) if col_widths else [18] * len(headers)
    cols_section = ""
    if effective_widths:
        cols_xml = "".join(
            f'<col min="{idx}" max="{idx}" width="{width}" customWidth="1"/>'
            for idx, width in enumerate(effective_widths, start=1)
        )
        cols_section = f"<cols>{cols_xml}</cols>"

    rows_xml: list[str] = []
    hyperlinks: list[tuple[str, str, str]] = []  # (cell_ref, rel_id, url)

    # 第 1 列：標題列（套用粗體＋淺灰底樣式 s="1"）
    header_cells = "".join(
        f'<c r="{_col_letter(c_idx)}1" t="inlineStr" s="1">'
        f"<is><t>{_clean_xml_text(_sanitize_spreadsheet_cell(title))}</t></is></c>"
        for c_idx, title in enumerate(headers, start=1)
    )
    rows_xml.append(f'<row r="1">{header_cells}</row>')

    for data_idx, raw_row in enumerate(rows):
        row_idx = data_idx + 2
        cells_xml: list[str] = []
        for col_idx, val in enumerate(raw_row):
            cell_ref = f"{_col_letter(col_idx + 1)}{row_idx}"
            if (
                col_idx in numeric_col_set
                and isinstance(val, (int, float))
                and not isinstance(val, bool)
                and math.isfinite(val)
            ):
                cells_xml.append(f'<c r="{cell_ref}" t="n"><v>{val}</v></c>')
                continue

            raw_str = "" if val is None else str(val)
            is_valid_http = col_idx in hyperlink_col_set and raw_str.startswith(
                ("http://", "https://")
            )
            style_attr = ""
            if is_valid_http:
                rel_id = f"rId{len(hyperlinks) + 1}"
                hyperlinks.append((cell_ref, rel_id, raw_str))
                style_attr = ' s="2"'

            safe_text = _clean_xml_text(_sanitize_spreadsheet_cell(val))
            cells_xml.append(
                f'<c r="{cell_ref}" t="inlineStr"{style_attr}>'
                f'<is><t xml:space="preserve">{safe_text}</t></is></c>'
            )

        outline_attr = ""
        if outline_levels is not None and data_idx < len(outline_levels):
            lvl = outline_levels[data_idx]
            if isinstance(lvl, int) and not isinstance(lvl, bool) and lvl > 0:
                outline_attr = f' outlineLevel="{min(lvl, 7)}"'

        rows_xml.append(f'<row r="{row_idx}"{outline_attr}>{"".join(cells_xml)}</row>')

    hyperlinks_xml = ""
    if hyperlinks:
        hl_items = "".join(
            f'<hyperlink ref="{ref}" r:id="{rid}"/>' for ref, rid, _ in hyperlinks
        )
        hyperlinks_xml = f"<hyperlinks>{hl_items}</hyperlinks>"

    if freeze_header:
        sheet_views_xml = (
            "<sheetViews>"
            '<sheetView workbookViewId="0">'
            '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
            "</sheetView>"
            "</sheetViews>"
        )
    else:
        sheet_views_xml = '<sheetViews><sheetView workbookViewId="0"/></sheetViews>'

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"{sheet_views_xml}"
        f"{cols_section}"
        f'<sheetData>{"".join(rows_xml)}</sheetData>'
        f"{hyperlinks_xml}"
        "</worksheet>"
    )

    rels_items = "".join(
        f'<Relationship Id="{rid}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
        f'Target="{_clean_xml_text(url)}" TargetMode="External"/>'
        for _, rid, url in hyperlinks
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{rels_items}"
        "</Relationships>"
    )

    return sheet_xml, rels_xml


def _build_workbook_xlsx(sheets: list[dict[str, Any]]) -> bytes:
    """動態將單一或多個工作表規格封裝為標準 OpenXML .xlsx 位元組。"""
    if not sheets:
        raise ValueError("至少需要提供一個工作表")

    used_names_lower: set[str] = set()
    resolved_names: list[str] = []
    rendered_sheets: list[tuple[str, str]] = []

    for idx, sheet in enumerate(sheets, start=1):
        safe_name = _sanitize_sheet_name(sheet.get("name"), idx, used_names_lower)
        resolved_names.append(safe_name)

        headers = sheet.get("headers") or ()
        col_widths = sheet.get("col_widths") or ()
        numeric_cols = sheet.get("numeric_cols") or ()
        hyperlink_cols = sheet.get("hyperlink_cols") or ()
        rows = sheet.get("rows") or ()
        freeze_header = bool(sheet.get("freeze_header", True))
        outline_levels = sheet.get("outline_levels")

        sheet_xml, rels_xml = _build_worksheet_xml(
            headers=headers,
            col_widths=col_widths,
            numeric_cols=numeric_cols,
            hyperlink_cols=hyperlink_cols,
            rows=rows,
            freeze_header=freeze_header,
            outline_levels=outline_levels,
        )
        rendered_sheets.append((sheet_xml, rels_xml))

    sheet_overrides = "".join(
        f'<Override PartName="/xl/worksheets/sheet{idx}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for idx in range(1, len(rendered_sheets) + 1)
    )
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        f"{sheet_overrides}"
        '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        "</Types>"
    )

    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        "</Relationships>"
    )

    sheet_entries = "".join(
        f'<sheet name="{_clean_xml_text(name)}" sheetId="{idx}" r:id="rId{idx}"/>'
        for idx, name in enumerate(resolved_names, start=1)
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{sheet_entries}</sheets>"
        "</workbook>"
    )

    workbook_sheet_rels = "".join(
        f'<Relationship Id="rId{idx}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{idx}.xml"/>'
        for idx in range(1, len(rendered_sheets) + 1)
    )
    styles_rel_id = f"rId{len(rendered_sheets) + 1}"
    workbook_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{workbook_sheet_rels}"
        f'<Relationship Id="{styles_rel_id}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
        "</Relationships>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml.encode("utf-8"))
        zf.writestr("_rels/.rels", root_rels_xml.encode("utf-8"))
        zf.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels_xml.encode("utf-8"))
        zf.writestr("xl/styles.xml", _build_xlsx_styles_xml().encode("utf-8"))
        for idx, (sheet_xml, rels_xml) in enumerate(rendered_sheets, start=1):
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", sheet_xml.encode("utf-8"))
            rels_bytes = rels_xml.encode("utf-8")
            zf.writestr(f"xl/worksheets/_rels/sheet{idx}.xml.rels", rels_bytes)
            zf.writestr(f"xl/_rels/sheet{idx}.xml.rels", rels_bytes)

    return buf.getvalue()


def render_xlsx(payload: dict[str, Any]) -> bytes:
    """僅使用 Python 內建標準庫將貼文資料渲染為標準 .xlsx 位元組。"""
    default_username = payload.get("username") or ""
    rows: list[list[Any]] = []
    for post in payload.get("posts") or []:
        cat = post.get("category", "threads")
        cat_label = post.get("category_label") or CATEGORY_LABELS.get(cat, cat)
        media_joined = "\n".join(post.get("media_urls") or [])
        rows.append(
            [
                cat_label,
                post.get("username") or default_username,
                post.get("published_at") or "",
                post.get("text") or "",
                post.get("like_count"),
                post.get("reply_count"),
                post.get("repost_count"),
                post.get("url") or "",
                post.get("reply_to_url") or "",
                post.get("quoted_post_url") or "",
                media_joined,
            ]
        )

    return _build_workbook_xlsx(
        [
            {
                "name": "Threads 貼文",
                "headers": _SPREADSHEET_HEADERS,
                "col_widths": _XLSX_COL_WIDTHS,
                "numeric_cols": _XLSX_NUMERIC_COLS,
                "hyperlink_cols": _XLSX_HYPERLINK_COLS,
                "rows": rows,
            }
        ]
    )


def save_all_formats(
    output_base: Path,
    username: str,
    collected: dict[str, dict[str, Any]],
) -> dict[str, Path]:
    """原子寫入 .json、.md 與 .html 三種格式，並回傳對應路徑。"""
    output_base.parent.mkdir(parents=True, exist_ok=True)
    payload = build_result_payload(username, collected)
    # 避免帳號含句點（如 rise.nishino）時，stem.with_suffix(".json") 誤將 .nishino 視為副檔名覆寫
    if output_base.suffix.lower() in {".json", ".md", ".html"}:
        base_str = str(output_base.with_suffix(""))
    else:
        base_str = str(output_base)
    json_path = Path(f"{base_str}.json")
    md_path = Path(f"{base_str}.md")
    html_path = Path(f"{base_str}.html")

    _atomic_write_text(json_path, json.dumps(payload, ensure_ascii=False, indent=2))
    _atomic_write_text(md_path, render_markdown(payload))
    _atomic_write_text(html_path, render_html(payload))

    return {"json": json_path, "md": md_path, "html": html_path}


def account_json_path(username: str) -> Path:
    """取得指定帳號快取 JSON 檔案路徑（經帳號安全驗證）。"""
    safe_user = validate_username(username)
    return config.DATA_DIR / safe_user / f"threads_{safe_user}.json"


def _resolve_existing_account_json(username: str) -> Path | None:
    """尋找帳號快取 JSON；若無標準檔名則相容舊版截斷檔名（如 threads_rise.json）。"""
    safe_user = validate_username(username)
    preferred = config.DATA_DIR / safe_user / f"threads_{safe_user}.json"
    if preferred.is_file():
        return preferred
    account_dir = config.DATA_DIR / safe_user
    if account_dir.is_dir():
        candidates = sorted(account_dir.glob("threads_*.json"))
        if candidates:
            return candidates[0]
    return None


def list_cached_accounts() -> list[dict[str, Any]]:
    """掃描 收藏資料/*/threads_*.json 並依 scraped_at 降序回傳帳號摘要清單。"""
    data_dir = config.DATA_DIR
    if not data_dir.is_dir():
        return []

    accounts: list[dict[str, Any]] = []
    for account_dir in data_dir.iterdir():
        if not account_dir.is_dir():
            continue
        json_files = sorted(account_dir.glob("threads_*.json"))
        if not json_files:
            continue
        preferred = account_dir / f"threads_{account_dir.name}.json"
        target_json = preferred if preferred.is_file() else json_files[0]
        try:
            data = json.loads(target_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        posts = data.get("posts") or []
        ts_list = [
            int(p["timestamp"])
            for p in posts
            if isinstance(p.get("timestamp"), (int, float))
        ]
        latest_date = (
            datetime.fromtimestamp(max(ts_list), tz=TAIPEI_TZ).strftime("%Y-%m-%d")
            if ts_list
            else ""
        )
        oldest_date = (
            datetime.fromtimestamp(min(ts_list), tz=TAIPEI_TZ).strftime("%Y-%m-%d")
            if ts_list
            else ""
        )
        cat_counts = data.get("category_counts") or {}
        categories = [
            c for c in ("threads", "replies", "media", "reposts") if cat_counts.get(c, 0) > 0
        ] or ["threads"]
        accounts.append(
            {
                "username": str(data.get("username") or account_dir.name).lower(),
                "scraped_at": data.get("scraped_at") or "",
                "total_posts": data.get("total_posts", len(posts)),
                "category_counts": cat_counts,
                "latest_date": latest_date,
                "oldest_date": oldest_date,
                "categories": categories,
            }
        )

    accounts.sort(key=lambda item: item.get("scraped_at") or "", reverse=True)
    return accounts


def load_account_payload(username: str) -> dict[str, Any]:
    """讀取指定帳號的完整快取 JSON 資料，不存在時拋出 FileNotFoundError。"""
    json_path = _resolve_existing_account_json(username)
    if json_path is None:
        raise FileNotFoundError(f"找不到帳號 @{username.lstrip('@').strip().lower()} 的快取資料")
    return json.loads(json_path.read_text(encoding="utf-8"))


def delete_account_cache(username: str) -> None:
    """刪除指定帳號的快取目錄，不存在時拋出 FileNotFoundError。"""
    safe_user = validate_username(username)
    target_dir = config.DATA_DIR / safe_user
    if not target_dir.resolve().is_relative_to(config.DATA_DIR.resolve()):
        raise ValueError("帳號名稱包含不安全的路徑結構")
    if not target_dir.exists():
        raise FileNotFoundError(f"找不到帳號 @{safe_user} 的快取資料")
    shutil.rmtree(target_dir)


def _format_source_display(source_type: str, source_id: str) -> tuple[str, str]:
    """回傳 (來源類型中文名稱, 格式化識別字串)。"""
    type_label = _SOURCE_TYPE_LABELS.get(source_type, source_type or "未知來源")
    if source_type == "account" and source_id and not source_id.startswith("@"):
        return type_label, f"@{source_id}"
    return type_label, source_id


def render_analytics_xlsx(
    stats: dict[str, Any],
    llm_report_markdown: str | None = None,
) -> bytes:
    """將統計數據與選填 AI 報告匯出為 4~5 個工作表的標準 .xlsx 檔案。"""
    source_type = str(stats.get("source_type") or "")
    source_id = str(stats.get("source_id") or "")
    type_label, display_id = _format_source_display(source_type, source_id)

    overview = stats.get("overview") or {}
    cc = stats.get("content_comparison") or {}
    text_only = cc.get("text_only") or {}
    with_media = cc.get("with_media") or {}
    single_post = cc.get("single_post") or {}
    thread_chain = cc.get("thread_chain") or {}

    overview_rows: list[list[Any]] = [
        ["來源資訊", "資料來源類型", type_label, ""],
        ["來源資訊", "資料來源識別", display_id, ""],
        ["核心總覽", "總貼文數", overview.get("total_posts", 0), ""],
        ["核心總覽", "總愛心數", overview.get("total_likes", 0), ""],
        ["核心總覽", "總留言數", overview.get("total_replies", 0), ""],
        ["核心總覽", "總轉發數", overview.get("total_reposts", 0), ""],
        ["核心總覽", "平均互動分", overview.get("avg_engagement", 0.0), ""],
        ["核心總覽", "互動分中位數", overview.get("median_engagement", 0.0), ""],
        [
            "媒體特徵對比",
            "純文字貼文",
            text_only.get("count", 0),
            text_only.get("avg_engagement", 0.0),
        ],
        [
            "媒體特徵對比",
            "含圖影媒體",
            with_media.get("count", 0),
            with_media.get("avg_engagement", 0.0),
        ],
        [
            "串文結構對比",
            "單篇獨立貼文",
            single_post.get("count", 0),
            single_post.get("avg_engagement", 0.0),
        ],
        [
            "串文結構對比",
            "長串文（多段合併）",
            thread_chain.get("count", 0),
            thread_chain.get("avg_engagement", 0.0),
        ],
    ]
    for bucket in stats.get("word_length_buckets") or []:
        overview_rows.append(
            [
                "篇幅字數分桶",
                bucket.get("label") or "",
                bucket.get("count", 0),
                bucket.get("avg_engagement", 0.0),
            ]
        )
    for cat in stats.get("category_breakdown") or []:
        overview_rows.append(
            [
                "分類佔比",
                cat.get("label") or cat.get("category") or "",
                cat.get("count", 0),
                "",
            ]
        )

    top_post_rows: list[list[Any]] = []
    for rank, post in enumerate(stats.get("top_posts") or [], start=1):
        top_post_rows.append(
            [
                rank,
                post.get("username") or "",
                post.get("engagement_score", 0),
                post.get("likes", 0),
                post.get("replies", 0),
                post.get("reposts", 0),
                post.get("text_preview") or "",
                post.get("url") or "",
            ]
        )

    heatmap_count = stats.get("heatmap_7x24") or []
    heatmap_avg = stats.get("heatmap_avg_7x24") or []
    heatmap_headers = ("星期 / 指標", *(f"{h:02d}:00" for h in range(24)))
    heatmap_rows: list[list[Any]] = []
    for d_idx, day_name in enumerate(_WEEKDAY_LABELS):
        row_counts = (
            list(heatmap_count[d_idx])[:24]
            if d_idx < len(heatmap_count) and isinstance(heatmap_count[d_idx], list)
            else [0] * 24
        )
        if len(row_counts) < 24:
            row_counts.extend([0] * (24 - len(row_counts)))
        heatmap_rows.append([f"{day_name}（發文篇數）", *row_counts])

    for d_idx, day_name in enumerate(_WEEKDAY_LABELS):
        row_avgs = (
            list(heatmap_avg[d_idx])[:24]
            if d_idx < len(heatmap_avg) and isinstance(heatmap_avg[d_idx], list)
            else [0.0] * 24
        )
        if len(row_avgs) < 24:
            row_avgs.extend([0.0] * (24 - len(row_avgs)))
        heatmap_rows.append([f"{day_name}（平均互動）", *row_avgs])

    keyword_rows: list[list[Any]] = []
    for rank, kw in enumerate(stats.get("top_keywords") or [], start=1):
        keyword_rows.append(
            [
                rank,
                kw.get("word") or "",
                kw.get("count", 0),
                kw.get("avg_engagement", 0.0),
            ]
        )

    sheets: list[dict[str, Any]] = [
        {
            "name": "統計總覽與特徵對比",
            "headers": ("分類", "指標項目", "數值 / 篇數", "平均互動分"),
            "col_widths": (18, 26, 18, 16),
            "numeric_cols": {2, 3},
            "hyperlink_cols": set(),
            "rows": overview_rows,
        },
        {
            "name": "爆文排行榜Top10",
            "headers": (
                "排名",
                "作者",
                "互動總分",
                "愛心數",
                "留言數",
                "轉發數",
                "貼文摘要",
                "貼文連結",
            ),
            "col_widths": (8, 18, 12, 10, 10, 10, 52, 38),
            "numeric_cols": {0, 2, 3, 4, 5},
            "hyperlink_cols": {7},
            "rows": top_post_rows,
        },
        {
            "name": "時段分布(7x24)",
            "headers": heatmap_headers,
            "col_widths": (20, *([8] * 24)),
            "numeric_cols": set(range(1, 25)),
            "hyperlink_cols": set(),
            "rows": heatmap_rows,
        },
        {
            "name": "高頻詞彙Top20",
            "headers": ("排名", "關鍵詞彙", "出現次數", "平均互動分"),
            "col_widths": (8, 26, 12, 14),
            "numeric_cols": {0, 2, 3},
            "hyperlink_cols": set(),
            "rows": keyword_rows,
        },
    ]

    cleaned_llm = (llm_report_markdown or "").strip()
    if cleaned_llm:
        ai_rows = [
            [line_idx, line]
            for line_idx, line in enumerate(cleaned_llm.splitlines(), start=1)
        ]
        sheets.append(
            {
                "name": "AI洞察報告",
                "headers": ("行號", "AI 洞察分析內容"),
                "col_widths": (10, 92),
                "numeric_cols": {0},
                "hyperlink_cols": set(),
                "rows": ai_rows,
            }
        )

    return _build_workbook_xlsx(sheets)


def _md_cell(val: Any) -> str:
    """清理 Markdown 表格儲存格文字，跳脫直線符號與換行。"""
    text = "" if val is None else str(val)
    return " ".join(text.split()).replace("|", "\\|")


def render_analytics_md(
    stats: dict[str, Any],
    llm_report_markdown: str | None = None,
) -> str:
    """將統計數據與選填 AI 洞察報告輸出為結構化 Markdown 報表。"""
    source_type = str(stats.get("source_type") or "")
    source_id = str(stats.get("source_id") or "")
    type_label, display_id = _format_source_display(source_type, source_id)
    exported_at = datetime.now(tz=TAIPEI_TZ).isoformat()

    overview = stats.get("overview") or {}
    cc = stats.get("content_comparison") or {}
    text_only = cc.get("text_only") or {}
    with_media = cc.get("with_media") or {}
    single_post = cc.get("single_post") or {}
    thread_chain = cc.get("thread_chain") or {}

    lines: list[str] = [
        f"# Threads 數據統計與洞察報告：{display_id}",
        "",
        f"- **資料來源類型**：{type_label} (`{source_type}`)",
        f"- **資料來源識別**：{display_id}",
        f"- **報表產出時間**：{exported_at}",
        "",
        "---",
        "",
        "## 一、核心互動總覽",
        "",
        "| 指標項目 | 數值 |",
        "| :--- | ---: |",
        f"| 總貼文數 | {overview.get('total_posts', 0)} |",
        f"| 總愛心數 | {overview.get('total_likes', 0)} |",
        f"| 總留言數 | {overview.get('total_replies', 0)} |",
        f"| 總轉發數 | {overview.get('total_reposts', 0)} |",
        f"| 平均互動分 | {overview.get('avg_engagement', 0.0)} |",
        f"| 互動分中位數 | {overview.get('median_engagement', 0.0)} |",
        "",
        "## 二、內容特徵與篇幅對比",
        "",
        "| 對比維度 | 項目 | 篇數 | 平均互動分 |",
        "| :--- | :--- | ---: | ---: |",
        f"| 媒體型態 | 純文字貼文 | {text_only.get('count', 0)} | {text_only.get('avg_engagement', 0.0)} |",
        f"| 媒體型態 | 含圖影媒體 | {with_media.get('count', 0)} | {with_media.get('avg_engagement', 0.0)} |",
        f"| 串文結構 | 單篇獨立貼文 | {single_post.get('count', 0)} | {single_post.get('avg_engagement', 0.0)} |",
        f"| 串文結構 | 長串文（多段合併） | {thread_chain.get('count', 0)} | {thread_chain.get('avg_engagement', 0.0)} |",
    ]

    for bucket in stats.get("word_length_buckets") or []:
        lines.append(
            f"| 篇幅分桶 | {_md_cell(bucket.get('label'))} | "
            f"{bucket.get('count', 0)} | {bucket.get('avg_engagement', 0.0)} |"
        )
    lines.append("")

    categories = stats.get("category_breakdown") or []
    if categories:
        lines.extend(
            [
                "### 分類佔比",
                "",
                "| 分類 | 篇數 |",
                "| :--- | ---: |",
            ]
        )
        for cat in categories:
            lines.append(
                f"| {_md_cell(cat.get('label') or cat.get('category'))} | {cat.get('count', 0)} |"
            )
        lines.append("")

    lines.extend(["## 三、爆文排行榜 Top 10", ""])
    top_posts = stats.get("top_posts") or []
    if not top_posts:
        lines.extend(["*(暫無貼文資料)*", ""])
    else:
        lines.extend(
            [
                "| 排名 | 作者 | 互動總分 | 愛心 | 留言 | 轉發 | 內容摘要 | 連結 |",
                "| ---: | :--- | ---: | ---: | ---: | ---: | :--- | :--- |",
            ]
        )
        for rank, post in enumerate(top_posts, start=1):
            url = str(post.get("url") or "").strip()
            link_md = f"[查看]({url})" if url.startswith(("http://", "https://")) else "-"
            author = _md_cell(post.get("username") or "-")
            preview = _md_cell(post.get("text_preview") or "(無文字內容)")
            lines.append(
                f"| {rank} | @{author} | {post.get('engagement_score', 0)} | "
                f"{post.get('likes', 0)} | {post.get('replies', 0)} | {post.get('reposts', 0)} | "
                f"{preview} | {link_md} |"
            )
        lines.append("")

    lines.extend(["## 四、高頻詞彙 Top 20", ""])
    top_keywords = stats.get("top_keywords") or []
    if not top_keywords:
        lines.extend(["*(暫無高頻詞彙資料)*", ""])
    else:
        lines.extend(
            [
                "| 排名 | 詞彙 | 出現次數 | 平均互動分 |",
                "| ---: | :--- | ---: | ---: |",
            ]
        )
        for rank, kw in enumerate(top_keywords, start=1):
            lines.append(
                f"| {rank} | {_md_cell(kw.get('word'))} | "
                f"{kw.get('count', 0)} | {kw.get('avg_engagement', 0.0)} |"
            )
        lines.append("")

    cleaned_llm = (llm_report_markdown or "").strip()
    if cleaned_llm:
        lines.extend(
            [
                "---",
                "",
                "## 五、AI 洞察分析報告",
                "",
                cleaned_llm,
                "",
            ]
        )

    return "\n".join(lines)


def _load_embedded_charts_js() -> str:
    """讀取本機 static/js/charts.js 供離線 HTML 洞察報告單檔內嵌。"""
    charts_path = config.RESOURCE_DIR / "static" / "js" / "charts.js"
    try:
        return charts_path.read_text(encoding="utf-8").replace("</", "<\\/")
    except OSError:
        return "window.ThreadsCharts = window.ThreadsCharts || {};"


def _safe_script_json(obj: Any) -> str:
    """將物件序列化為安全內嵌於 HTML <script> 的 JSON，跳脫 </、<、> 與行分隔字元。"""
    return (
        json.dumps(obj, ensure_ascii=False)
        .replace("</", "<\\/")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_analytics_html(
    stats: dict[str, Any],
    llm_report_markdown: str | None = None,
) -> str:
    """輸出含互動圖表與純 DOM 白名單 AI 報告的單檔離線 HTML 洞察報表（零外部 CDN、零動態 HTML 注入）。"""
    source_type = str(stats.get("source_type") or "")
    source_id = str(stats.get("source_id") or "")
    type_label, display_id = _format_source_display(source_type, source_id)
    safe_title_id = html.escape(display_id)
    safe_type_label = html.escape(type_label)
    exported_at = html.escape(datetime.now(tz=TAIPEI_TZ).strftime("%Y-%m-%d %H:%M:%S (UTC+8)"))

    stats_json = _safe_script_json(stats)
    llm_json = _safe_script_json((llm_report_markdown or "").strip())
    charts_js = _load_embedded_charts_js()

    return f"""<!DOCTYPE html>
<html lang="zh-Hant-TW">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_title_id} - Threads 數據視覺化與洞察報告</title>
  <style>
    :root {{
      --bg: #f1f5f9;
      --card: #ffffff;
      --border: #e2e8f0;
      --text: #0f172a;
      --muted: #64748b;
      --accent: #2563eb;
      --accent-soft: #eff6ff;
      --radius: 12px;
      --shadow: 0 1px 3px rgba(15, 23, 42, 0.06);
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft JhengHei", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.6;
    }}
    .container {{ max-width: 1120px; margin: 0 auto; padding: 24px 16px 56px; }}
    .report-header {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 20px 24px;
      box-shadow: var(--shadow);
      margin-bottom: 16px;
    }}
    .report-header h1 {{ margin: 0 0 6px; font-size: 22px; }}
    .report-meta {{ display: flex; flex-wrap: wrap; gap: 16px; font-size: 13px; color: var(--muted); }}
    .kpi-grid {{
      display: grid;
      grid-template-columns: repeat(6, minmax(0, 1fr));
      gap: 10px;
      margin-bottom: 16px;
    }}
    .kpi-card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 12px 14px;
      box-shadow: var(--shadow);
    }}
    .kpi-card .k-label {{ font-size: 12px; color: var(--muted); }}
    .kpi-card .k-val {{ font-size: 20px; font-weight: 700; margin-top: 2px; font-variant-numeric: tabular-nums; }}
    .chart-grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; margin-bottom: 16px; }}
    .chart-card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 16px 18px;
      box-shadow: var(--shadow);
      min-width: 0;
    }}
    .chart-card-full {{ grid-column: 1 / -1; }}
    .chart-card-head {{ display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }}
    .chart-card-title {{ margin: 0; font-size: 15px; font-weight: 700; }}
    .chart-card-sub {{ font-size: 12px; color: var(--muted); }}
    .empty-state {{ text-align: center; padding: 24px 14px; color: var(--muted); background: #f8fafc; border: 1px dashed var(--border); border-radius: 10px; font-size: 13px; }}
    .btn {{ display: inline-flex; align-items: center; justify-content: center; padding: 6px 12px; border: 1px solid var(--border); border-radius: 8px; background: #fff; color: var(--text); font-size: 12px; font-weight: 600; cursor: pointer; }}
    .btn-primary {{ background: var(--accent); border-color: var(--accent); color: #fff; }}
    .bar-list {{ display: flex; flex-direction: column; gap: 10px; }}
    .bar-row {{ display: flex; flex-direction: column; gap: 4px; }}
    .bar-meta {{ display: flex; justify-content: space-between; align-items: baseline; gap: 8px; font-size: 13px; }}
    .bar-title-wrap {{ display: flex; align-items: baseline; gap: 6px; min-width: 0; flex-wrap: wrap; }}
    .bar-label {{ font-weight: 600; color: var(--text); word-break: break-word; }}
    .bar-sub {{ font-size: 12px; color: var(--muted); }}
    .bar-val {{ font-weight: 700; color: var(--accent); white-space: nowrap; font-variant-numeric: tabular-nums; }}
    .bar-track {{ height: 9px; background: #e2e8f0; border-radius: 999px; overflow: hidden; }}
    .bar-fill {{ height: 100%; width: 0%; background: var(--accent); border-radius: 999px; }}
    .canvas-chart-wrap {{ position: relative; width: 100%; min-height: 160px; }}
    .chart-canvas {{ display: block; width: 100%; }}
    .chart-tooltip {{ position: absolute; pointer-events: none; background: rgba(15, 23, 42, 0.92); color: #f8fafc; padding: 6px 10px; border-radius: 8px; font-size: 12px; line-height: 1.45; z-index: 20; white-space: nowrap; }}
    .chart-tooltip-title {{ font-weight: 700; color: #93c5fd; margin-bottom: 1px; }}
    .chart-tooltip-val {{ font-weight: 600; font-variant-numeric: tabular-nums; }}
    .chart-tooltip-hint {{ font-size: 11px; color: #cbd5e1; margin-top: 2px; }}
    .donut-wrap {{ display: flex; align-items: center; justify-content: center; flex-wrap: wrap; gap: 18px; }}
    .donut-svg {{ width: 176px; height: 176px; flex-shrink: 0; }}
    .donut-legend {{ flex: 1 1 180px; display: flex; flex-direction: column; gap: 7px; min-width: 0; }}
    .donut-legend-item {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; font-size: 13px; padding: 4px 8px; border-radius: 7px; background: #f8fafc; }}
    .donut-legend-left {{ display: flex; align-items: center; gap: 8px; min-width: 0; }}
    .donut-swatch {{ width: 11px; height: 11px; border-radius: 3px; flex-shrink: 0; }}
    .donut-legend-label {{ font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
    .donut-legend-val {{ color: var(--muted); font-variant-numeric: tabular-nums; white-space: nowrap; }}
    .heatmap-wrap {{ display: flex; flex-direction: column; gap: 10px; }}
    .heatmap-controls {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; }}
    .heatmap-hint {{ font-size: 12px; color: var(--muted); }}
    .heatmap-mode-group {{ display: inline-flex; gap: 6px; }}
    .heatmap-scroll {{ overflow-x: auto; padding-bottom: 4px; }}
    .heatmap-grid {{ display: grid; grid-template-columns: 46px repeat(24, minmax(20px, 1fr)); gap: 3px; min-width: 560px; align-items: center; }}
    .heatmap-corner, .heatmap-hour {{ font-size: 11px; color: var(--muted); text-align: center; font-variant-numeric: tabular-nums; }}
    .heatmap-day {{ font-size: 12px; font-weight: 600; color: var(--muted); padding-right: 6px; text-align: right; white-space: nowrap; }}
    .heatmap-cell {{ height: 22px; border-radius: 4px; background: #f1f5f9; border: 1px solid rgba(226, 232, 240, 0.8); }}
    .top-list {{ display: flex; flex-direction: column; gap: 10px; }}
    .top-item {{ border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; background: #f8fafc; }}
    .top-item-head {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; font-size: 13px; color: var(--muted); margin-bottom: 6px; }}
    .top-item-head a {{ color: var(--accent); text-decoration: none; font-weight: 600; }}
    .top-item-head a:hover {{ text-decoration: underline; }}
    .top-rank {{ display: inline-block; padding: 2px 8px; border-radius: 6px; background: var(--accent-soft); color: var(--accent); font-weight: 700; font-size: 12px; margin-right: 6px; }}
    .top-text {{ font-size: 14px; color: var(--text); word-break: break-word; margin-bottom: 6px; }}
    .top-metrics {{ display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; color: var(--muted); }}
    .md-body h2, .md-body h3, .md-body h4 {{ margin: 16px 0 8px; color: var(--text); }}
    .md-body p {{ margin: 8px 0; }}
    .md-body ul, .md-body ol {{ margin: 8px 0; padding-left: 22px; }}
    .md-body blockquote {{ margin: 10px 0; padding: 8px 14px; border-left: 4px solid var(--accent); background: #f8fafc; color: var(--muted); }}
    .md-body pre {{ background: #0f172a; color: #f8fafc; padding: 12px; border-radius: 8px; overflow-x: auto; font-size: 13px; }}
    .md-body code {{ background: #f1f5f9; padding: 1px 5px; border-radius: 4px; font-size: 0.92em; }}
    .md-body pre code {{ background: transparent; padding: 0; }}
    .md-body table {{ width: 100%; border-collapse: collapse; margin: 10px 0; font-size: 13px; }}
    .md-body th, .md-body td {{ border: 1px solid var(--border); padding: 7px 10px; text-align: left; }}
    .md-body th {{ background: #f8fafc; font-weight: 700; }}
    .md-body a {{ color: var(--accent); text-decoration: none; }}
    .md-body a:hover {{ text-decoration: underline; }}
    .hidden {{ display: none !important; }}
    @media (max-width: 900px) {{
      .chart-grid {{ grid-template-columns: 1fr; }}
      .kpi-grid {{ grid-template-columns: repeat(3, minmax(0, 1fr)); }}
    }}
    @media (max-width: 560px) {{
      .kpi-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
    }}
  </style>
</head>
<body>
  <div class="container">
    <header class="report-header">
      <h1>Threads 數據視覺化與洞察報告：{safe_title_id}</h1>
      <div class="report-meta">
        <span>來源類型：{safe_type_label}</span>
        <span>產出時間：{exported_at}</span>
        <span>離線安全模式（零外部依賴）</span>
      </div>
    </header>

    <section id="kpi-container" class="kpi-grid" aria-label="核心統計指標"></section>

    <div class="chart-grid">
      <section class="chart-card">
        <div class="chart-card-head">
          <h2 class="chart-card-title">時間發文與互動趨勢</h2>
          <span class="chart-card-sub">依台灣時區日期統計</span>
        </div>
        <div id="chart-timeline"></div>
      </section>

      <section class="chart-card">
        <div class="chart-card-head">
          <h2 class="chart-card-title">字數 vs 互動分布散點圖</h2>
          <span class="chart-card-sub">點擊資料點可開啟原貼文</span>
        </div>
        <div id="chart-scatter"></div>
      </section>

      <section class="chart-card chart-card-full">
        <div class="chart-card-head">
          <h2 class="chart-card-title">24×7 發佈時段熱力矩陣</h2>
          <span class="chart-card-sub">支援切換發文篇數與平均互動分</span>
        </div>
        <div id="chart-heatmap"></div>
      </section>

      <section class="chart-card">
        <div class="chart-card-head">
          <h2 class="chart-card-title">分類佔比分布</h2>
          <span class="chart-card-sub">各貼文分類數量比例</span>
        </div>
        <div id="chart-donut"></div>
      </section>

      <section class="chart-card">
        <div class="chart-card-head">
          <h2 class="chart-card-title">內容特徵與篇幅平均互動對比</h2>
          <span class="chart-card-sub">比較媒體、串文結構與字數區間</span>
        </div>
        <div id="chart-comparison"></div>
      </section>

      <section class="chart-card chart-card-full">
        <div class="chart-card-head">
          <h2 class="chart-card-title">高頻詞彙 Top 20</h2>
          <span class="chart-card-sub">依出現次數排序並標示平均互動分</span>
        </div>
        <div id="chart-keywords"></div>
      </section>

      <section class="chart-card chart-card-full">
        <div class="chart-card-head">
          <h2 class="chart-card-title">爆文排行榜 Top 10</h2>
          <span class="chart-card-sub">互動分 = 愛心 + 留言×3 + 轉發×2</span>
        </div>
        <div id="top-posts-container"></div>
      </section>

      <section id="ai-report-card" class="chart-card chart-card-full hidden">
        <div class="chart-card-head">
          <h2 class="chart-card-title">AI 洞察分析報告</h2>
          <span class="chart-card-sub">純 DOM 白名單安全渲染</span>
        </div>
        <div id="ai-report-body" class="md-body"></div>
      </section>
    </div>
  </div>

  <script>
{charts_js}
  </script>
  <script>
    (() => {{
      "use strict";
      const STATS = {stats_json};
      const LLM_MARKDOWN = {llm_json};

      function safeHttpUrl(raw) {{
        if (typeof raw !== "string" || !raw.trim()) return null;
        try {{
          const parsed = new URL(raw.trim());
          return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
        }} catch (_) {{
          return null;
        }}
      }}

      function fmtNum(val) {{
        const n = Number(val);
        if (!Number.isFinite(n)) return "0";
        if (Number.isInteger(n)) return n.toLocaleString();
        return n.toLocaleString(undefined, {{ minimumFractionDigits: 0, maximumFractionDigits: 2 }});
      }}

      function renderKpis() {{
        const wrap = document.getElementById("kpi-container");
        if (!wrap) return;
        const ov = STATS.overview || {{}};
        const items = [
          ["總貼文數", ov.total_posts ?? 0],
          ["總愛心數", ov.total_likes ?? 0],
          ["總留言數", ov.total_replies ?? 0],
          ["總轉發數", ov.total_reposts ?? 0],
          ["平均互動分", ov.avg_engagement ?? 0],
          ["互動分中位數", ov.median_engagement ?? 0]
        ];
        const frag = document.createDocumentFragment();
        for (const [label, value] of items) {{
          const card = document.createElement("div");
          card.className = "kpi-card";
          const lblEl = document.createElement("div");
          lblEl.className = "k-label";
          lblEl.textContent = label;
          const valEl = document.createElement("div");
          valEl.className = "k-val";
          valEl.textContent = fmtNum(value);
          card.append(lblEl, valEl);
          frag.appendChild(card);
        }}
        wrap.replaceChildren(frag);
      }}

      function renderCharts() {{
        const charts = window.ThreadsCharts;
        if (!charts) return;

        charts.lineChart(document.getElementById("chart-timeline"), STATS.timeline || [], {{
          xKey: "date",
          yKey: "post_count",
          label: "每日發文數"
        }});

        charts.scatterChart(document.getElementById("chart-scatter"), STATS.scatter_points || [], {{
          xKey: "char_len",
          yKey: "engagement",
          urlKey: "url"
        }});

        charts.heatmap7x24(
          document.getElementById("chart-heatmap"),
          STATS.heatmap_7x24 || [],
          STATS.heatmap_avg_7x24 || [],
          "count"
        );

        charts.donutChart(document.getElementById("chart-donut"), STATS.category_breakdown || []);

        const cc = STATS.content_comparison || {{}};
        const compItems = [
          {{
            label: "純文字貼文",
            avg_engagement: (cc.text_only && cc.text_only.avg_engagement) || 0,
            sub: `(${{fmtNum(cc.text_only && cc.text_only.count)}} 篇)`
          }},
          {{
            label: "含圖影媒體",
            avg_engagement: (cc.with_media && cc.with_media.avg_engagement) || 0,
            sub: `(${{fmtNum(cc.with_media && cc.with_media.count)}} 篇)`
          }},
          {{
            label: "單篇獨立貼文",
            avg_engagement: (cc.single_post && cc.single_post.avg_engagement) || 0,
            sub: `(${{fmtNum(cc.single_post && cc.single_post.count)}} 篇)`
          }},
          {{
            label: "長串文（多段合併）",
            avg_engagement: (cc.thread_chain && cc.thread_chain.avg_engagement) || 0,
            sub: `(${{fmtNum(cc.thread_chain && cc.thread_chain.count)}} 篇)`
          }}
        ];
        for (const b of (STATS.word_length_buckets || [])) {{
          compItems.push({{
            label: `篇幅 ${{b.label || ""}}`,
            avg_engagement: b.avg_engagement || 0,
            sub: `(${{fmtNum(b.count)}} 篇)`
          }});
        }}
        charts.barList(document.getElementById("chart-comparison"), compItems, {{
          labelKey: "label",
          valueKey: "avg_engagement",
          subKey: "sub",
          unit: "分"
        }});

        const kwItems = (STATS.top_keywords || []).map((k) => ({{
          word: k.word || "-",
          count: k.count || 0,
          sub: `平均互動 ${{fmtNum(k.avg_engagement || 0)}}`
        }}));
        charts.barList(document.getElementById("chart-keywords"), kwItems, {{
          labelKey: "word",
          valueKey: "count",
          subKey: "sub",
          unit: "次"
        }});
      }}

      function renderTopPosts() {{
        const container = document.getElementById("top-posts-container");
        if (!container) return;
        const posts = Array.isArray(STATS.top_posts) ? STATS.top_posts : [];
        if (posts.length === 0) {{
          const empty = document.createElement("div");
          empty.className = "empty-state";
          empty.textContent = "暫無爆文排行資料。";
          container.replaceChildren(empty);
          return;
        }}
        const list = document.createElement("div");
        list.className = "top-list";
        posts.forEach((p, idx) => {{
          const item = document.createElement("article");
          item.className = "top-item";

          const head = document.createElement("div");
          head.className = "top-item-head";

          const left = document.createElement("div");
          const rankBadge = document.createElement("span");
          rankBadge.className = "top-rank";
          rankBadge.textContent = `#${{idx + 1}}`;
          left.appendChild(rankBadge);
          left.appendChild(document.createTextNode(`@${{p.username || "-"}}`));
          head.appendChild(left);

          const safeUrl = safeHttpUrl(p.url);
          if (safeUrl) {{
            const link = document.createElement("a");
            link.href = safeUrl;
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            link.textContent = "查看原貼文 ↗";
            head.appendChild(link);
          }}

          const body = document.createElement("div");
          body.className = "top-text";
          body.textContent = p.text_preview || "(無文字內容)";

          const metrics = document.createElement("div");
          metrics.className = "top-metrics";
          for (const txt of [
            `互動總分：${{fmtNum(p.engagement_score)}}`,
            `愛心：${{fmtNum(p.likes)}}`,
            `留言：${{fmtNum(p.replies)}}`,
            `轉發：${{fmtNum(p.reposts)}}`
          ]) {{
            const sp = document.createElement("span");
            sp.textContent = txt;
            metrics.appendChild(sp);
          }}

          item.append(head, body, metrics);
          list.appendChild(item);
        }});
        container.replaceChildren(list);
      }}

      function appendInlineMarkdown(parent, text) {{
        const pattern = /\\*\\*([^*]+)\\*\\*|`([^`]+)`|\\[([^\\]]+)\\]\\(([^)]+)\\)/g;
        let lastIndex = 0;
        let match;
        while ((match = pattern.exec(text)) !== null) {{
          if (match.index > lastIndex) {{
            parent.appendChild(document.createTextNode(text.slice(lastIndex, match.index)));
          }}
          if (match[1] !== undefined) {{
            const strong = document.createElement("strong");
            strong.textContent = match[1];
            parent.appendChild(strong);
          }} else if (match[2] !== undefined) {{
            const code = document.createElement("code");
            code.textContent = match[2];
            parent.appendChild(code);
          }} else if (match[3] !== undefined && match[4] !== undefined) {{
            const safeHref = safeHttpUrl(match[4]);
            if (safeHref) {{
              const a = document.createElement("a");
              a.href = safeHref;
              a.target = "_blank";
              a.rel = "noopener noreferrer";
              a.textContent = match[3];
              parent.appendChild(a);
            }} else {{
              parent.appendChild(document.createTextNode(match[0]));
            }}
          }}
          lastIndex = pattern.lastIndex;
        }}
        if (lastIndex < text.length) {{
          parent.appendChild(document.createTextNode(text.slice(lastIndex)));
        }}
      }}

      function renderSafeMarkdown(container, markdownText) {{
        const frag = document.createDocumentFragment();
        const lines = String(markdownText || "").replace(/\\r\\n/g, "\\n").split("\\n");
        let idx = 0;

        while (idx < lines.length) {{
          const rawLine = lines[idx];
          const trimmed = rawLine.trim();

          if (!trimmed) {{
            idx += 1;
            continue;
          }}

          if (trimmed.startsWith("```")) {{
            const codeLines = [];
            idx += 1;
            while (idx < lines.length && !lines[idx].trim().startsWith("```")) {{
              codeLines.push(lines[idx]);
              idx += 1;
            }}
            if (idx < lines.length) idx += 1;
            const pre = document.createElement("pre");
            const code = document.createElement("code");
            code.textContent = codeLines.join("\\n");
            pre.appendChild(code);
            frag.appendChild(pre);
            continue;
          }}

          const headingMatch = /^(#{{1,4}})\\s+(.+)$/.exec(trimmed);
          if (headingMatch) {{
            const level = Math.min(4, Math.max(2, headingMatch[1].length + 1));
            const hEl = document.createElement(`h${{level}}`);
            appendInlineMarkdown(hEl, headingMatch[2]);
            frag.appendChild(hEl);
            idx += 1;
            continue;
          }}

          if (trimmed.startsWith("|") && trimmed.endsWith("|")) {{
            const tableLines = [];
            while (idx < lines.length && lines[idx].trim().startsWith("|")) {{
              tableLines.push(lines[idx].trim());
              idx += 1;
            }}
            const parsedRows = tableLines
              .filter((l) => !/^\\|[\\s:\\-|]+\\|$/.test(l))
              .map((l) => l.replace(/^\\||\\|$/g, "").split("|").map((c) => c.trim()));
            if (parsedRows.length > 0) {{
              const table = document.createElement("table");
              const thead = document.createElement("thead");
              const trHead = document.createElement("tr");
              for (const cellText of parsedRows[0]) {{
                const th = document.createElement("th");
                appendInlineMarkdown(th, cellText);
                trHead.appendChild(th);
              }}
              thead.appendChild(trHead);
              table.appendChild(thead);
              if (parsedRows.length > 1) {{
                const tbody = document.createElement("tbody");
                for (const rowCells of parsedRows.slice(1)) {{
                  const tr = document.createElement("tr");
                  for (const cellText of rowCells) {{
                    const td = document.createElement("td");
                    appendInlineMarkdown(td, cellText);
                    tr.appendChild(td);
                  }}
                  tbody.appendChild(tr);
                }}
                table.appendChild(tbody);
              }}
              frag.appendChild(table);
            }}
            continue;
          }}

          if (/^[-*+]\\s+/.test(trimmed)) {{
            const ul = document.createElement("ul");
            while (idx < lines.length && /^[-*+]\\s+/.test(lines[idx].trim())) {{
              const li = document.createElement("li");
              appendInlineMarkdown(li, lines[idx].trim().replace(/^[-*+]\\s+/, ""));
              ul.appendChild(li);
              idx += 1;
            }}
            frag.appendChild(ul);
            continue;
          }}

          if (/^\\d+\\.\\s+/.test(trimmed)) {{
            const ol = document.createElement("ol");
            while (idx < lines.length && /^\\d+\\.\\s+/.test(lines[idx].trim())) {{
              const li = document.createElement("li");
              appendInlineMarkdown(li, lines[idx].trim().replace(/^\\d+\\.\\s+/, ""));
              ol.appendChild(li);
              idx += 1;
            }}
            frag.appendChild(ol);
            continue;
          }}

          if (trimmed.startsWith(">")) {{
            const bq = document.createElement("blockquote");
            appendInlineMarkdown(bq, trimmed.replace(/^>\\s?/, ""));
            frag.appendChild(bq);
            idx += 1;
            continue;
          }}

          const p = document.createElement("p");
          appendInlineMarkdown(p, trimmed);
          frag.appendChild(p);
          idx += 1;
        }}

        container.replaceChildren(frag);
      }}

      renderKpis();
      renderCharts();
      renderTopPosts();

      if (LLM_MARKDOWN && LLM_MARKDOWN.trim()) {{
        const card = document.getElementById("ai-report-card");
        const body = document.getElementById("ai-report-body");
        if (card && body) {{
          renderSafeMarkdown(body, LLM_MARKDOWN);
          card.classList.remove("hidden");
        }}
      }}
    }})();
  </script>
</body>
</html>
"""


def replies_json_path(post_code: str, output_base: Path | None = None) -> Path:
    """回傳指定貼文代碼的回應快取 JSON 路徑，並驗證無路徑遍歷風險。"""
    valid_code = config.validate_post_code(post_code)
    base = output_base or config.get_replies_dir()
    base_resolved = base.resolve()
    target = (base / valid_code / f"replies_{valid_code}.json").resolve()
    if not target.is_relative_to(base_resolved):
        raise ValueError("貼文代碼包含不安全的路徑結構")
    return base / valid_code / f"replies_{valid_code}.json"


def _resolve_existing_replies_json(post_code: str, output_base: Path | None = None) -> Path:
    """驗證貼文代碼並確認回應快取 JSON 檔案存在。"""
    json_path = replies_json_path(post_code, output_base=output_base)
    if not json_path.is_file():
        raise FileNotFoundError(f"找不到貼文 {post_code} 的回應快取資料")
    return json_path


def list_cached_replies(output_base: Path | None = None) -> list[dict[str, Any]]:
    """掃描本地 _replies 快取目錄並回傳所有已存單篇回應摘要清單。"""
    base = output_base or config.get_replies_dir()
    if not base.is_dir():
        return []

    items: list[dict[str, Any]] = []
    for entry in base.iterdir():
        if not entry.is_dir():
            continue
        try:
            valid_code = config.validate_post_code(entry.name)
        except ValueError:
            continue

        json_path = entry / f"replies_{valid_code}.json"
        if not json_path.is_file():
            continue
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue

        root_post = data.get("root_post") if isinstance(data.get("root_post"), dict) else {}
        replies_raw = data.get("replies") if isinstance(data.get("replies"), list) else []
        raw_text = str(root_post.get("text") or "").replace("\r", " ").replace("\n", " ").strip()
        preview = raw_text[:100] + ("..." if len(raw_text) > 100 else "")
        items.append(
            {
                "post_code": valid_code,
                "author": str(root_post.get("username") or ""),
                "post_text_preview": preview,
                "total_replies": int(data.get("total_replies") or len(replies_raw)),
                "max_depth": int(data.get("max_depth") or 1),
                "sort": str(data.get("sort") or "top"),
                "partial": bool(data.get("partial", False)),
                "scraped_at": data.get("scraped_at"),
            }
        )

    items.sort(key=lambda item: str(item.get("scraped_at") or ""), reverse=True)
    return items


def load_replies_payload(post_code: str, output_base: Path | None = None) -> dict[str, Any]:
    """讀取指定貼文代碼的完整回應 JSON 快取。"""
    json_path = _resolve_existing_replies_json(post_code, output_base=output_base)
    return json.loads(json_path.read_text(encoding="utf-8"))


def delete_replies_cache(post_code: str, output_base: Path | None = None) -> None:
    """刪除指定貼文代碼的本地回應快取資料夾。"""
    valid_code = config.validate_post_code(post_code)
    base = output_base or config.get_replies_dir()
    target_dir = (base / valid_code).resolve()
    if not target_dir.is_relative_to(base.resolve()) or target_dir == base.resolve():
        raise ValueError("貼文代碼包含不安全的路徑結構")
    if not target_dir.exists():
        raise FileNotFoundError(f"找不到貼文 {valid_code} 的回應快取資料")
    shutil.rmtree(target_dir)


def _order_replies_tree(replies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """將回應依樹狀親子關係排序：depth=1 後緊接其 depth=2 子回覆。"""
    depth1 = [r for r in replies if int(r.get("depth") or 1) == 1]
    depth2 = [r for r in replies if int(r.get("depth") or 1) >= 2]
    children_by_parent: dict[str, list[dict[str, Any]]] = {}
    used_ids: set[str] = set()

    for r in depth2:
        p_key = str(r.get("parent_code") or r.get("parent_id") or "")
        children_by_parent.setdefault(p_key, []).append(r)

    ordered: list[dict[str, Any]] = []
    for parent in depth1:
        ordered.append(parent)
        p_code = str(parent.get("code") or "")
        p_id = str(parent.get("id") or "")
        for key in (p_code, p_id):
            if key and key in children_by_parent:
                for child in children_by_parent[key]:
                    cid = str(child.get("id") or child.get("code") or "")
                    if cid not in used_ids:
                        ordered.append(child)
                        used_ids.add(cid)

    # 補入任何孤兒 depth>=2 節點，避免遺漏資料
    for r in depth2:
        cid = str(r.get("id") or r.get("code") or "")
        if cid not in used_ids:
            ordered.append(r)
            used_ids.add(cid)
    return ordered


def render_replies_md(payload: dict[str, Any]) -> str:
    """將單篇脆文回應樹渲染為縮排 Markdown 文件（> / >> 表達層級）。"""
    post_code = str(payload.get("post_code") or "")
    canonical_url = str(payload.get("canonical_url") or "")
    root_post = payload.get("root_post") if isinstance(payload.get("root_post"), dict) else {}
    author = str(root_post.get("username") or "")
    replies = [r for r in (payload.get("replies") or []) if isinstance(r, dict)]
    ordered = _order_replies_tree(replies)

    lines: list[str] = [
        f"# 單篇脆文回應深度匯出：`{post_code}`",
        "",
        f"- 原貼文作者：`@{author}`" if author else "- 原貼文作者：未知",
        f"- 原貼文連結：{canonical_url}" if canonical_url else "- 原貼文連結：-",
        f"- 擷取時間：{payload.get('scraped_at') or '-'}",
        f"- 排序方式：{payload.get('sort_applied') or payload.get('sort') or 'default'}",
        f"- 深入層級：depth {payload.get('max_depth') or 1}",
        f"- 回應總數：{len(ordered)} 則{'（部分擷取）' if payload.get('partial') else ''}",
        "",
        "## 主貼文內容",
        "",
    ]
    root_text = str(root_post.get("text") or "").strip() or "（無文字內容）"
    lines.append(root_text)
    lines.extend(["", "---", "", "## 回應樹狀清單", ""])

    if not ordered:
        lines.append("_尚無回應資料。_")
        return "\n".join(lines) + "\n"

    for idx, r in enumerate(ordered, start=1):
        depth = int(r.get("depth") or 1)
        prefix = ">>" if depth >= 2 else ">"
        r_user = str(r.get("username") or "unknown")
        reply_to = str(r.get("reply_to_username") or "")
        published = str(r.get("published_at") or "-")
        likes = r.get("like_count") if r.get("like_count") is not None else "-"
        rep_cnt = r.get("reply_count") if r.get("reply_count") is not None else "-"
        url = str(r.get("url") or "")
        target_note = f" → @{reply_to}" if reply_to else ""

        lines.append(
            f"{prefix} **#{idx} [L{depth}] @{r_user}{target_note}** ({published}) | ❤️ {likes} · 💬 {rep_cnt}"
            + (f" | [連結]({url})" if url else "")
        )
        body_lines = (str(r.get("text") or "").strip() or "（無文字內容）").splitlines()
        for bl in body_lines:
            lines.append(f"{prefix} {bl}")
        lines.append("")

    return "\n".join(lines)


def render_replies_csv(payload: dict[str, Any]) -> bytes:
    """將單篇脆文回應匯出為 UTF-8 BOM CSV（含層級、回覆對象帳號與公式注入防護）。"""
    replies = [r for r in (payload.get("replies") or []) if isinstance(r, dict)]
    ordered = _order_replies_tree(replies)

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(
        [
            "層級",
            "回覆對象帳號",
            "帳號",
            "發佈時間",
            "內容",
            "按讚數",
            "回覆數",
            "轉發數",
            "貼文連結",
            "貼文代碼",
        ]
    )
    for r in ordered:
        writer.writerow(
            [
                int(r.get("depth") or 1),
                _sanitize_csv_cell(r.get("reply_to_username") or ""),
                _sanitize_csv_cell(r.get("username") or ""),
                _sanitize_csv_cell(r.get("published_at") or ""),
                _sanitize_csv_cell(r.get("text") or ""),
                "" if r.get("like_count") is None else r.get("like_count"),
                "" if r.get("reply_count") is None else r.get("reply_count"),
                "" if r.get("repost_count") is None else r.get("repost_count"),
                _sanitize_csv_cell(r.get("url") or ""),
                _sanitize_csv_cell(r.get("code") or ""),
            ]
        )
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def render_replies_xlsx(payload: dict[str, Any]) -> bytes:
    """將單篇脆文回應匯出為原生多工作表 Excel (.xlsx) 檔案。"""
    post_code = str(payload.get("post_code") or "")
    root_post = payload.get("root_post") if isinstance(payload.get("root_post"), dict) else {}
    replies = [r for r in (payload.get("replies") or []) if isinstance(r, dict)]
    ordered = _order_replies_tree(replies)

    overview_rows: list[list[Any]] = [
        ["項目", "數值"],
        ["貼文代碼", _sanitize_spreadsheet_cell(post_code)],
        ["原貼文作者", _sanitize_spreadsheet_cell(f"@{root_post.get('username') or ''}")],
        ["原貼文連結", _sanitize_spreadsheet_cell(payload.get("canonical_url") or "")],
        ["擷取時間", _sanitize_spreadsheet_cell(payload.get("scraped_at") or "")],
        ["排序方式", _sanitize_spreadsheet_cell(payload.get("sort_applied") or payload.get("sort") or "default")],
        ["深入層級", int(payload.get("max_depth") or 1)],
        ["回應總數", len(ordered)],
        ["是否部分擷取", "是" if payload.get("partial") else "否"],
        ["主貼文內容", _sanitize_spreadsheet_cell(root_post.get("text") or "")],
    ]

    reply_rows: list[list[Any]] = [
        [
            "層級",
            "回覆對象帳號",
            "帳號",
            "發佈時間",
            "內容",
            "按讚數",
            "回覆數",
            "轉發數",
            "貼文連結",
            "貼文代碼",
        ]
    ]
    for r in ordered:
        reply_rows.append(
            [
                int(r.get("depth") or 1),
                _sanitize_spreadsheet_cell(r.get("reply_to_username") or ""),
                _sanitize_spreadsheet_cell(r.get("username") or ""),
                _sanitize_spreadsheet_cell(r.get("published_at") or ""),
                _sanitize_spreadsheet_cell(r.get("text") or ""),
                "" if r.get("like_count") is None else int(r.get("like_count")),
                "" if r.get("reply_count") is None else int(r.get("reply_count")),
                "" if r.get("repost_count") is None else int(r.get("repost_count")),
                _sanitize_spreadsheet_cell(r.get("url") or ""),
                _sanitize_spreadsheet_cell(r.get("code") or ""),
            ]
        )

    return _build_workbook_xlsx(
        [
            {
                "name": "回應清單",
                "rows": reply_rows,
                "col_widths": [8, 18, 18, 22, 60, 10, 10, 10, 44, 18],
                "hyperlink_cols": {8},
            },
            {
                "name": "主貼文摘要",
                "rows": overview_rows,
                "col_widths": [18, 64],
                "hyperlink_cols": set(),
            },
        ]
    )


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
    """使用同目錄暫存檔搭配 os.replace 原子寫入檔案，避免半截讀取問題。"""
    tmp_path = target_path.with_name(f".{target_path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp_path.write_text(content, encoding=encoding)
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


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
    return xml_escape(cleaned, {'"': "&quot;", "'": "&apos;"})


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

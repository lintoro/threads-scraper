# 專案開發進度總表 (PROGRESS.md)

> **當前版本**：`v3.0.0`（Phase 1～4 全部完成）  
> **最後更新**：2026-12-13  

---

## 進行中里程碑

### v3.0.0 — 擴充平台（多頁籤 / 視覺化圖表 / 單篇回應 / 趨勢與 LLM）
完整設計規格見 [`docs/SDD_v3.md`](docs/SDD_v3.md)（v3.1 定稿版）。
- [x] **Phase 1 — 擴充掛載殼、圖表引擎與多工作表匯出基礎**（commit `9a23721`）：
  - `backend/core/config.py` 新增動態路徑與 `validate_post_url` / `validate_post_code` / `validate_keyword`。
  - `backend/core/exporter.py` 抽離 `_build_worksheet_xml` 與多工作表 `_build_workbook_xlsx`。
  - `backend/app.py` 掛載 `/static`、`TaskState` 擴充與 `backend/routers/extensions.py`；`build_exe.py` 加入 `--collect-submodules backend`。
  - 前端建立 4 分頁導覽與零外部 CDN 圖表引擎 `static/js/charts.js`（CSS 橫條、7×24 熱力矩陣、Canvas 折線/散點、SVG 環圈）。
- [x] **Phase 2 — 本地統計引擎與整合報表匯出**（commit `d17105f`）：
  - `backend/core/analytics.py` 實作 `compute_analytics_stats()`（免 API Key，完整輸出 SDD §12.1 JSON Schema）。
  - `backend/core/exporter.py` 新增 `render_analytics_xlsx`（4~5 工作表）、`render_analytics_html`（離線圖表報告）與 `render_analytics_md`。
  - `backend/routers/extensions.py` 實作 `GET /api/analytics/stats` 與 `POST /api/analytics/export`；分頁 4 統計儀表板與分頁 1 跨分頁按鈕上線。
  - 目前累積通過 `uv run ruff check .` 與 **`196 passed`** 自動化測試（含 `tests/test_v3_phase1.py`、`tests/test_v3_analytics.py`）。
- [x] **Phase 3 — 單篇脆文回應深度爬蟲**（`docs/SDD_v3.md` §11）：
  - `backend/core/replies_scraper.py` 實作 `scrape_post_replies_async` 與 `extract_replies_from_json`（支援 `top`/`recent` 排序切換與 `default` 降級、depth 1~2 層級收斂、`max_child_threads` / `max_replies` 熔斷、`visited_post_codes` 防循環與中斷 `partial: true` 存檔）。
  - `backend/core/exporter.py` 新增單篇回應快取 CRUD（`list_cached_replies` / `load_replies_payload` / `delete_replies_cache`）與四格式匯出（`json` / 縮排 `>`、`>>` `md` / `csv` / 多工作表 `xlsx`）。
  - `backend/routers/extensions.py` 實作 `/api/replies/scrape`、`/api/replies`、`/api/replies/{post_code}`、`/api/replies/{post_code}/export` 與 `DELETE /api/replies/{post_code}`。
  - 前端 `static/index.html` 與 `static/js/extensions.js` 完成分頁 3 表單、已存快取清單、30 筆分頁樹狀懶展開檢視、分頁 1 貼文卡片「抓這篇回應 →」連動與分頁 4 統計分析連動。
  - 通過 `uv run ruff check .` 與 **`206 passed`** 自動化測試（含 `tests/test_v3_replies.py`）。
- [x] **Phase 4 — 趨勢關鍵字 Top 10、非同步 LLM 爆文分析、打包與文件**（`docs/SDD_v3.md` §10、§12.4–12.5）：
  - `backend/core/trends_scraper.py` 實作官方搜尋頁與首頁側邊欄 DOM 趨勢 Top 10 攔截（`official_available=False` 降級提示）、自訂關注關鍵字 `top`/`recent` 貼文擷取與 `latest_trends.json` 局部原子更新。
  - `backend/core/analytics.py` 實作純記憶體 LLM 設定與金鑰管理（預設 `gemini-4-hydrogen`，`lifespan` 關閉清除、切換供應商清空）、DNS+IP SSRF 防護、隨機 XML 標籤 Prompt Injection 隔離、送 LLM 前低資訊語意清洗、`auto`/`viral`/`sentiment`/`strategy`/`needs` 五種分析模式與 `openai_compatible`/Ollama 支援。
  - `backend/core/config.py` 與 `replies_scraper.py` 擴充支援 Threads `/share/<代碼>`、`/t/<代碼>` 短分享連結與轉址解析。
  - `backend/routers/extensions.py` 實作 `/api/trends`、`/api/trends/fetch`、`/api/trends/keyword-posts` 與 `/api/analytics/llm/*`（`config`、`analyze`、`status`、`cancel`）。
  - 前端 `static/index.html` 與 `static/js/extensions.js` 完成分頁 2 趨勢與關鍵字檢視、分頁 4 頂端 AI 設定與下拉來源選單、純 DOM 白名單 Markdown 報告渲染，以及分頁 1/3 每頁 `30/50/100` 與快速跳頁選單。
  - 新增 `tests/test_v3_trends_llm.py`，累積通過 `uv run ruff check .` 與 **`228 passed`** 自動化測試，並完成 `build_exe.py` 單檔打包。

---

## 已完成里程碑

### v2.1.0 — 第二波功能增強、使用說明與 GitHub 版控上線 (2026-12-05)
- [x] **原生 `.xlsx` Excel 匯出（`backend/core/exporter.py`）**：
  - 僅使用 Python 內建標準庫 `zipfile` 動態建構 OOXML 試算表，無需安裝 `openpyxl` 等外部套件。
  - 支援自訂欄寬、標題列粗體淺灰底樣式、可點擊貼文超連結與 Excel 公式注入防護（`=` / `+` / `-` / `@` 前綴跳脫）。
- [x] **大量擷取暫停確認與未設起始日防呆（`backend/app.py`、`backend/core/scraper.py`、`static/index.html`）**：
  - 新增 `confirm_threshold`（預設 `500` 則，設 `0` 關閉）與 `POST /api/task/confirm`（支援 `continue` / `stop` / `reset` 三種決策）。
  - 前端新增「尚未設定起始日期」提醒 Modal 與「已達貼文擷取提醒門檻」互動 Modal。
- [x] **預設無頭背景執行（`headless=True`）與 `--headed` 切換**：
  - Web 儀表板新增「顯示瀏覽器視窗（除錯用）」勾選框（預設不勾選，採無頭模式執行）；CLI 新增 `--headed` 參數。
- [x] **測試、打包與交接上線**：
  - 通過 `101 passed` 自動化測試（`uv run pytest -q`）與 `uv run ruff check .` 零錯誤檢查，並完成 `dist/ThreadsScraper.exe` 重新打包。
  - 補齊 `USER_MANUAL.md` 使用說明書與更新 `README.md` / `PROJECT_HANDOVER.md`，完成資安清查、刪除測試抓取暫存檔並建立 Git 版控推送至 GitHub。

---

### v2.0.0 — 前後端一體化 Web 儀表板與單檔執行檔 (2026-12-05)
- [x] **核心引擎非同步重構（`backend/core/`）**：
  - `config.py`：分離開發態與 PyInstaller 打包態路徑（`RESOURCE_DIR` / `BASE_DIR`），實作 Windows Chrome/Edge 偵測、`has_login_profile()` 與嚴格 `validate_username`（防範路徑遍歷與 Windows 保留字）。
  - `scraper.py`：重構為 `async_playwright` 非同步引擎，保留 `v1.0.0` 觸底回彈捲動、`reposts` 不過濾作者與 `f"{category}:{id}"` 去重契約；新增 `pending_tasks` 追蹤、`TargetClosedError` 優雅存檔、`run_interactive_login` 與 `close_active_browsers`。
  - `exporter.py`：升級為同目錄暫存檔 + `os.replace` 原子寫檔，新增 `render_csv`（UTF-8 BOM 與 Excel 公式注入跳脫）及帳號快取 CRUD。
  - `scrape_threads.py` / `exporter.py`：保留完整既有 CLI 介面並委派給 `backend.core.*`。
- [x] **FastAPI 後端與本機安全防護（`backend/app.py`）**：
  - 實作三層本機安全中介層（Host 白名單隔離、`X-Requested-With: XMLHttpRequest` + 同源 `Origin`/`Referer` 防護、64 KB Body 上限、嚴格 CSP 與 `Cache-Control: no-store`）。
  - 實作 `TaskState`（`deque(maxlen=200)` 日誌與進度權重公式）、單一 `asyncio.Lock` 防 TOCTOU、`lifespan` 優雅關閉清理與統一錯誤格式 `{"detail", "code"}`。
- [x] **零外部依賴單頁前端儀表板（`static/index.html`）**：
  - 純 HTML5 + 內嵌 CSS + 原生 ES6 JS，全程使用 `textContent` / DOM API（零 `innerHTML`）與 `http:`/`https:` 連結白名單，支援環境燈號、手動登入、任務監控、快取切換與四格式下載。
- [x] **單檔啟動入口與 PyInstaller 打包（`app.py`、`build_exe.py`）**：
  - 整合 UTF-8 Console 防呆、`WindowsProactorEventLoopPolicy`、Windows Named Mutex + `.app.lock` 單實例鎖與 `/api/health` 就緒自動開瀏覽器；移除舊版 `gui_launcher.ps1`。
  - 打包產出乾淨單檔 `dist/ThreadsScraper.exe`（55.73 MB）並通過 `GET /api/health` 與 `GET /` 實機驗證。
- [x] **自動化測試與真實冒煙驗證（`tests/`）**：
  - 完成 `86 passed` 自動化測試套件（`uv run pytest -q`）與 `uv run ruff check .` 零錯誤檢查，並通過真實公開帳號 `@sylvan0111` 冒煙擷取驗證（57 篇）。

---

### v1.0.0 — Threads 帳號貼文匯出與分類整理系統 (2026-11-28)
- [x] 建立 `uv` 專案與 Playwright 環境（優先調用本機 Chrome / Edge）。
- [x] 實作 **SSR (`<script type="application/json">`) + GraphQL (`/graphql`) 雙重攔截引擎**。
- [x] 支援持久化登入態（`.browser_profile/`），突破未登入 19 篇限制（實測 `@sylvan0111` 完整抓出 57 篇）。
- [x] 實作**時間範圍篩選**（`--since` / `--until`）與超過起始日期自動提早停止機制。
- [x] 實作**長文串文自動展開合併**（`--expand-threads`）。
- [x] 實作**四大分類爬取**（`threads` 串文、`replies` 回覆、`media` 影音連結、`reposts` 轉發原連結與原作者）。
- [x] 實作**三格式同步匯出**（`.json`、`.md`、支援關鍵字搜尋/排序/分類切換的單頁 `.html`）。
- [x] 建立專屬收納架構（`收藏資料\<ID>\`）與圖形化一鍵彈窗入口（`一鍵抓取Threads.bat` + `gui_launcher.ps1`）。
- [x] 完成資安 `.gitignore` 防護與異地交接文件建置。

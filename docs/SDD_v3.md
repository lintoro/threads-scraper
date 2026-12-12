# Threads 帳號貼文匯出與分析平台 (`threads-scraper`) 系統設計文件 (SDD)

> **文件狀態**：**v3.1 EGM 團隊重審定稿版** — 已整合設計、實作就緒度、程式碼細節與極簡架構四維度審查，待使用者確認後開始實作  
> **既有已上線版本**：`v2.1.0`（前後端一體化 Web 儀表板、雙向續抓合併、跨分類去重、原生 `.xlsx`、單檔 `ThreadsScraper.exe`）  
> **本次規劃版本**：`v3.0.0`（多頁籤擴充架構 ＋ 趨勢關鍵字 Top 10 ＋ 單篇回應深度爬蟲 ＋ 圖表視覺化與 LLM 爆文分析）  
> **執行環境**：Windows 10/11、Python `>=3.11`（`uv` 管理）、本機 Google Chrome 或 Microsoft Edge

---

## 1. 系統目標與邊界 (Goals & Non-Goals)

### 1.1 核心目標
1. **前後端一體化 Web UI**：將現有 CLI + WinForms 彈窗操作體驗，升級為本機 FastAPI 後端搭配單頁式 HTML 儀表板（`static/index.html`），於瀏覽器內完成登入、任務設定、進度監控、帳號快取切換與貼文瀏覽匯出。
2. **單檔可攜式執行檔 (`.exe`)**：透過 `PyInstaller --onefile` 打包為單一 `dist/ThreadsScraper.exe`，延續調用本機系統 Chrome / Edge 的設計（不內嵌 Chromium，維持體積精簡），雙擊即可在目標 Windows 電腦執行。
3. **100% 保留既有爬蟲契約與防錯規範**：完整保留 `v1.0.0` 驗證過的 SSR + GraphQL 雙重攔截、觸底回彈捲動、轉發分頁邏輯、`ProcessSingleton` 鎖定偵測、串文展開合併去重與時區篩選。
4. **向後相容與資料延續**：沿用 `收藏資料/<username>/` 與 `.browser_profile/` 目錄結構，讓 `v1.0.0` 已抓取的資料與登入態無痛沿用。

### 1.2 非目標 (Non-Goals)
- 不提供雲端多租戶部署或公網暴露（僅限 `127.0.0.1` 本機操作）。
- 不加入任何繞過登入牆、CAPTCHA 或反爬蟲驗證的機制。
- 不引入 Node.js / React / Vite 建置管線，且**不依賴任何外部 CSS/JS CDN**（確保離線可用與嚴格 CSP）。
- 不自動下載或內嵌 Playwright Chromium 瀏覽器二進位檔。

---

## 2. 專案目錄與模組架構（極簡分層）

```text
threads-scraper/
├── app.py                      # 單檔執行檔與 Web 服務進入點（UTF-8 防呆、單實例鎖、Port 綁定、Uvicorn 啟動）
├── build_exe.py                # PyInstaller 單檔打包腳本（產出 dist/ThreadsScraper.exe）
├── backend/
│   ├── __init__.py
│   ├── app.py                  # FastAPI 應用程式、本機安全中介層、API 路由與 TaskState 管理
│   └── core/
│       ├── __init__.py
│       ├── config.py           # 路徑解析 (RESOURCE_DIR / BASE_DIR)、Chrome/Edge 偵測與 username 安全驗證
│       ├── scraper.py          # 非同步 Playwright 爬蟲引擎（支援進度回報、取消與獨立登入）
│       └── exporter.py         # 資料載入、快取掃描、原子寫檔與 JSON / MD / HTML / CSV 匯出器
├── static/
│   └── index.html              # 零外部依賴單頁式前端儀表板（內嵌純 CSS + 原生 ES6 JS）
├── tests/
│   ├── test_exporter_and_validation.py
│   └── test_api.py
├── scrape_threads.py           # [CLI 相容層] 保留既有一切 CLI 參數，內部透過 asyncio.run 委派 backend.core.scraper
├── exporter.py                 # [CLI 相容層] 保留 python exporter.py <json_file> 介面，委派 backend.core.exporter
├── 一鍵抓取Threads.bat          # 改為直接執行 uv run app.py（嚴禁使用 for /f 解析字串）
├── gui_launcher.ps1            # [v2.0 廢棄移除] 由 Web UI 取代，施工時移除
├── pyproject.toml              # 新增 fastapi, uvicorn（不帶 [standard]）, httpx, pytest, pyinstaller(dev)
├── .gitignore                  # 確保忽略 .browser_profile/, 收藏資料/, .venv/, dist/, build/, *.spec, *.exe
├── .browser_profile/           # [Git忽略] 位於 BASE_DIR，持久化 Chrome/Edge 登入態
└── 收藏資料/                   # [Git忽略] 位於 BASE_DIR，依 <username> 存放匯出檔
```

---

## 3. 路徑、編碼與資料安全規範 (`backend/core/config.py` & `app.py`)

### 3.1 開發模式與打包模式路徑分離
- `IS_FROZEN = bool(getattr(sys, "frozen", False))`
- `RESOURCE_DIR`：打包態為 `Path(getattr(sys, "_MEIPASS", ...))`；開發態為專案根目錄。用於讀取 `RESOURCE_DIR / "static" / "index.html"`。
- `BASE_DIR`：打包態為 `Path(sys.executable).resolve().parent`；開發態為專案根目錄。用於讀寫 `DATA_DIR = BASE_DIR / "收藏資料"` 與 `BROWSER_PROFILE_DIR = BASE_DIR / ".browser_profile"`。

### 3.2 Windows 啟動防呆與單一實例機制 (`app.py`)
1. **Console UTF-8 防呆**：進入點最上方執行 `sys.stdout.reconfigure(encoding="utf-8", errors="replace")`（若為 `None` 則略過），避免繁中 Windows `cp950` 遇 Emoji 輸出時拋出 `UnicodeEncodeError`。
2. **Windows Event Loop**：若 `sys.platform == "win32"`，啟動 `uvicorn` 前強制設定 `asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())`。
3. **本機單一實例鎖**：透過 Windows Named Mutex（或 `BASE_DIR / ".app.lock"` 記錄已啟動 Port）防止冷啟動解壓期間使用者連點兩次 `.exe`；若偵測到已有實例運行，直接開啟既有 URL 並結束第二個實例。
4. **就緒後開瀏覽器**：使用 `uvicorn.Config` + `uvicorn.Server` 程式化啟動（優先嘗試 Port `8000`，被佔用則由 OS 綁定 Port `0`），背景執行緒輪詢 `/api/health` 回傳 `200` 後，再呼叫 `webbrowser.open()`。

### 3.3 帳號名稱與 Windows 路徑安全驗證 (`validate_username`)
- 先執行 `username = raw.lstrip("@").strip().lower()`（統一小寫避免 Windows NTFS 大小寫不一致）。
- 必須符合正則 `^[a-z0-9._]{1,30}$`，且嚴格拒絕：
  - `.`、`..`、連續 `..`、或以 `.` 結尾（Windows 會自動剝除尾隨句點）。
  - Windows 保留裝置名稱：`CON`, `PRN`, `AUX`, `NUL`, `COM1`–`COM9`, `LPT1`–`LPT9`（含無副檔名比對）。
- 組合路徑後強制斷言 `(DATA_DIR / username).resolve().is_relative_to(DATA_DIR.resolve())`。
- 任何不符者一律回傳 HTTP `400 Bad Request`。

---

## 4. 核心爬蟲引擎設計 (`backend/core/scraper.py`)

### 4.1 保留之 `v1.0.0` 核心資料契約（嚴禁遺漏）
1. **時間解析 (`parse_date_bound`)**：固定使用 `TAIPEI_TZ = timezone(timedelta(hours=8))`；`since` 為當日 `00:00:00`、`until` 為當日 `23:59:59`。`filter_by_date` 略過 `timestamp is None` 的貼文。
2. **結構化擷取 (`extract_posts_from_json`)**：
   - **去重鍵**：固定為 `f"{category}:{record['id']}"`。
   - **轉發分頁**：`TAB_ROUTES["reposts"]["filter_author"] = False`，保留原作者與原貼文連結。
   - **串文起點偵測 (`thread_roots`)**：當 `thread_items` 長度 `>= 2` 且前兩篇作者（`u1`、`u2`）皆等於 `target_username.lower()` 時，記錄 `thread_roots[f"{category}:{p1_id}"] = f"https://www.threads.com/@{target_username}/post/{p1_code}"`。
   - **回覆對象映射 (`reply_map`)**：僅於 `category == "replies"` 時，取 `thread_items[0]` 組成 `parent_url` 映射給 `thread_items[1:]`。
   - **引用貼文 (`quoted_post_url`)**：從 `text_post_app_info.share_info.quoted_post` 擷取 `code` 與 `user.username` 組裝連結。
3. **捲動與提早停止 (`scrape_single_tab`)**：
   - 依 `AGENTS.md` 守則 1：使用 `window.scrollTo(0, document.body.scrollHeight)`（等待 `random.uniform(2.5, 4.0)` 秒）；若無新資料則回彈 `window.scrollBy(0, -400)`（等 `0.5` 秒）再觸底（等 `1.5` 秒）。
   - **提早停止 (Early Stop)**：當 `since_ts is not None` 且該分頁已抓滿 `>= 10` 篇，且依時間降序排列的最舊 6 篇（`sorted_ts[-6:]`）皆 `< since_ts` 時，提早 `break` 結束該分頁捲動。
4. **串文展開與去重 (`expand_thread_chains`)**：
   - **執行順序**：必須先執行 `filter_by_date(collected, since_ts, until_ts)`，僅針對 `"threads" in tabs` 且存在於 `final_posts` 的 `thread_roots` 執行展開。
   - 細節頁僅監聽 `"graphql" in resp.url`，搭配 `parse_initial_ssr_scripts` 與 2 次觸底捲動。
   - 篩選 `timestamp >= root_ts` 升序排列；`len(parts) > 1` 時以 `"\n\n---\n\n"` 串接内文、`dict.fromkeys` 去重合併 `media_urls`、寫入 `thread_parts_count = len(parts)`，並**執行 `collected.pop(f"{cat}:{p['id']}", None)` 移除續篇**。

### 4.2 非同步任務管理、取消與例外隔離
1. **背景 Response Task 追蹤**：`page.on("response", ...)` 產生的協程任務必須加入 `pending_tasks: set[asyncio.Task]`（並掛載 `add_done_callback(pending_tasks.discard)`）。在離開分頁或觸發取消時、進入 `filter_by_date` / `save_all_formats` **之前**，必須先 `await asyncio.wait(pending_tasks, timeout=2.0)` 並 cancel 未完成者，杜絕 `dictionary changed size during iteration`。
2. **`TargetClosedError` 優雅處理**：攔截 `playwright.async_api.Error`（含 `TargetClosedError`），若使用者於抓取中途手動關閉 Chrome 視窗，視為優雅中斷並繼續存檔已抓到的貼文。
3. **單一資源鎖與 TOCTOU 防護**：使用 `asyncio.Lock` 保護 `.browser_profile/`。HTTP Handler 必須在同一個 event loop tick 內（無任何 `await` 間隔）原子檢查 `if lock.locked()` 並取得鎖後才啟動背景 Task，由背景 Task 的 `finally` 釋放鎖。
4. **優雅關閉清理 (`lifespan`)**：FastAPI shutdown 時，若有執行中的 Playwright `context`，限時 `3.0` 秒強制關閉 `context` 與 `playwright`，防止孤兒 Chrome 殘留導致下次 `ProcessSingleton` 鎖死。
5. **獨立互動登入 (`run_interactive_login`)**：開啟有頭視窗前往 `https://www.threads.com/`，等待使用者手動關閉視窗（最長 10 分鐘逾時）或透過 `/api/task/cancel` 強制關閉，並於 `finally` 確保 `context.close()` 與鎖釋放。

---

## 5. 儲存、快取與匯出模組 (`backend/core/exporter.py`)

### 5.1 原子寫檔與既有格式重用
- 直接重用 `exporter.py` 既有的 `TAIPEI_TZ`、`CATEGORY_LABELS`、`build_result_payload`、`render_markdown`、`render_html`（零外部依賴純 CSS 離線閱讀器）與 `save_all_formats`。
- **原子寫入保護**：`save_all_formats` 寫入 `.json` / `.md` / `.html` 時，必須先寫入同目錄暫存檔（`.tmp`）再呼叫 `os.replace()` 原子替換，避免前端輪詢讀取時發生半截檔案 `JSONDecodeError`。
- **新增 CSV 即時匯出 (`render_csv`)**：不額外寫死在 `save_all_formats` 磁碟產物中，僅於呼叫 `GET /api/accounts/{username}/export?format=csv` 時即時渲染 `utf-8-sig`（含 BOM）位元組串流：
  - 欄位：`category_label, username, published_at, text, like_count, reply_count, repost_count, url, reply_to_url, quoted_post_url, media_urls`（`media_urls` 以 `\n` 連接）。
  - **Formula Injection 防護**：所有文字欄位若以 `=`、`+`、`-`、`@`、`\t` 或 `\r` 開頭，於前方補上單引號 `'` 跳脫。

### 5.2 帳號快取管理
- `list_cached_accounts()`：掃描 `收藏資料/*/threads_*.json`，回傳 `[{username, scraped_at, total_posts, category_counts}]`（依 `scraped_at` 降序）。
- `load_account_payload(username)`：讀取完整 JSON payload（供前端直接進行分類/搜尋/排序/分頁）。
- `delete_account_cache(username)`：刪除 `收藏資料/<username>/`；若該帳號正被 `TaskState` 抓取中，後端必須拒絕並回傳 `409 Conflict`。

---

## 6. FastAPI 後端與本機安全規格 (`backend/app.py`)

### 6.1 本機安全防護（務實極簡三層防護）
1. **網路與 Host 隔離**：僅監聽 `127.0.0.1`；中介層檢查 `Host` 標頭必須為 `127.0.0.1`、`localhost` 或 `[::1]`（否則 `403`），防禦 DNS Rebinding。
2. **跨站寫入防護**：所有 `POST` / `DELETE` 請求（`/api/*`）必須同時通過：
   - 若帶有 `Origin` 或 `Referer` 標頭，其來源必須為本機同源（`127.0.0.1` 或 `localhost`）。
   - 必須具備自訂標頭 `X-Requested-With: XMLHttpRequest`（否則 `403`）。
   *(註：不採用一次性 `/auth/bootstrap` Token 與 Session Cookie，避免單人本機工具在重新整理或重開分頁時遭誤鎖 `401`。)*
3. **Request Body 與安全標頭**：Body 上限 `64 KB`（`413`）；所有回應加上 `X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`；API 與首頁加上 `Cache-Control: no-store`；首頁設定嚴格 CSP（`default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' https: data:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'`，無外部 CDN 網域）。

### 6.2 `TaskState` 資料結構與進度權重
```python
class TaskState:
    task_id: str | None = None
    task_type: Literal["idle", "login", "scrape"] = "idle"
    status: Literal["idle", "running", "cancelling", "completed", "cancelled", "failed"] = "idle"
    stage: Literal["idle", "launching_browser", "waiting_login", "scraping_tab", "expanding_threads", "exporting", "done"] = "idle"
    progress_pct: int = 0          # 0 ~ 100（login 任務固定為 0）
    current_tab: str | None = None
    loaded_count: int = 0
    oldest_ts: int | None = None
    logs: deque[dict[str, str]]    # maxlen=200，元素為 {"ts": ISO8601, "level": "info|warn|error", "message": str}
    error: str | None = None
    result_username: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
```
- **進度百分比 (`progress_pct`) 分配**：`launching_browser` = `5`；`scraping_tab` 依分頁索引平均分配 `10 ~ 70`（未勾選 `expand_threads` 時為 `10 ~ 90`）；`expanding_threads` 依 `idx / len(targets)` 線性映射至 `70 ~ 95`；`exporting` = `95`；`done` = `100`。
- 任務結束後保留最後一次 `TaskState` 直到下次任務啟動。

### 6.3 API 端點與驗證規格

| Method | Path | 說明 | 請求 / 回應 / 驗證規格 |
| :--- | :--- | :--- | :--- |
| `GET` | `/` | 提供前端儀表板 | 回傳 `RESOURCE_DIR / "static" / "index.html"` |
| `GET` | `/api/health` | 環境與登入態檢查 | 檢查 Chrome/Edge 常見路徑是否存在（不啟動瀏覽器）；檢查 `.browser_profile/Default/Network/Cookies`（或 `Default/Cookies`）是否存在且 `size > 0` 回傳 `has_login_profile: bool` 與 `is_busy: bool` |
| `POST` | `/api/auth/login` | 開啟手動登入視窗 | 回傳 `202 Accepted` `{"task_id", "status": "running"}`；忙碌回 `409` (`TASK_BUSY`) |
| `POST` | `/api/scrape` | 發起爬取任務 | Pydantic Schema：<br>- `username`: `str`（必填，通過 `validate_username`）<br>- `tabs`: `list[Literal["threads","replies","media","reposts"]]`（`min_length=1`，預設 `["threads"]`）<br>- `since` / `until`: `str \| None = None`（`""` 轉 `None`；合法 `YYYY-MM-DD`；檢查 `since <= until`）<br>- `expand_threads`: `bool = False`（若 `tabs` 不含 `"threads"` 則靜默略過展開）<br>- `max_idle`: `int = 6`（`1 <= max_idle <= 50`）<br>回傳 `202 Accepted` |
| `POST` | `/api/task/cancel` | 中斷進行中任務 | 設定 `cancel_event`（登入或抓取皆可中斷）；無任務執行時冪等回傳 `200 OK` |
| `GET` | `/api/status` | 查詢任務即時狀態 | 回傳 `TaskState` JSON |
| `GET` | `/api/accounts` | 列出快取帳號清單 | 回傳 `[{username, scraped_at, total_posts, category_counts}]` |
| `GET` | `/api/accounts/{username}` | 取得帳號完整資料 | 回傳完整 JSON payload（`posts` 由前端執行搜尋/分類/排序/分頁）；不存在回 `404` |
| `GET` | `/api/accounts/{username}/export` | 下載指定格式檔案 | Query `format`: `json \| md \| html \| csv`；回傳 `Content-Disposition: attachment` |
| `DELETE` | `/api/accounts/{username}` | 刪除該帳號快取 | 刪除 `收藏資料/<username>/`；不存在回 `404`；抓取中回 `409` (`TASK_BUSY`) |

### 6.4 統一錯誤格式與狀態碼對照
- 所有錯誤統一回傳 JSON：`{"detail": "繁體中文訊息", "code": "ERROR_CODE"}`（含覆寫 FastAPI `RequestValidationError` 將 `422` 轉為 `400` `VALIDATION_ERROR`）。
- 狀態碼對應：`400`（參數驗證失敗）｜`403`（Host / CSRF 標頭檢查失敗）｜`404`（帳號快取不存在）｜`409`（`TASK_BUSY` 任務忙碌中 / `PROFILE_LOCKED` 外部 Chrome 鎖定 `.browser_profile`）｜`413`（Body 超過 64 KB）｜`503`（`BROWSER_NOT_FOUND` 本機無 Chrome / Edge）。

---

## 7. 單頁前端儀表板 (`static/index.html`)

- **技術棧**：零外部依賴純 HTML5 + 內嵌 CSS + 原生 ES6 JS（離線可正常渲染，完全相容嚴格 CSP）。
- **XSS 安全規範**：所有動態貼文欄位（`text`, `username`, `category_label` 等）一律使用 `textContent` / DOM API 建立，**嚴禁對貼文內容使用 `innerHTML`**（關鍵字高亮改以切分字串建立 `<mark>` DOM 節點）；`url`、`reply_to_url`、`quoted_post_url`、`media_urls` 僅允許 `http://` 與 `https://` 協議。
- **功能區塊**：
  1. **頂部狀態列**：Chrome/Edge 就緒燈號、`.browser_profile` 登入態提示、「開啟 Threads 登入視窗」按鈕。
  2. **任務設定表單（左）**：帳號 ID、四大分類多選框、日期區間（`since` / `until`）、勾選「自動展開長串文」、「開始抓取」按鈕。
  3. **已存帳號快取清單（右）**：顯示帳號、篇數與最後更新時間，支援「載入檢視」與「刪除快取」。
  4. **即時進度與 Log 面板**：任務進行時每 `1000ms` 輪詢 `/api/status`，顯示進度條、目前階段、最新 Log 與「停止並儲存」按鈕（任務結束後停止輪詢）。
  5. **貼文瀏覽與匯出區**：
     - KPI 統計卡片 + 四格式下載按鈕（JSON / Markdown / 離線 HTML / CSV）。
     - 完整保留現有 `exporter.py` HTML 閱讀器功能：四大分類頁籤、關鍵字高亮搜尋、4 種排序（`newest` 最新、`oldest` 最舊、`likes` 愛心最多、`replies` 留言最多）、每頁 30 篇前端分頁、顯示「回覆對象原貼文 ↗」、「引用貼文 ↗」與「媒體連結 ↗」。

---

## 8. 單檔打包與測試計畫 (`build_exe.py` & `tests/`)

### 8.1 `build_exe.py` 打包規格
- 使用 `PyInstaller --noconfirm --clean --onefile --console --name ThreadsScraper`。
- `--add-data "static;static"`。
- `--collect-all playwright`（確保完整包含 `playwright/driver/node.exe` 與 JS runtime，且不內嵌 Chromium 瀏覽器）。
- `--hidden-import` 納入 `uvicorn` 子模組與 `backend.*`。
- `--exclude-module` 排除 `pytest`、`ruff`、`unittest`、`pydoc`、`doctest`。
- 打包前檢核不得包含 `.browser_profile/` 或 `收藏資料/`，完成後清理 `build/` 與 `.spec`，僅保留 `dist/ThreadsScraper.exe`。

### 8.2 自動化與實機驗證計畫
1. `tests/test_exporter_and_validation.py`：測試 `validate_username`（含路徑遍歷與 Windows 保留字）、`render_csv`（UTF-8 BOM 與公式注入跳脫）、`parse_date_bound` 與原子寫檔。
2. `tests/test_api.py`：使用 FastAPI `TestClient` 測試 Host/Origin/`X-Requested-With` 防護、`/api/health`、`/api/scrape` 參數與日期驗證、`/api/accounts` CRUD 及 `409 TASK_BUSY` / `404` 錯誤格式。
3. **打包實測**：執行 `uv run python build_exe.py` 後，實際啟動 `dist/ThreadsScraper.exe` 驗證自動開啟瀏覽器、`/api/health` 回傳 `200`、以及無孤兒進程殘留。

---

## 9. v3.0 擴充設計總覽：務實多頁籤架構 (Tabbed Extension Architecture)

為支撐擴充功能同時避免過度拆分增加單人工具維護成本，v3.0 採 **「核心穩固、擴充外掛」** 原則：保留既有的 `backend/app.py` 帳號路由、`tests/conftest.py` 夾具與 `static/index.html` 帳號核心不動，僅將新功能掛載於獨立薄層模組，維持零 Node.js、零外部 CDN、零 `innerHTML` 與單檔 `.exe` 輕量化。

### 9.1 擴充後目錄架構
```text
threads-scraper/
├── backend/
│   ├── app.py                     # FastAPI 主入口、安全中介層、共用 TaskState/scrape_lock、掛載 /static
│   ├── core/
│   │   ├── config.py              # 路徑隔離、驗證工具（新增 validate_post_url / validate_post_code / validate_keyword）
│   │   ├── scraper.py             # 既有的帳號爬蟲（抽離共用瀏覽器與雙重攔截 helper 供新爬蟲複用）
│   │   ├── trends_scraper.py      # [新增] 趨勢 Top 10 關鍵字與各關鍵字 Top 10 文章爬蟲
│   │   ├── replies_scraper.py     # [新增] 單篇脆文回應深度爬蟲（層級 / 排序 / 數量控制）
│   │   ├── analytics.py           # [新增] 本地統計引擎（免 API Key）＋ 非同步 httpx LLM 分析器
│   │   └── exporter.py            # 擴充多工作表 Excel (_build_worksheet_xml) 與離線洞察 HTML 報告
│   └── routers/
│       ├── __init__.py
│       └── extensions.py          # [新增] 統一掛載趨勢 (/api/trends/*)、回應 (/api/replies/*)、分析 (/api/analytics/*) 路由
├── static/                        # build_exe.py 已採 --add-data "static;static"，自動全數打包
│   ├── index.html                 # 保留既有 CSS 與帳號核心，加上頂部 4 分頁導覽與新分頁容器
│   └── js/
│       ├── charts.js              # [新增] 零外部 CDN 圖表模組（純 CSS 橫條/熱力矩陣 + Canvas 折線/散點 + SVG 環圈）
│       └── extensions.js          # [新增] 分頁切換與分頁 2（趨勢）、分頁 3（回應）、分頁 4（統計與 AI）互動邏輯
├── build_exe.py                   # 更新為 --collect-submodules backend + --hidden-import httpx + 檢核 static/js/*.js
└── 收藏資料/                      # [Git忽略]
    ├── <username>/                # 帳號快取（維持既有結構）
    ├── _trends/                   # [新增] 趨勢關鍵字快照與各關鍵字文章快取（latest_trends.json）
    └── _replies/                  # [新增] 單篇脆文回應樹狀快取（<post_code>/replies_<post_code>.json）
```

### 9.2 頂部四分頁導覽與跨分頁連動
1. **分頁 1：帳號貼文抓取**（既有 v2.1 完整功能，每篇貼文卡片新增「抓這篇回應 →」與「統計／AI 分析 →」快捷按鈕）。
2. **分頁 2：趨勢關鍵字雷達**（Top 10 趨勢關鍵字榜單 + 自訂關注關鍵字 + 點擊看前 10 篇熱門／最新文章）。
3. **分頁 3：單篇回應深度爬蟲**（貼文網址輸入、排序、層級與數量設定、樹狀懶展開檢視與多格式匯出）。
4. **分頁 4：數據視覺化 & AI 爆文分析**（支援切換任意已存帳號 / 趨勢關鍵字 / 單篇回應集，呈現 6 種視覺化圖表、AI 洞察報告與整合匯出）。

### 9.3 共享資源、TaskState 擴充與靜態路由安全
- **瀏覽器獨佔鎖 (`scrape_lock`)**：分頁 1、2、3 共用 `backend.app.scrape_lock` 保護 `.browser_profile/`（嚴禁循環匯入，由 `extensions.py` 透過狀態注入或共用參考存取），任一時間僅允許一個瀏覽器任務。
- **無鎖並行分析**：分頁 4 的本地統計計算與背景 LLM API 呼叫不佔用 `scrape_lock`，可與爬蟲並行。
- **`/static` 靜態路由與 CSP**：`backend/app.py` 掛載 `app.mount("/static", StaticFiles(directory=config.RESOURCE_DIR / "static"), name="static")`，所有 `/static/*` 回應均套用 `X-Content-Type-Options: nosniff`；`_STRICT_CSP` 的 `img-src` 維持 `'self' https: data:`（Canvas 轉圖採用 `data:image/png`）。
- **`TaskState` 擴充契約**：
  - `task_type` 新增：`"trends_fetch"` | `"trend_posts"` | `"replies_scrape"`（既有 `"idle" | "login" | "scrape"` 保留）。
  - `stage` 新增：`"fetching_trends"` | `"scraping_keyword_posts"` | `"scraping_replies"` | `"expanding_reply_depth"`。
  - 結果欄位新增：`result_id: str | None = None`（存放 `post_code` 或 `keyword`，與 `result_username` 並存維持向後相容）。
  - 進度計算：`trends_fetch`（僅抓榜單 10→90→100；含抓文章依 `idx / len(keywords)` 映射 15→95）；`trend_posts`（依 `collected / limit` 映射 15→95）；`replies_scrape`（`max_replies > 0` 依 `collected / max_replies` 映射 15→95；`max_replies == 0` 無上限模式於捲動期間漸近 15→85，展開/存檔跳 90→100）。

---

## 10. 功能一：趨勢關鍵字 Top 10 與熱門／最新文章 (`trends_scraper.py`)

### 10.1 雙軌擷取策略（移除脆弱動態牆抽詞）
1. **官方搜尋頁趨勢清單攔截**：
   - 複用 `scraper.py` 的 `_launch_browser_context`、`_attach_json_response_listener` 與 `_parse_initial_ssr_scripts`，以無頭模式前往 `https://www.threads.com/search`。
   - 攔截 SSR 與 `/graphql` 回應中的 **Trending Topics / 熱門話題** 物件，解析前 10 名關鍵字（名稱、話題描述、搜尋詞）。
   - **明確降級提示**：若因帳號 A/B Test 或地區尚未開放官方趨勢模組而未攔截到榜單，**不另跑不穩定的首頁動態牆猜詞**，改為於 UI 明確標示「此帳號目前未開放官方趨勢榜單，請使用下方自訂關注關鍵字」。
2. **自訂關注關鍵字清單**：
   - 使用者可手動輸入或儲存常用關鍵字（通過 `validate_keyword(raw)`：剔除控制字元、長度 `1~64` 字元、禁止 `/` `\` `..`），直接抓取其前 10 篇熱門／最新貼文。

### 10.2 關鍵字前 10 篇文章抓取與快取結構
- 依排序選擇前往對應網址，沿用 `AGENTS.md` 守則 1 的觸底捲動＋`-400px` 回彈與 `extract_posts_from_json`（`filter_author=False`）：
  - **熱門 (`sort="top"`)**：`https://www.threads.com/search?q=<encoded_keyword>&serp_type=default`
  - **最新 (`sort="recent"`)**：`https://www.threads.com/search?q=<encoded_keyword>&serp_type=default&filter=recent`
- 抓滿 `limit` 篇（預設 `10`，上限 `50`）或達 `max_idle` 即停；批次抓取（`include_posts=True`）每完成一個關鍵字即檢查 `cancel_event`，中斷時仍保存已完成的部分結果。
- **快取結構 (`收藏資料/_trends/latest_trends.json`)**：
  - 使用獨立 `asyncio.Lock`（`_trends_cache_lock`）+ `exporter._atomic_write_text` 序列化讀寫。
  - Schema：`{"fetched_at": ISO8601, "official_available": bool, "keywords": [{"rank": int, "keyword": str, "source": "official"|"custom", "description": str, "posts_top": [PostDict], "posts_recent": [PostDict], "updated_at": ISO8601}]}`。
  - 單獨呼叫 `/api/trends/keyword-posts` 時，僅針對該關鍵字對應的 `posts_top` 或 `posts_recent` 進行局部更新與去重，不覆蓋其他關鍵字。

### 10.3 API 端點規格 (`backend/routers/extensions.py`)

| Method | Path | 說明 | 請求 / 回應規格 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/trends` | 取得最新快取的趨勢榜單與文章 | 無快取回傳 `{fetched_at: null, official_available: true, keywords: []}` |
| `POST` | `/api/trends/fetch` | 啟動背景任務擷取官方 Top 10 趨勢 | JSON: `{headless?: bool, include_posts?: bool, sort?: "top"\|"recent", limit_per_keyword?: int (1~50, 預設 10)}` -> `202 Accepted` |
| `POST` | `/api/trends/keyword-posts` | 擷取指定關鍵字前 N 篇熱門／最新文章 | JSON: `{keyword: str, sort: "top"\|"recent", limit?: int (1~50, 預設 10), headless?: bool}` -> `202 Accepted` |

---

## 11. 功能二：單篇脆文回應深度爬蟲 (`replies_scraper.py`)

### 11.1 輸入與路徑安全驗證 (`config.py`)
- `validate_post_url(raw: str) -> tuple[str, str, str]`：支援 `https://www.threads.com/@<user>/post/<code>` 與 `https://threads.com/...`（及 `.net`），自動剝除 Query 參數（如 `?xmt=...`）與尾隨 `/`，回傳 `(username, post_code, canonical_url)`。
- `validate_post_code(code: str) -> str`：嚴格限定 `^[A-Za-z0-9_-]{4,32}$`，並斷言 `(REPLIES_DIR / code).resolve().is_relative_to(REPLIES_DIR.resolve())`，徹底阻斷路徑遍歷。

### 11.2 排序、層級收斂與防風控熔斷
- **排序切換 (`sort`: `"top"` | `"recent"`)**：進入貼文頁後偵測多語系排序按鈕（如「熱門／Top」vs「最新／Recent」）並切換；若回應數過少未出現排序選單，記錄 `sort_applied: "default"` 與警示訊息後繼續擷取。
- **深入層級收斂 (`max_depth`: `1 ~ 2`，預設 `1`)**：
  - **`depth = 1`**：於主貼文頁捲動擷取所有第一層直接回覆（`parent_id = root_post_id`）。
  - **`depth = 2`**（取代高風險的 `depth=3` 通用 BFS）：僅針對第一層中按讚/回覆熱度最高的**前 `max_child_threads`（預設 `15`，上限 `30`）則**帶子回覆節點造訪其貼文頁擷取第二層回覆，單頁導航超時 `20s` 即跳過，每頁間隔 `1.5 ~ 3.0s`，並維護 `visited_post_codes: set[str]` 防止作者自回循環。
- **數量控制 (`max_replies`: `int`，預設 `100`，`0` 代表全部)**：
  - 達 `max_replies > 0` 立即停止；`max_replies = 0` 時沿用既有 `confirm_threshold`（預設 `500`）暫停確認 Modal。
  - 若中途收到 `cancel_event` 或視窗關閉，仍將已抓到的節點存檔並標記 `partial: true`。
- **前端懶展開效能**：`tab-replies` 預設僅渲染 `depth=1`（分頁每頁 30 筆），點擊有子回覆的留言才展開其 `depth=2` 子樹。

### 11.3 回應快取格式與匯出 (`收藏資料/_replies/<post_code>/replies_<post_code>.json`)
- Schema：`{"post_code": str, "canonical_url": str, "sort": str, "sort_applied": str, "max_depth": int, "partial": bool, "scraped_at": ISO8601, "root_post": dict, "total_replies": int, "replies": [dict]}`。
- 同一 `post_code` 重新爬取預設覆蓋更新該 `<post_code>` 快取。
- 支援匯出 `json` / 縮排 `md`（`>` / `>>` 表達層級）/ `csv` / `xlsx`（透過 `exporter.py` 抽離的共用 `_build_worksheet_xml` 增加 `層級`、`回覆對象帳號` 欄位與公式注入跳脫）。

### 11.4 API 端點規格 (`backend/routers/extensions.py`)

| Method | Path | 說明 | 請求 / 回應規格 |
| :--- | :--- | :--- | :--- |
| `POST` | `/api/replies/scrape` | 發起單篇回應爬取任務 | JSON: `{post_url: str, sort: "top"\|"recent", max_depth: int (1~2, 預設 1), max_replies: int (0~50000, 預設 100), max_child_threads?: int (1~30, 預設 15), max_idle?: int, headless?: bool, confirm_threshold?: int}` -> `202 Accepted` |
| `GET` | `/api/replies` | 列出已存單篇回應快取清單 | 回傳 `[{post_code, author, post_text_preview, total_replies, max_depth, sort, partial, scraped_at}]` |
| `GET` | `/api/replies/{post_code}` | 取得主貼文與完整回應資料 | `validate_post_code` 驗證；不存在回 `404` |
| `GET` | `/api/replies/{post_code}/export` | 下載回應資料 | Query `format`: `json \| md \| csv \| xlsx` |
| `DELETE` | `/api/replies/{post_code}` | 刪除單篇回應快取 | 任務進行中回 `409 TASK_BUSY` |

---

## 12. 功能三：數據視覺化圖表、整合報表輸出與 LLM 爆文分析 (`analytics.py`)

### 12.1 零 API Key 本地統計引擎 & 統一資料口徑
- 統一 `source_type` 列舉為 **`"account" | "trend" | "replies"`**：
  - `"account"`：`source_id` 為 `username`（分析該帳號全部貼文）。
  - `"trend"`：`source_id` 為 `validate_keyword` 驗證後的關鍵字（從 `latest_trends.json` 查表合併 `posts_top` 與 `posts_recent` 並依 `id` 去重）。
  - `"replies"`：`source_id` 為 `validate_post_code` 驗證後的 `post_code`（僅統計 `replies` 陣列，不含主貼文）。
- 字數計算口徑：去除前後空白與 URL 後之字元數（分桶：短文 `<50` / 中篇 `50~200` / 長文 `>200`）。
- **`GET /api/analytics/stats` 確切回傳 JSON Schema**：
  ```json
  {
    "source_type": "account|trend|replies",
    "source_id": "string",
    "overview": {
      "total_posts": 0, "total_likes": 0, "total_replies": 0, "total_reposts": 0,
      "avg_engagement": 0.0, "median_engagement": 0.0
    },
    "top_posts": [{"id": "...", "username": "...", "text_preview": "...", "url": "...", "likes": 0, "replies": 0, "reposts": 0, "engagement_score": 0}],
    "content_comparison": {
      "text_only": {"count": 0, "avg_engagement": 0.0},
      "with_media": {"count": 0, "avg_engagement": 0.0},
      "single_post": {"count": 0, "avg_engagement": 0.0},
      "thread_chain": {"count": 0, "avg_engagement": 0.0}
    },
    "word_length_buckets": [{"label": "<50字", "count": 0, "avg_engagement": 0.0}],
    "category_breakdown": [{"category": "threads", "label": "串文", "count": 0}],
    "timeline": [{"date": "2026-12-01", "post_count": 0, "total_likes": 0, "avg_engagement": 0.0}],
    "heatmap_7x24": [[0]], 
    "heatmap_avg_7x24": [[0.0]],
    "scatter_points": [{"id": "...", "char_len": 0, "engagement": 0, "likes": 0, "url": "..."}],
    "top_keywords": [{"word": "...", "count": 0, "avg_engagement": 0.0}]
  }
  ```
  *(註：`scatter_points` 最多採樣前 300 筆高互動/代表點，確保繪圖流暢；`FileNotFoundError` 一律回 `404`。)*

### 12.2 多維度視覺化圖表設計（`static/js/charts.js`，零外部 CDN & 零 `innerHTML`）
為兼顧豐富視覺化與前端輕量安全，依圖表特性採用最適原生技術：
1. **時間趨勢折線圖（`<canvas>` 2D API）**：呈現 `timeline` 每日發文量與互動趨勢，支援滑鼠 hover 顯示當日數值 Tooltip。
2. **字數 vs 互動分布散點圖（`<canvas>` 2D API）**：呈現 `scatter_points` 落點分布，一眼看出爆文落在哪個篇幅區間，支援點擊跳轉原貼文。
3. **24×7 發佈時段熱力矩陣（純 CSS Grid）**：7 列（星期一～日）× 24 欄（`00~23` 時），可切換「發文篇數」或「平均互動分」色階，附原生 `title` 提示找出黃金發文時段。
4. **分類／型態佔比環圈圖（原生 inline SVG）**：固定 `viewBox` 尺寸，使用 `document.createElementNS("http://www.w3.org/2000/svg", ...)` + `textContent` 繪製，零 XSS 風險。
5. **內容特徵對比 & 高頻詞彙 Top 20（純 CSS 橫條圖）**：以 Flex/Grid 百分比寬度比較純文 vs 圖影、單篇 vs 串文、字數區間與熱詞平均互動。

### 12.3 整合報表輸出（多工作表 Excel + 離線圖表 HTML 報告 + Markdown）
擴充 `backend/core/exporter.py`，新增 `POST /api/analytics/export`（Body: `{source_type, source_id, format: "xlsx"|"html"|"md"|"json", llm_report_markdown?: str}`）：
1. **多工作表 Excel (`.xlsx`)**：將 `render_xlsx()` 內部單工作表組裝重構為動態多工作表 helper `_build_workbook_xlsx(sheets)`，所有文字經 `_sanitize_spreadsheet_cell()` 防公式注入，工作表名稱過濾非法字元且 `<= 31` 字元，一次產出 4～5 個分頁：
   - Sheet 1：`統計總覽與特徵對比`
   - Sheet 2：`爆文排行榜Top10`
   - Sheet 3：`時段分布(7x24)`
   - Sheet 4：`高頻詞彙Top20`
   - Sheet 5：`AI洞察報告`（若有附上 `llm_report_markdown`）
2. **含互動圖表的離線 HTML 洞察報告 (`render_analytics_html`)**：抽離 `render_html` 共用樣式，將統計 JSON（`.replace("</", "<\\/")` 安全跳脫）與經 DOM 白名單淨化的 AI 分析報告內嵌於單檔 `.html`，並內嵌 `<canvas>` / 純 CSS 繪圖腳本，斷網即可雙擊開啟完整圖表＋報告。
3. **Markdown (`.md`) & JSON**：輸出完整統計摘要表格與 AI 分析 Markdown 全文。

### 12.4 輕量 LLM 接入架構、非同步處理與極嚴格資安防護
1. **背景非同步執行（防超時）**：
   - 因本機 Ollama 或大型模型（`gemini-2.5-pro`）推論可能耗時 30～120 秒，`POST /api/analytics/llm/analyze` 改為**背景非同步任務（回傳 `202 Accepted` + `llm_task_id`）**，**獨立於 `scrape_lock`**（單一 `_llm_lock` 防止連點重複燒 Token，忙碌回 `409`）。
   - 搭配 `GET /api/analytics/llm/status` 輪詢結果與 `POST /api/analytics/llm/cancel` 中途取消；`httpx.AsyncClient` 設定 `Timeout(connect=10.0, read=90.0)`，僅對 `429`/`503` 最多重試 1 次。
2. **輕量多 Provider 支援**：
   - `gemini`（預設）：使用官方 REST API，**金鑰一律透過 `x-goog-api-key` HTTP Header 傳遞（嚴禁放於 URL Query String）**。
   - `openai_compatible`：支援 OpenAI / Groq / DeepSeek 或本機 **Ollama**（`http://127.0.0.1:11434/v1/chat/completions`）。
3. **SSRF、金鑰零落盤與 Prompt Injection 防護**：
   - **SSRF 防護**：解析 `base_url` 主機並呼叫 `socket.getaddrinfo()` + `ipaddress` 檢查，阻擋所有私有／保留／Link-local IP（僅在明確勾選本機 Ollama 模式時白名單 `127.0.0.1` / `localhost`），禁止 URL 含 `user:pass@`，且 `httpx.AsyncClient(follow_redirects=False)` 禁止重定向繞過。
   - **金鑰零落盤**：`_runtime_llm_api_key` 僅存記憶體（由 `asyncio.Lock` 保護），切換 `provider` 或變更 `base_url` 時強制清空既有 Key防誤傳，FastAPI `lifespan` `finally` 區塊強制清除，錯誤遮罩器針對前綴與 `_runtime_llm_api_key` 精確字串雙重遮罩。
   - **Prompt Injection 與 XSS 隔離**：送往 LLM 的貼文資料以隨機 XML 標籤（如 `<untrusted_posts_8f3a>...</untrusted_posts_8f3a>`）包覆並跳脫同名標籤與控制字元；`custom_prompt` 限 `max_length=1500`、`top_n` 限 `1~50`；前端渲染 LLM Markdown 採用**純 DOM 白名單解析器**（只允許標題、清單、粗體、表格、`http/https` 連結，全部走 `textContent`）。

### 12.5 分析與 AI 端點規格 (`backend/routers/extensions.py`)

| Method | Path | 說明 | 請求 / 回應規格 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/analytics/stats` | 執行本地統計計算（免 API Key） | Query: `source_type` (`account`\|`trend`\|`replies`), `source_id` -> 回傳 §12.1 JSON |
| `POST` | `/api/analytics/export` | 匯出整合統計／圖表／AI 報告 | JSON: `{source_type, source_id, format: "xlsx"\|"html"\|"md"\|"json", llm_report_markdown?: str}` -> 檔案下載 |
| `GET` | `/api/analytics/llm/config` | 查詢目前 LLM 設定狀態 | 回傳 `{provider, model, base_url, is_local_ollama, has_api_key}`（絕不回傳明文 Key） |
| `POST` | `/api/analytics/llm/config` | 更新設定與純記憶體 API Key | JSON: `{provider, model, base_url?, is_local_ollama?: bool, api_key?, clear_key?: bool}` |
| `POST` | `/api/analytics/llm/analyze` | 發起背景 LLM 爆文或輿論分析 | JSON: `{source_type, source_id, analysis_mode: "viral"\|"sentiment", top_n?: int (1~50), custom_prompt?: str (<=1500)}` -> `202 Accepted` |
| `GET` | `/api/analytics/llm/status` | 查詢目前 LLM 分析進度與報告 | 回傳 `{llm_task_id, status: "idle"\|"running"\|"completed"\|"cancelled"\|"failed", report_markdown, error}` |
| `POST` | `/api/analytics/llm/cancel` | 取消進行中的 LLM 請求 | 冪等回傳 `200 OK` |

---

## 13. v3.0 務實分階段實作路線圖 (Phased Rollout)

1. **Phase 1 — 擴充掛載殼、圖表引擎與多工作表匯出基礎**
   - `backend/app.py` 掛載 `/static` 與 `extensions.py` 空殼（不動既有帳號路由，確保 `112` 項測試零破壞通過）；`scraper.py` 抽離共用攔截/捲動 helper；`exporter.py` 抽離多工作表 `_build_workbook_xlsx`；建立 `static/index.html` 頂部 4 分頁導覽殼與 `static/js/charts.js`（CSS 橫條、CSS 24×7 熱力矩陣、Canvas 折線/散點、SVG 環圈）。
2. **Phase 2 — 數據統計引擎與整合報表匯出（分頁 4 上半部）**
   - 實作 `analytics.py` 本地統計（立即可對現有帳號與貼文產生 6 種視覺化圖表）與 `POST /api/analytics/export`（多 Sheet Excel ＋ 離線圖表 HTML 報告 ＋ MD）。
3. **Phase 3 — 單篇脆文回應深度爬蟲（分頁 3）**
   - 實作 `replies_scraper.py`（`depth 1~2` + 硬上限熔斷 + 樹狀懶展開與四格式匯出）與貼文卡片「抓這篇回應 →」連動。
4. **Phase 4 — 趨勢關鍵字 Top 10（分頁 2）& 純記憶體 LLM 接入（分頁 4 下半部）＋ 打包發佈**
   - 實作 `trends_scraper.py`（官方趨勢攔截 ＋ 自訂關注關鍵字）、非同步 LLM 分析（Gemini / OpenAI-compatible / Ollama + 嚴格 SSRF/Prompt Injection 防護），更新 `build_exe.py` 並補齊測試與重新打包。


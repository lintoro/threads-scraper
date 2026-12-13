# 專案交接手冊與異機開發指南 (PROJECT_HANDOVER.md)

> **當前系統版本**：`v3.0.0`（Phase 1～4 全部完成）  
> **最後更新時間**：2026-12-13  
> **遠端倉庫**：`https://github.com/lintoro/threads-scraper`  
> **設計規格文件**：`docs/SDD_v3.md`（v3.1 EGM 審查定稿版）  
> **執行環境**：Windows 10/11、Python `>=3.11`（目前 `.venv` 為 3.13）+ `uv` + FastAPI + Playwright（調用本機 Chrome / Edge）  

本文件定義 **Threads 帳號貼文匯出工具 (`threads-scraper`)** 之完整系統架構、異機/換機接續開發 SOP、Web / CLI 操作、API 契約、單檔打包規格與安全邊界。

---

## 一、 異機 / 換機接續開發快速啟動指南 (New Machine Setup SOP)

若在另一台電腦接續開發或使用本專案，請依以下步驟配置：

### Step 1：安裝 `uv`、Git 與準備瀏覽器
1. 確認本機已安裝 **Google Chrome** 或 **Microsoft Edge**（Playwright 會優先調用系統瀏覽器，無需額外下載 Chromium）。
2. 若新電腦尚未安裝 `uv`（Windows PowerShell）：
   ```powershell
   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
   ```

### Step 2：從 GitHub 複製專案並同步虛擬環境
```powershell
cd D:\Github\ReactApp
git clone https://github.com/lintoro/threads-scraper.git
cd threads-scraper
uv sync
```
> 若為本機既有倉庫更新，請執行 `git pull origin main && uv sync`。

### Step 3：驗證環境與自動化測試
```powershell
uv run ruff check .
uv run pytest -q
```
預期結果：`All checks passed!` 與 `230 passed`。

### Step 3.5：v3.0.0 異地接續開發狀態摘要
- **最新提交**：`daf113a`（2026-12-13 晚間收工狀態）
- **今日完成項目**：
  1. `16c2baa`：修正 Windows 下 `exporter.py` `_atomic_write_text` 因防毒軟體/檔案總管預覽鎖定導致 `PermissionError [WinError 5]` 問題（加入 5 次重試與安全降級寫入，並補齊 2 項單元測試）。
  2. `265fced`：修正「洞察報告」切換不同帳號/關鍵字/貼文分類時，未重設上方 AI 深度分析面板與 `llmReportMarkdown` 導致匯出文不對題的問題。
  3. `daf113a`：AI 分析貼文數預設改為 `50`、手動輸入數字靜默鎖定上限 `100`，並支援輸入 `ALL`（跳出確認警告後進行全量分析）。
- **待辦事項**：
  - 另一台電腦執行 `git pull` 後可直接以 `uv run app.py` 測試上述新功能。
  - 待所有功能確認穩定後，再統一執行 `uv run python build_exe.py` 重新打包 `dist/ThreadsScraper.exe`（請先關閉執行中的舊版 EXE）。
- `v3.0.0` Phase 1～4 已全數完工並通過 `uv run ruff check .` 與 `228 passed` 自動化測試，且已完成實機測試：
  - **Phase 3（單篇回應深度爬蟲）**：支援標準 `/@帳號/post/代碼`、`/t/代碼` 與 `/share/代碼` 分享連結及轉址解析，支援 `top`/`recent`、`depth 1~2`、4 格式匯出與分頁 3 樹狀檢視（每頁 `30/50/100` 切換與快速跳頁）。
  - **Phase 4（趨勢關鍵字 & 非同步 LLM 分析）**：支援 `/search` 與首頁側邊欄「最新趨勢話題」DOM 擷取、自訂關鍵字局部更新；純記憶體 API Key（預設 `gemini-4-hydrogen`，亦支援 `openai_compatible` / 本機 Ollama）、SSRF 與 Prompt Injection 隔離、送 LLM 前低資訊口水／表情清洗、`auto`/`viral`/`sentiment`/`strategy`/`needs` 五種分析模式、分頁 4 頂端設定面板與下拉來源選單。
  - **單檔打包**：已透過 `uv run python build_exe.py` 產出 `dist/ThreadsScraper.exe`。

### Step 4：啟動 Web 儀表板並登入 Threads（每台新電腦僅需登入一次）
1. 雙擊 `一鍵抓取Threads.bat`，或於終端機執行：
   ```powershell
   uv run app.py
   ```
2. 瀏覽器自動開啟儀表板後，點擊「開啟 Threads 登入視窗」，於彈出的 Chrome/Edge 視窗完成登入（Cookie 自動保存於本機 `.browser_profile/`，不隨 Git 同步），完成後關閉該瀏覽器視窗即可。
3. （可選）亦可透過 CLI 進行手動登入與抓取：
   ```powershell
   uv run scrape_threads.py <username> --headed
   ```

---

## 二、 專案目錄與檔案架構

```text
threads-scraper/
├── .agents/rules/              # Agent 語言與資安規則
├── .browser_profile/           # [Git忽略] 本地 Chrome/Edge 登入態與 Cookie
├── .venv/                      # [Git忽略] uv 管理的 Python 虛擬環境
├── dist/                       # [Git忽略] PyInstaller 打包產出（ThreadsScraper.exe）
├── 收藏資料/                   # [Git忽略] 依帳號 ID 分類存放的匯出結果
│   └── <username>/
│       ├── threads_<username>.json
│       ├── threads_<username>.md
│       └── threads_<username>.html
├── backend/
│   ├── __init__.py
│   ├── app.py                  # FastAPI 後端、本機三層安全中介層、API 路由與 TaskState
│   ├── routers/
│   │   ├── __init__.py
│   │   └── extensions.py       # v3.0 擴充 API 路由（/api/analytics/* 等）
│   └── core/
│       ├── __init__.py
│       ├── config.py           # 路徑解析 (RESOURCE_DIR / BASE_DIR)、瀏覽器偵測與帳號/網址/關鍵字驗證
│       ├── scraper.py          # 非同步 async_playwright 爬蟲引擎與獨立互動登入
│       ├── analytics.py        # [v3.0 Phase 2] 免 API Key 本地統計引擎
│       └── exporter.py         # 原子寫檔、多工作表 Excel / 離線圖表報告與五格式匯出器
├── docs/
│   └── SDD_v3.md               # v3.0 完整系統設計文件（含 Phase 3 & 4 規格）
├── static/
│   ├── index.html              # 零外部依賴單頁式前端儀表板（4 分頁導覽）
│   └── js/
│       ├── charts.js           # [v3.0 Phase 1] 零 CDN 原生圖表引擎
│       └── extensions.js       # [v3.0 Phase 2] 分頁切換與統計視覺化互動邏輯
├── tests/
│   ├── conftest.py             # 隔離 DATA_DIR / BROWSER_PROFILE_DIR 與封鎖真實 Playwright
│   ├── test_exporter_and_validation.py
│   ├── test_scraper_parsing.py
│   ├── test_api.py
│   ├── test_v3_phase1.py       # [v3.0 Phase 1] 驗證器、多工作表 xlsx、/static 路由測試
│   └── test_v3_analytics.py    # [v3.0 Phase 2] 統計口徑、報表匯出與 API 測試
├── app.py                      # Web 服務與單檔執行檔入口（UTF-8、Proactor、單實例鎖）
├── build_exe.py                # PyInstaller 單檔打包腳本（產出 dist/ThreadsScraper.exe）
├── scrape_threads.py           # CLI 相容層（委派 backend.core.scraper）
├── exporter.py                 # CLI 相容層（委派 backend.core.exporter）
├── 一鍵抓取Threads.bat          # 薄層一鍵啟動入口（呼叫 uv run app.py）
├── pyproject.toml              # 專案依賴與開發工具設定
├── AGENTS.md                   # Agent 核心守則與踩坑防錯規範
├── README.md                   # 專案總覽與快速啟動
├── USER_MANUAL.md              # 終端使用者操作說明書
├── PROJECT_HANDOVER.md         # 本交接手冊
├── PROGRESS.md                 # 版本進度與已驗證功能清單
└── ISSUES_LOG.md               # 問題與除錯紀錄
```

---

## 三、 Web 啟動、API 契約、打包與測試指令

### 1. Web 儀表板啟動（開發態）
```powershell
uv run app.py
# 支援環境變數：APP_PORT=18080（指定優先 Port）、NO_BROWSER=1（不自動開瀏覽器）
```

### 2. 核心 API 端點摘要
- `GET /api/health`：檢查瀏覽器環境、`has_login_profile` 與 `is_busy`。
- `POST /api/auth/login`：開啟獨立互動式有頭瀏覽器視窗供登入。
- `POST /api/scrape`：啟動背景爬取任務（支援 `username`、`tabs`、`since`、`until`、`expand_threads`、`max_idle`、`headless=True`、`confirm_threshold=500`）。
- `POST /api/task/confirm`：回應達門檻暫停確認（`action`: `"continue"` | `"stop"` | `"reset"`）。
- `POST /api/task/cancel`：安全中斷任務並保存已擷取資料。
- `GET /api/status`：查詢即時進度、Log 與等待確認狀態（`waiting_confirm`）。
- `GET /api/accounts`、`GET /api/accounts/{username}`、`DELETE /api/accounts/{username}`：快取管理。
- `GET /api/accounts/{username}/export?format=json|md|html|csv|xlsx`：五格式串流／檔案下載匯出。

### 3. PyInstaller 單檔打包
```powershell
uv run python build_exe.py
```
- 產出：`dist/ThreadsScraper.exe`（不內嵌 Chromium、不含 `.browser_profile/` 與 `收藏資料/`，打包完成後自動清理 `build/` 與 `.spec`）。

### 4. 程式碼檢查與自動化測試
```powershell
uv run ruff check .
uv run pytest -q
```

---

## 四、 CLI 參數與相容說明

### 常用指令格式
```powershell
uv run scrape_threads.py <username> [--tabs threads,replies,media,reposts|all] [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--expand-threads] [--auto] [--headed]
```

| 參數 | 說明 |
| :--- | :--- |
| `username` | 目標 Threads 帳號 ID（可含或不含 `@`） |
| `--tabs` | 要爬取的分頁，逗號分隔：`threads`（串文）、`replies`（回覆）、`media`（影音內容連結）、`reposts`（轉發）或 `all` |
| `--since` | 起始日期 `YYYY-MM-DD`（台灣時間 `00:00:00`），捲動超過此日期會自動提早結束 |
| `--until` | 結束日期 `YYYY-MM-DD`（台灣時間 `23:59:59`），留空則抓到最新 |
| `--expand-threads` | 自動造訪作者自回串文起點，抓齊折疊續篇並合併為完整長文 |
| `--auto` | 跳過 `input()` 等待，直接開始擷取（搭配未加 `--headed` 時預設以無頭模式執行） |
| `--headed` | 顯示瀏覽器視窗（除錯或需要人工互動登入時使用） |

---

## 五、 資安與版控邊界檢查清單

每次 `git commit` 或 `git push` 前，請務必確認：
1. `git ls-files` 不包含 `.browser_profile/`、`.venv/`、`收藏資料/`、`threads_*`、`dist/`、`*.exe`。
2. 程式碼中無任何硬編碼帳號、密碼、Cookie 或 Token。
3. 不可修改 `AGENTS.md` 中的四大核心防錯契約（觸底回彈捲動、`reposts` 不過濾作者、`ProcessSingleton` 明確提示、Batch 禁 `for /f`）。

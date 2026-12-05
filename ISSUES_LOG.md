# 問題與除錯紀錄 (ISSUES_LOG.md)

---

### Issue #001：`.browser_profile` 被鎖定導致無法啟動瀏覽器
- **現象**：出現 `Failed to create a ProcessSingleton for your profile directory`，被原本寫死的 `except Exception` 誤報成找不到瀏覽器。
- **根因**：前次開啟的 Chrome 視窗尚未關閉，鎖定了 `.browser_profile` 單例檔案。
- **解法**：在 `launch_browser_context()` 中明確偵測 `ProcessSingleton` / `profile is already in use` 並直接拋出清楚的繁體中文提示（`BrowserProfileLockedError`）。

### Issue #002：已登入狀態下仍只抓到 19 篇即結束
- **現象**：帳號實際貼文遠超過 19 篇，但捲動 6 次後提前停止。
- **根因**：原本使用 `window.scrollBy(0, window.innerHeight * 1.8)`（約 1600px），但 Threads 載入一批貼文後 `scrollHeight` 會增加 20,000+ px，導致還沒滑到頁面底部觸發下一批 GraphQL 就先耗盡 `max_idle`。
- **解法**：改用 `window.scrollTo(0, document.body.scrollHeight)` 直接觸底，若未立即載入則回彈 `-400px` 再觸底重新觸發 `IntersectionObserver`。修正後實測成功抓出全部 57 篇。

### Issue #003：Windows `.bat` `for /f` 解析空欄位時發生位移
- **現象**：在批次檔使用 `for /f "delims=|"` 接收 PowerShell 回傳的 `id|since|until|expand`，當 `since` 或 `until` 留空時，Windows `for /f` 會將 `|||` 折疊成單一分隔符，導致後續參數錯位。
- **解法**：v1.0 先移至 PowerShell 陣列傳參；v2.0 已徹底以 Web 儀表板取代 `gui_launcher.ps1`，`一鍵抓取Threads.bat` 僅執行 `uv run app.py`，嚴禁使用 `for /f`。

### Issue #004：轉發 (`/reposts`) 分頁抓不到貼文
- **現象**：轉發分頁顯示的是他人發表的貼文，若套用目標帳號過濾會全數被排除。
- **解法**：在 `TAB_ROUTES` 為 `reposts` 設定 `filter_author: False`，並以 `category:id` 作為去重鍵，同時記錄原作者、原貼文連結與引用貼文連結。

### Issue #005：`extract_posts_from_json` 的 `reply_map` 作用域問題導致 `reply_to_url` 遺失
- **現象**：v2.0 重構測試時，發現 `replies` 分頁擷取的貼文物件 `reply_to_url` 恆為 `None`。
- **根因**：`reply_map: dict[str, str] = {}` 原宣告於遞迴函式 `walk(node)` 內部區域變數；外層處理 `thread_items` 寫入映射後，下一層遞迴進入 `build_post_record` 時 `reply_map` 被重新初始化為空字典。
- **解法**：將 `reply_map` 提升至 `extract_posts_from_json` 外層並改用 `setdefault` 保留首個 `parent_url`，已透過單元測試驗證修正。

### Issue #006：Windows `ProactorEventLoop` 與 `cp950` 主控台編碼衝突
- **現象**：在 Windows 環境下 `uvicorn` 預設事件迴圈可能導致 Playwright 子程序啟動失敗；同時繁中 Windows 預設 `cp950` 輸出含 Emoji 的 Log 時可能拋出 `UnicodeEncodeError`。
- **解法**：在 `app.py` 進入點與 CLI 入口最上方執行 `sys.stdout` / `sys.stderr.reconfigure(encoding="utf-8", errors="replace")`（判斷非 `None` 後執行），並在 `sys.platform == "win32"` 強制設定 `asyncio.WindowsProactorEventLoopPolicy()`。

### Issue #007：PyInstaller 單檔打包缺少 Playwright Driver 與 JS Runtime
- **現象**：僅打包 Python 套件時，獨立執行檔 `.exe` 執行 Playwright 會因找不到 `node.exe` 與 driver 而失敗。
- **解法**：在 `build_exe.py` 加入 `--collect-all playwright` 納入 Playwright driver 與 runtime（不內嵌 Chromium 瀏覽器），並搭配 `--add-data "static;static"` 與 `uvicorn` / `backend` `--hidden-import`，產出可獨立執行的 `dist/ThreadsScraper.exe`。

### Issue #008：服務關閉殘留孤兒 Chrome 造成下次 `ProcessSingleton` 鎖死
- **現象**：爬蟲或登入視窗進行中若強制關閉伺服器，背景開啟的 Chrome 進程可能殘留並持續鎖定 `.browser_profile/`。
- **解法**：在 `backend/core/scraper.py` 追蹤 `_active_contexts` 與 `_active_playwrights`，並於 FastAPI `lifespan` shutdown 階段設定取消事件且限時呼叫 `await close_active_browsers(timeout=3.0)` 強制清理。

### Issue #009：帳號名稱含句點（如 `rise.nishino`）時，快取清單看得到卻找不到資料
- **現象**：右側快取清單顯示 `@rise.nishino`（251 篇），但點擊「載入檢視」或「匯出」時回傳 404「找不到帳號 @rise.nishino 的快取資料」。
- **根因**：`save_all_formats()` 原先使用 `stem = output_base.with_suffix("")` 去除 `.json` 後，又對 `stem` 呼叫 `stem.with_suffix(".json")`，導致 `threads_rise.nishino` 中的 `.nishino` 被 `Path.with_suffix` 誤認為副檔名而覆寫為 `threads_rise.json`。`list_cached_accounts()` 以萬用字元 `threads_*.json` 讀得到，但 `load_account_payload()` 找 `threads_rise.nishino.json` 卻失敗。
- **解法**：`save_all_formats()` 改用字串基底組合 `.json` / `.md` / `.html`（不再對無副檔名 `stem` 呼叫 `with_suffix`）；同時於 `load_account_payload()` 加入 `_resolve_existing_account_json()` 向下相容已產出的舊截斷檔名。

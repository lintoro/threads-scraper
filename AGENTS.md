# 專案 Agent 行為與資安守則 (AGENTS.md)

## 核心資安守則 (Strict Security Policy)
1. **機密與登入態零追蹤**：`.browser_profile/`（含 Chrome/Threads 登入 Cookie 與 Session）、`.venv/`、`收藏資料/` 與 `threads_*` 產出檔案**嚴禁納入 Git 追蹤**。
2. **Git Commit 防護**：執行任何版控提交前，必須檢查 `git ls-files` 確保無任何敏感憑證或抓取內容被誤加。
3. **無硬編碼金鑰與無繞過機制**：本專案僅透過使用者自行於有頭瀏覽器（Headed Chrome/Edge）登入後讀取公開或可見內容，嚴禁加入任何繞過登入牆、CAPTCHA 或反爬蟲驗證的程式碼。
4. **語言規範**：所有說明、文件、註解與回覆必須遵守「繁體中文（台灣）」語言原則。

---

## ⚡ 核心踩坑教訓與架構防錯守則 (Critical Lessons Learned)

本專案在實作 Threads 爬蟲與 Windows 一鍵啟動工具時，已驗證並解決以下關鍵坑點，後續所有 Agent 與維護人員**必須嚴格遵守**：

### 1. 捲動分頁必須使用 `scrollTo(0, document.body.scrollHeight)`
- **陷阱**：Threads 每次 GraphQL 載入會讓 `scrollHeight` 暴增 20,000+ px，若使用固定視窗倍率 `scrollBy(0, innerHeight * 1.8)`，會因為連續數次捲動都還在頁面中段而觸發 `max_idle` 提前結束（只抓到 19 篇）。
- **規範**：必須直接捲動到底部 `window.scrollTo(0, document.body.scrollHeight)`，若無新資料則回彈 `-400px` 再觸底以觸發 `IntersectionObserver`。

### 2. `/reposts`（轉發）分頁不可過濾目標作者
- **陷阱**：在 `/@username/reposts` 分頁中，貼文物件的 `user.username` 是**原作者帳號**而非目標帳號，若套用 `author == target_username` 過濾會導致轉發分頁抓到 0 篇。
- **規範**：必須維持 `TAB_ROUTES["reposts"]["filter_author"] = False`，並以 `f"{category}:{id}"` 作為去重鍵，保留原作者與原貼文連結。

### 3. `.browser_profile` 單例鎖定 (`ProcessSingleton`)
- **陷阱**：若上一次 Chrome 未正常關閉或同時間開啟兩個實例，會拋出 `ProcessSingleton` 鎖定錯誤。
- **規範**：不得吞掉該錯誤，必須明確提示使用者關閉既有的 `.browser_profile` Chrome 視窗。

### 4. Windows Batch 嚴禁使用 `for /f` 解析字串，統一由 Web 入口啟動
- **陷阱**：`cmd.exe` 的 `for /f "delims=|"` 會將連續分隔符（如 `||`）合併成單一分隔符，導致空日期欄位錯位。
- **規範**：`一鍵抓取Threads.bat` 僅作為薄層入口執行 `uv run app.py`（`gui_launcher.ps1` 已於 v2.0 移除），嚴禁在 Batch 中使用 `for /f` 解析字串。

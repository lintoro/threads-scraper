# Threads 帳號貼文匯出與分析平台 使用說明書 (`USER_MANUAL.md`)

> **適用版本**：`v3.0.0`（四分頁整合平台：帳號備份 / 趨勢雷達 / 單篇回應樹 / 視覺化統計與 AI 深度分析）  
> **適用系統**：Windows 10 / 11（需預先安裝 Google Chrome 或 Microsoft Edge）

---

## 一、 系統簡介

本工具透過本機 **Google Chrome** 或 **Microsoft Edge** 搭配 Playwright 攔截 Threads SSR 與 GraphQL 資料流，提供完整的本機備份、趨勢追蹤、單篇回應深度擷取、免 API Key 數據視覺化圖表與純記憶體 AI 爆文／輿論分析。

### 核心特色
- **本機運算與嚴格資安**：登入 Cookie 僅存於本機 `.browser_profile/`，資料存於本機 `收藏資料/`；AI API Key **僅暫存於記憶體**（關閉或切換供應商即自動清空，不寫入磁碟）。
- **四大功能分頁**：帳號貼文抓取、趨勢關鍵字雷達、單篇回應深度爬蟲、數據視覺化 & AI 分析。
- **多格式匯出**：支援原生 Python 產出多工作表 `.xlsx`（含欄寬、超連結與防公式注入）、`.csv`（UTF-8 BOM）、`.md`、`.json` 與零 CDN 離線圖表 `.html` 報告。

---

## 二、 啟動方式

### 方式 A：單檔執行檔（免安裝 Python 環境）
1. 雙擊 `dist\ThreadsScraper.exe`（可搭配同目錄 `操作手冊.md`）。
2. 程式啟動後會開啟主控台視窗並自動開啟預設瀏覽器進入 **Web 儀表板**（`http://127.0.0.1:8000`，若 Port 被佔用會自動切換）。
3. 使用完畢請點擊右上角 **「安全關閉」** 按鈕，或於主控台按 `Ctrl + C` 結束。

### 方式 B：原始碼啟動（`uv` 環境）
```powershell
uv run app.py
# 或直接雙擊專案根目錄：一鍵抓取Threads.bat
```

---

## 三、 四大分頁功能總覽

### 1. 帳號貼文抓取（分頁 1）
- **首次登入**：點擊「開啟 Threads 登入視窗」完成一次登入後關閉該視窗即可突破未登入 19 篇限制。
- **參數設定**：支援 `threads` / `replies` / `media` / `reposts` 四分類、`since` / `until` 日期區間、`自動展開長串文`、`headless` 背景執行、空轉上限與 `confirm_threshold`（預設 500 則）暫停確認 Modal。
- **續傳與瀏覽**：支援「更新最新」與「接續舊文」智慧合併去重；貼文瀏覽區支援分類切換、搜尋高亮、排序、**每頁 `30 / 50 / 100` 篇切換與「跳至第幾頁」快速選單**，以及五格式匯出與跨分頁連動。

### 2. 趨勢關鍵字雷達（分頁 2）
- **官方趨勢 Top 10**：攔截 Threads `/search` 與首頁側邊欄「最新趨勢話題」（自動展開「顯示更多」）；若帳號未開放官方榜單，會明確標示並引導使用自訂關鍵字。
- **自訂關注關鍵字**：支援 `1~64` 字元關鍵字擷取前 `1~50` 篇熱門 (`top`) 或最新 (`recent`) 貼文，並於 `收藏資料/_trends/latest_trends.json` 分欄局部更新（不覆蓋其他排序或關鍵字）。

### 3. 單篇回應深度爬蟲（分頁 3）
- **支援多種連結格式**：標準連結（`https://www.threads.com/@帳號/post/代碼`）、短分享連結（`/share/代碼`、`/t/代碼`）及 App 複製夾帶文字的分享訊息，並支援自動轉址解析。
- **深度與風控**：支援 `熱門 (top)` / `最新 (recent)` 排序切換、`depth 1~2` 層級收斂（第 2 層最多造訪 30 串）、`max_replies` 限制與中斷 `partial: true` 存檔。
- **樹狀檢視**：支援搜尋、第 2 層子回覆懶展開、**每頁 `30 / 50 / 100` 則切換與快速跳頁**，以及 `json` / `md` / `csv` / `xlsx` 匯出。

### 4. 數據視覺化 & AI 爆文分析（分頁 4）
- **頂端 AI 設定面板**：支援 Google Gemini（預設 `gemini-4-hydrogen`，含 `gemini-4-neon`、`gemini-4-carbon`、`gemini-4-argon` 建議）與 OpenAI 相容／本機 Ollama（含 DNS + IP SSRF 防護）。
- **五種分析模式**：`auto`（智慧自動判斷・預設）、`viral`（爆文結構）、`sentiment`（輿論風向）、`strategy`（帳號定位與選題策略）、`needs`（受眾痛點與商機需求挖掘）。
- **送 AI 前語意清洗**：自動過濾純表情、過短口水短語與重複內容（不影響統計圖表母體）。
- **下拉來源選單 & 6 大圖表**：`account`、`trend`、`replies` 三種來源皆支援下拉選單自動帶入已存快取；免 API Key 即可產生 6 大圖表與 Top 10 排行，並匯出多工作表 `.xlsx` 與離線 `.html` 報告。

---

## 四、 CLI 命令列進階用法

```powershell
# 1. 互動模式（開啟瀏覽器視窗等待登入確認）
uv run scrape_threads.py <username> --headed

# 2. 全自動無頭模式
uv run scrape_threads.py <username> --tabs threads,replies,media,reposts --since 2026-01-01 --expand-threads --auto

# 3. 重新渲染既有 JSON 為 Markdown 與離線 HTML
uv run exporter.py 收藏資料\<username>\threads_<username>.json
```

---

## 五、 常見問題排解 (FAQ)

| 問題現象 | 可能原因 | 解決方式 |
| :--- | :--- | :--- |
| **只抓到約 19 篇就結束** | 尚未登入 Threads。 | 點擊「開啟 Threads 登入視窗」完成一次登入後再試。 |
| **提示 `.browser_profile` 被鎖定 (`ProcessSingleton`)** | 先前開啟的瀏覽器視窗尚未關閉。 | 關閉彈出的 Chrome / Edge 視窗後重試。 |
| **任務執行中其他按鈕無法點擊** | 系統於背景任務執行中鎖定寫入操作以防衝突。 | 等待完成或點擊「停止並儲存」後即可恢復。 |
| **AI 分析無回應或報錯** | 模型 ID 錯誤或未設定 API Key。 | 確認模型名稱（如 `gemini-4-hydrogen`）與金鑰，本機 Ollama 需勾選本機模式。 |

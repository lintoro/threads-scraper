# Threads 帳號貼文匯出工具 (`threads-scraper` v2.1.0)

使用本機 Google Chrome / Microsoft Edge 搭配 Playwright 攔截 Threads GraphQL / SSR 資料，提供 **Web 儀表板操作介面**、**CLI 工具** 與 **Windows 單檔執行檔**，並支援 **JSON、Markdown、Excel (`.xlsx`)、CSV（UTF-8 BOM）與離線 HTML 閱讀器** 五種格式匯出。

> **延伸閱讀**：
> - 一般使用者操作教學請見 [USER_MANUAL.md](USER_MANUAL.md)
> - 異地交接與開發接續指南請見 [PROJECT_HANDOVER.md](PROJECT_HANDOVER.md)
> - 開發進度與除錯紀錄請見 [PROGRESS.md](PROGRESS.md) 與 [ISSUES_LOG.md](ISSUES_LOG.md)

## 主要功能特色

- **預設無頭背景執行**：正式抓取預設採用無頭模式（`headless=True`），可隨時勾選「顯示瀏覽器視窗」或透過 CLI `--headed` 除錯觀察。
- **五大格式一鍵匯出**：內建 Python 標準庫 `zipfile` 產出標準 `.xlsx`（含欄寬、超連結與防公式注入保護），同時支援 JSON、Markdown、CSV 與單頁離線 HTML。
- **防呆與大量擷取保護**：
  - 未設定起始日期（`since`）前跳出貼心提醒，避免誤抓數千篇歷史貼文。
  - 累積擷取達設定門檻（預設 `500` 則）自動暫停並彈出確認視窗，可選擇「繼續抓取」、「停止並儲存目前結果」或「重設區間」。
- **本機資安隔離**：登入態保存於 `.browser_profile/`、產出資料存於 `收藏資料/`，兩者皆嚴格排除於 Git 追蹤與 `.exe` 打包之外。

## 執行方式

### 方式一：Web 儀表板（推薦）
1. **雙擊啟動**：直接雙擊 `一鍵抓取Threads.bat`（或打包後的 `dist\ThreadsScraper.exe`）。
2. **終端機啟動**：
   ```powershell
   uv run app.py
   ```
3. 啟動後會自動綁定本機 `127.0.0.1` 連接埠（預設 `8000`，被佔用時自動切換可用連接埠），待 `/api/health` 就緒後自動開啟預設瀏覽器。
4. 在 Web 儀表板即可完成：
   - 點擊「開啟 Threads 登入視窗」於獨立瀏覽器登入（登入態持久保存於 `.browser_profile/`）。
   - 設定帳號、四大分類（串文 / 回覆 / 影音內容 / 轉發）、日期區間、長串文展開與暫停門檻，監控即時進度與 Log，隨時「停止並儲存」。
   - 瀏覽快取帳號、搜尋高亮與排序，並一鍵下載 **JSON / Markdown / Excel (`.xlsx`) / CSV / 離線 HTML**。

### 方式二：CLI 相容指令
```powershell
# 全自動無頭模式（預設 headless）
uv run scrape_threads.py <username> --tabs threads,replies --since 2026-01-01 --expand-threads --auto

# 顯示瀏覽器視窗（除錯或手動登入）
uv run scrape_threads.py <username> --headed

# 重新渲染既有 JSON 為 Markdown / 離線 HTML
uv run exporter.py 收藏資料\<username>\threads_<username>.json
```

## 單檔打包

```powershell
uv run python build_exe.py
```
執行後會產出不含 `.browser_profile/` 與 `收藏資料/` 的獨立執行檔 `dist\ThreadsScraper.exe`。

## 程式碼檢查與測試

```powershell
uv run ruff check .
uv run pytest -q
```

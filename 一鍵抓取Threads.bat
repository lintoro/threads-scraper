@echo off
chcp 65001 >nul
cd /d "%~dp0"
uv run app.py
if errorlevel 1 (
    echo.
    echo [錯誤] 啟動失敗，請確認已安裝 uv 與專案依賴。
    pause
)

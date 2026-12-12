"""PyInstaller 單檔執行檔打包腳本（產出 dist/ThreadsScraper.exe）。"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _validate_build_inputs() -> None:
    """打包前安全檢核：確認靜態資源存在且命令與打包清單不含敏感目錄。"""
    required_static_files = (
        BASE_DIR / "static" / "index.html",
        BASE_DIR / "static" / "js" / "charts.js",
        BASE_DIR / "static" / "js" / "extensions.js",
    )
    for file_path in required_static_files:
        if not file_path.is_file():
            raise FileNotFoundError(f"找不到前端檔案：{file_path}")


def main() -> int:
    """呼叫 PyInstaller 建置不含登入態與抓取資料的單檔執行檔。"""
    _validate_build_inputs()

    dist_dir = BASE_DIR / "dist"
    build_dir = BASE_DIR / "build"
    spec_file = BASE_DIR / "ThreadsScraper.spec"
    old_exe = dist_dir / "ThreadsScraper.exe"

    # 僅清除舊執行檔與建置暫存，絕不觸碰 dist 內使用者可能保留的資料
    if old_exe.exists():
        old_exe.unlink()
    if build_dir.exists():
        shutil.rmtree(build_dir)
    if spec_file.exists():
        spec_file.unlink()

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--console",
        "--name",
        "ThreadsScraper",
        "--add-data",
        "static;static",
        "--collect-all",
        "playwright",
        "--collect-submodules",
        "backend",
        "--hidden-import",
        "httpx",
        "--hidden-import",
        "uvicorn.logging",
        "--hidden-import",
        "uvicorn.loops",
        "--hidden-import",
        "uvicorn.loops.auto",
        "--hidden-import",
        "uvicorn.protocols",
        "--hidden-import",
        "uvicorn.protocols.http",
        "--hidden-import",
        "uvicorn.protocols.http.auto",
        "--hidden-import",
        "uvicorn.protocols.websockets",
        "--hidden-import",
        "uvicorn.protocols.websockets.auto",
        "--hidden-import",
        "uvicorn.lifespan",
        "--hidden-import",
        "uvicorn.lifespan.on",
        "--hidden-import",
        "backend",
        "--hidden-import",
        "backend.app",
        "--hidden-import",
        "backend.core",
        "--hidden-import",
        "backend.core.config",
        "--hidden-import",
        "backend.core.scraper",
        "--hidden-import",
        "backend.core.exporter",
        "--exclude-module",
        "pytest",
        "--exclude-module",
        "ruff",
        "--exclude-module",
        "unittest",
        "--exclude-module",
        "pydoc",
        "--exclude-module",
        "doctest",
        "app.py",
    ]

    # 嚴格檢查打包參數絕不包含 .browser_profile 或 收藏資料
    joined_cmd = " ".join(cmd)
    for forbidden in (".browser_profile", "收藏資料"):
        if forbidden in joined_cmd:
            raise RuntimeError(f"安全檢核失敗：打包命令不可包含 {forbidden}")

    print("開始打包 ThreadsScraper.exe（已排除 .browser_profile、收藏資料與測試工具）...")
    proc = subprocess.run(cmd, check=False, cwd=str(BASE_DIR))
    if proc.returncode != 0:
        return proc.returncode

    exe_path = dist_dir / "ThreadsScraper.exe"
    if not exe_path.is_file():
        print("打包完成但找不到輸出檔 dist/ThreadsScraper.exe")
        return 1

    # 清理建置暫存 build/ 與 .spec，僅保留乾淨發佈物
    if build_dir.exists():
        shutil.rmtree(build_dir, ignore_errors=True)
    if spec_file.exists():
        spec_file.unlink(missing_ok=True)

    # 同步將使用者操作手冊複製到 dist/ 與主程式並排
    manual_src = BASE_DIR / "操作手冊.md"
    if manual_src.is_file():
        shutil.copy2(manual_src, dist_dir / "操作手冊.md")

    size_mb = exe_path.stat().st_size / (1024 * 1024)
    print(f"打包成功：{exe_path}（{size_mb:.1f} MB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

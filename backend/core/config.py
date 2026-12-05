"""路徑解析、時區設定、瀏覽器偵測與帳號安全驗證模組。"""

from __future__ import annotations

import contextlib
import os
import re
import sys
from datetime import timedelta, timezone
from pathlib import Path

IS_FROZEN = bool(getattr(sys, "frozen", False))

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
RESOURCE_DIR = (
    Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    if IS_FROZEN
    else _PROJECT_ROOT
)
BASE_DIR = Path(sys.executable).resolve().parent if IS_FROZEN else _PROJECT_ROOT

DATA_DIR = BASE_DIR / "收藏資料"
BROWSER_PROFILE_DIR = BASE_DIR / ".browser_profile"
TAIPEI_TZ = timezone(timedelta(hours=8))

_USERNAME_RE = re.compile(r"^[a-z0-9._]{1,30}$")
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def validate_username(raw: str) -> str:
    """正規化並嚴格驗證 Threads 帳號名稱，防範路徑遍歷與 Windows 保留字。"""
    if not isinstance(raw, str):
        raise ValueError("帳號名稱必須為字串")  # noqa: TRY004

    username = raw.strip().lstrip("@").strip().lower()
    if not username:
        raise ValueError("帳號名稱不可為空")
    if not _USERNAME_RE.match(username):
        raise ValueError("帳號名稱僅允許小寫英數字、句點 (.) 與底線 (_)，長度 1 至 30 字元")
    if username in {".", ".."} or ".." in username or username.endswith("."):
        raise ValueError("帳號名稱不可包含連續句點 (..) 或以句點結尾")

    stem = username.split(".", 1)[0].upper()
    if username.upper() in _WINDOWS_RESERVED_NAMES or stem in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"帳號名稱不可使用系統保留名稱：{username}")

    data_root = DATA_DIR.resolve()
    target_path = (DATA_DIR / username).resolve()
    if not target_path.is_relative_to(data_root):
        raise ValueError("帳號名稱包含不安全的路徑結構")

    return username


def detect_browsers() -> dict[str, bool]:
    """檢查本機 Windows 常見安裝路徑是否存在 Chrome 或 Edge（絕不啟動瀏覽器）。"""
    roots: list[Path] = []
    for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        val = os.environ.get(env_key)
        if val:
            roots.append(Path(val))
    for fallback in (r"C:\Program Files", r"C:\Program Files (x86)"):
        p = Path(fallback)
        if p not in roots:
            roots.append(p)

    chrome_rel = Path("Google") / "Chrome" / "Application" / "chrome.exe"
    msedge_rel = Path("Microsoft") / "Edge" / "Application" / "msedge.exe"

    return {
        "chrome": any((root / chrome_rel).is_file() for root in roots),
        "msedge": any((root / msedge_rel).is_file() for root in roots),
    }


def has_login_profile() -> bool:
    """檢查 .browser_profile 是否已有非空的 Chrome/Edge Cookies 檔案。"""
    candidates = (
        BROWSER_PROFILE_DIR / "Default" / "Network" / "Cookies",
        BROWSER_PROFILE_DIR / "Default" / "Cookies",
    )
    for cookie_path in candidates:
        try:
            if cookie_path.is_file() and cookie_path.stat().st_size > 0:
                return True
        except OSError:
            continue
    return False


def configure_console_utf8() -> None:
    """避免 Windows cp950 主控台輸出 Unicode 時發生編碼錯誤。"""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            with contextlib.suppress(OSError, AttributeError, ValueError):
                stream.reconfigure(encoding="utf-8", errors="replace")

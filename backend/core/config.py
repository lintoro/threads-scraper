"""路徑解析、時區設定、瀏覽器偵測與帳號安全驗證模組。"""

from __future__ import annotations

import contextlib
import os
import re
import sys
import urllib.parse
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
TRENDS_DIR = DATA_DIR / "_trends"
REPLIES_DIR = DATA_DIR / "_replies"
BROWSER_PROFILE_DIR = BASE_DIR / ".browser_profile"
TAIPEI_TZ = timezone(timedelta(hours=8))

_USERNAME_RE = re.compile(r"^[a-z0-9._]{1,30}$")
_POST_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{4,32}$")
_ALLOWED_THREADS_HOSTS = frozenset(
    {
        "www.threads.com",
        "threads.com",
        "www.threads.net",
        "threads.net",
    }
)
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


def get_trends_dir() -> Path:
    """依目前 DATA_DIR 動態計算趨勢快取目錄，確保測試 monkeypatch 時正確隔離。"""
    return DATA_DIR / "_trends"


def get_replies_dir() -> Path:
    """依目前 DATA_DIR 動態計算單篇回應快取目錄，確保測試 monkeypatch 時正確隔離。"""
    return DATA_DIR / "_replies"


def validate_post_code(code: str) -> str:
    """嚴格驗證 Threads 貼文短代碼，防範路徑遍歷與系統保留名稱。"""
    if not isinstance(code, str):
        raise ValueError("貼文代碼必須為字串")  # noqa: TRY004
    if not code:
        raise ValueError("貼文代碼不可為空")
    if not _POST_CODE_RE.fullmatch(code):
        raise ValueError("貼文代碼僅允許英數字、底線 (_) 與連字號 (-)，長度 4 至 32 字元")
    if code.upper() in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"貼文代碼不可使用系統保留名稱：{code}")

    replies_root = get_replies_dir().resolve()
    target_path = (get_replies_dir() / code).resolve()
    if not target_path.is_relative_to(replies_root) or target_path == replies_root:
        raise ValueError("貼文代碼包含不安全的路徑結構")

    return code


_THREADS_SHARE_URL_RE = re.compile(
    r"https?://(?:www\.)?threads\.(?:com|net)/[^\s<>\"'\\]+",
    re.IGNORECASE,
)


def validate_post_url(raw: str) -> tuple[str, str, str]:
    """驗證並正規化 Threads 貼文連結（支援標準網址、/t/ 短分享連結與分享文字夾帶連結）。"""
    if not isinstance(raw, str):
        raise ValueError("貼文連結必須為字串")  # noqa: TRY004

    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("貼文連結不可為空")
    if "\\" in cleaned or any((ord(ch) < 32 and ch not in ("\r", "\n", "\t")) or ord(ch) == 127 for ch in cleaned):
        raise ValueError("貼文連結包含非法反斜線或控制字元")

    # 支援從 Threads App 複製的分享文字中自動擷取網址
    if any(ch.isspace() for ch in cleaned):
        matched = _THREADS_SHARE_URL_RE.search(cleaned)
        if not matched:
            raise ValueError("貼文連結包含非法空白，或未偵測到有效的 threads.com / threads.net 網址")
        cleaned = matched.group(0).rstrip(".,;:!?)\"'」』】")

    # 支援省略 https:// 的複製網址（例如 www.threads.com/@user/post/CODE）
    if re.match(r"^(?:www\.)?threads\.(?:com|net)/", cleaned, re.IGNORECASE):
        cleaned = f"https://{cleaned}"

    parsed = urllib.parse.urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("https", "http"):
        raise ValueError("貼文連結必須使用 https:// 或 http:// 協定")
    if parsed.username is not None or parsed.password is not None or parsed.port is not None:
        raise ValueError("貼文連結不可包含帳號密碼或自訂連接埠")

    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_THREADS_HOSTS or parsed.netloc.lower() not in _ALLOWED_THREADS_HOSTS:
        raise ValueError("貼文連結網域必須為 threads.com 或 threads.net")

    unquoted_path = urllib.parse.unquote(parsed.path)
    if ".." in unquoted_path or "\\" in unquoted_path:
        raise ValueError("貼文連結路徑包含不安全的結構")

    normalized_path = parsed.path.rstrip("/")
    parts = normalized_path.split("/")

    # 支援短分享連結格式：https://www.threads.com/t/貼文代碼 或 https://www.threads.com/share/貼文代碼
    if len(parts) >= 3 and parts[0] == "" and parts[1] in ("t", "share"):
        post_code = validate_post_code(parts[2])
        canonical_url = f"https://www.threads.com/{parts[1]}/{post_code}"
        return "", post_code, canonical_url

    # 支援標準格式：/@帳號/post/貼文代碼（允許尾端附帶 /media 等子路徑）
    if len(parts) < 4 or parts[0] != "" or not parts[1].startswith("@") or parts[2] != "post":
        raise ValueError(
            "貼文連結格式錯誤，支援 https://www.threads.com/@帳號/post/代碼 或 https://www.threads.com/t/代碼"
        )

    raw_user = parts[1][1:]
    if not raw_user or raw_user.startswith("@"):
        raise ValueError("貼文連結中的帳號名稱格式無效")
    raw_code = parts[3]

    username = validate_username(raw_user)
    post_code = validate_post_code(raw_code)
    canonical_url = f"https://www.threads.com/@{username}/post/{post_code}"
    return username, post_code, canonical_url


def validate_keyword(raw: str) -> str:
    """驗證趨勢或搜尋關鍵字：去除前後空白、拒絕控制字元與路徑符號、限制 1 至 64 字元。"""
    if not isinstance(raw, str):
        raise ValueError("關鍵字必須為字串")  # noqa: TRY004
    if any(ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F for ch in raw):
        raise ValueError("關鍵字不可包含控制字元或換行符號")

    keyword = raw.strip()
    if not keyword:
        raise ValueError("關鍵字不可為空")
    if len(keyword) > 64:
        raise ValueError("關鍵字長度不可超過 64 字元")
    if "/" in keyword or "\\" in keyword or ".." in keyword:
        raise ValueError("關鍵字不可包含路徑字元（/、\\ 或 ..）")

    return keyword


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

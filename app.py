"""Threads 帳號貼文匯出工具 v2.0 單檔執行檔與 Web 服務進入點。"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

# Console UTF-8 防呆：避免繁中 Windows cp950 遇 Emoji 或特殊字元輸出時拋出 UnicodeEncodeError
if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr is not None and hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# Windows 上 Playwright 啟動瀏覽器子程序需要 ProactorEventLoop
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

import uvicorn

from backend.app import app as fastapi_app
from backend.app import register_uvicorn_server
from backend.core import config

_MUTEX_NAME = "Local\\ThreadsScraperSingleInstanceMutex"
_ERROR_ALREADY_EXISTS = 183


class _SingleInstanceGuard:
    """透過 Windows Named Mutex 與 .app.lock 防止連點重複啟動多個實例。"""

    def __init__(self, lock_file: Path) -> None:
        self._lock_file = lock_file
        self._mutex_handle: Any = None
        self.already_running = False

    def acquire(self) -> bool:
        """嘗試取得單實例鎖定；若已有實例運行則回傳 False。"""
        if sys.platform == "win32":
            kernel32 = ctypes.windll.kernel32
            kernel32.SetLastError(0)
            handle = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
            last_err = kernel32.GetLastError()
            if handle:
                self._mutex_handle = handle
                if last_err == _ERROR_ALREADY_EXISTS:
                    self.already_running = True
                    return False
                return True
        return not self._lock_file.exists()

    def read_existing_url(self) -> str | None:
        """從 .app.lock 讀取既有實例的監聽網址。"""
        try:
            if not self._lock_file.is_file():
                return None
            data = json.loads(self._lock_file.read_text(encoding="utf-8"))
            url = data.get("url")
            return str(url) if isinstance(url, str) and url.startswith("http://127.0.0.1:") else None
        except (OSError, ValueError):
            return None

    def write_lock_info(self, url: str) -> None:
        """寫入目前實例 PID 與網址至 .app.lock。"""
        payload = {"pid": os.getpid(), "url": url}
        self._lock_file.parent.mkdir(parents=True, exist_ok=True)
        self._lock_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def release(self) -> None:
        """釋放鎖定檔與 Named Mutex。"""
        if not self.already_running:
            try:
                if self._lock_file.exists():
                    self._lock_file.unlink()
            except OSError:
                pass
        if sys.platform == "win32" and self._mutex_handle:
            try:
                ctypes.windll.kernel32.CloseHandle(self._mutex_handle)
            except OSError:
                self._mutex_handle = None
            else:
                self._mutex_handle = None


def _bind_local_socket(host: str = "127.0.0.1", preferred_port: int = 8000) -> tuple[socket.socket, int]:
    """優先綁定指定 Port（預設 8000），若被佔用則交由作業系統分配可用 Port。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((host, preferred_port))
        sock.listen(128)
        return sock, int(sock.getsockname()[1])
    except OSError:
        sock.close()

    fallback_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    fallback_sock.bind((host, 0))
    fallback_sock.listen(128)
    return fallback_sock, int(fallback_sock.getsockname()[1])


def _wait_health_and_open_browser(url: str, stop_event: threading.Event) -> None:
    """背景輪詢 /api/health 回傳 200 後自動開啟預設瀏覽器。"""
    health_url = f"{url}/api/health"
    for _ in range(80):
        if stop_event.is_set():
            return
        try:
            req = urllib.request.Request(health_url, method="GET")
            with urllib.request.urlopen(req, timeout=1.0) as resp:
                if resp.status == 200:
                    webbrowser.open(url)
                    return
        except (urllib.error.URLError, OSError, TimeoutError):
            pass
        time.sleep(0.25)


def main() -> None:
    """程式進入點：執行單實例檢查、綁定本機 Port、啟動 Uvicorn 並開啟 Web UI。"""
    lock_path = config.BASE_DIR / ".app.lock"
    guard = _SingleInstanceGuard(lock_path)
    no_browser = os.getenv("NO_BROWSER", "").strip().lower() in ("1", "true", "yes")

    if not guard.acquire():
        existing_url = guard.read_existing_url()
        print("偵測到 Threads 匯出工具已在執行中。", flush=True)
        if existing_url:
            print(f"既有服務網址：{existing_url}", flush=True)
            if not no_browser:
                webbrowser.open(existing_url)
        guard.release()
        return

    host = "127.0.0.1"
    env_port = os.getenv("APP_PORT", "").strip()
    preferred_port = int(env_port) if env_port.isdigit() and 0 < int(env_port) <= 65535 else 8000

    bound_socket, port = _bind_local_socket(host, preferred_port)
    url = f"http://{host}:{port}"
    guard.write_lock_info(url)

    print("==========================================", flush=True)
    print("  Threads 帳號貼文匯出工具 v2.0 啟動中", flush=True)
    print(f"  本機儀表板網址：{url}", flush=True)
    print("  安全模式：僅限本機 127.0.0.1 存取", flush=True)
    print("==========================================", flush=True)

    stop_event = threading.Event()
    if not no_browser:
        threading.Thread(
            target=_wait_health_and_open_browser,
            args=(url, stop_event),
            daemon=True,
        ).start()

    server = uvicorn.Server(
        uvicorn.Config(
            fastapi_app,
            host=host,
            port=port,
            workers=1,
            log_level="info",
        )
    )
    register_uvicorn_server(server)
    try:
        server.run(sockets=[bound_socket])
    finally:
        register_uvicorn_server(None)
        stop_event.set()
        try:
            bound_socket.close()
        except OSError:
            pass
        guard.release()


if __name__ == "__main__":
    main()

"""vid2api 同款 VNC 桌面：每个 Google profile 独立 Xvfb + fluxbox + x11vnc。

移植自 vid2api app/browser_login.py 的 LoginDesktop（同步版，适配本项目
Playwright sync 在工作线程里运行）：

- Xvfb 用 ``-displayfd 1`` 让系统分配空闲显示号，不抢共享 :99；
- x11vnc 只监听 127.0.0.1 随机端口 + 随机密码（passwdfile 0600），
  不裸开公网端口；对外只经已鉴权的同源 noVNC 网关（api/google_browser.py）；
- 浏览器 headed 跑在这个显示上，VNC 看到的是真实画面且可交互；
- 组件缺失（本地开发无 Xvfb/x11vnc/fluxbox/noVNC）时 available() 为
  False，调用方回退原 headless 行为。
"""
from __future__ import annotations

import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

SCREEN = "1280x800x24"
NOVNC_RFB = Path("/usr/share/novnc/core/rfb.js")


def desktop_available() -> bool:
    if os.name != "posix":
        return False
    if os.environ.get("GOOGLE_VNC_DISABLED", "").strip() in {"1", "true", "yes"}:
        return False
    return all(shutil.which(cmd) for cmd in ("Xvfb", "x11vnc", "fluxbox")) and NOVNC_RFB.is_file()


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


class GoogleDesktop:
    """一个 profile 的私有 X/VNC 桌面（vid2api LoginDesktop 同步版）。"""

    def __init__(self) -> None:
        self.processes: list[subprocess.Popen] = []
        self.display: str | None = None
        self.vnc_port: int | None = None
        self.password: str | None = None
        self._folder: tempfile.TemporaryDirectory | None = None

    def _spawn(self, *args: str, **kwargs) -> subprocess.Popen:
        process = subprocess.Popen(args, stderr=subprocess.DEVNULL, **kwargs)
        self.processes.append(process)
        return process

    def start(self) -> str:
        """启动桌面，返回 DISPLAY（如 ':100'）。失败抛 RuntimeError 并清理。"""
        try:
            self._folder = tempfile.TemporaryDirectory(prefix="google-vnc-")
            # RFB 协议只读前 8 字符（vid2api 同款 token_urlsafe(6)）
            self.password = secrets.token_urlsafe(6)
            password_file = Path(self._folder.name) / "vnc-password"
            password_file.write_text(self.password + "\n", encoding="ascii")
            password_file.chmod(0o600)
            xvfb = self._spawn(
                "Xvfb", "-displayfd", "1", "-screen", "0", SCREEN,
                "-nolisten", "tcp", "-ac", stdout=subprocess.PIPE,
            )
            assert xvfb.stdout is not None
            number = xvfb.stdout.readline().decode().strip()
            if not number.isdigit() or xvfb.poll() is not None:
                raise RuntimeError("Xvfb 未能启动")
            self.display = ":" + number
            env = {**os.environ, "DISPLAY": self.display}
            self._spawn("fluxbox", env=env, stdout=subprocess.DEVNULL)
            self.vnc_port = _free_port()
            self._spawn(
                "x11vnc", "-display", self.display, "-rfbport", str(self.vnc_port),
                "-listen", "127.0.0.1", "-localhost", "-no6", "-forever", "-shared",
                "-passwdfile", str(password_file), "-norc", "-noremote", "-nocmds",
                "-novncconnect", "-quiet", stdout=subprocess.DEVNULL, env=env,
            )
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", self.vnc_port), timeout=1) as conn:
                        if conn.recv(12).startswith(b"RFB "):
                            return self.display
                except OSError:
                    time.sleep(0.1)
            raise RuntimeError("x11vnc 未能启动")
        except Exception:
            self.close()
            raise

    def alive(self) -> bool:
        return bool(self.processes) and all(p.poll() is None for p in self.processes)

    def close(self) -> None:
        for process in reversed(self.processes):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            else:
                process.wait()
        self.processes.clear()
        if self._folder:
            self._folder.cleanup()
            self._folder = None
        self.password = None
        self.vnc_port = None
        self.display = None


# ---------------------------------------------------------------------------
# 运行中桌面注册表：profile_key -> 会话（ticket 供 noVNC 网关校验，
# 对应 vid2api BrowserLoginManager 的 active lease；这里自动化可并发
# 多账号，故按 profile 各一份会话而非全局单 lease）。
# ---------------------------------------------------------------------------

_registry_lock = threading.Lock()
_sessions: dict[str, dict] = {}


def register_session(key: str, email: str, desktop: GoogleDesktop) -> dict:
    session = {
        "key": key,
        "email": email,
        "desktop": desktop,
        "ticket": secrets.token_urlsafe(32),
        "started_at": time.monotonic(),
    }
    with _registry_lock:
        _sessions[key] = session
    return session


def unregister_session(key: str, desktop: GoogleDesktop | None = None) -> None:
    with _registry_lock:
        current = _sessions.get(key)
        if current and (desktop is None or current["desktop"] is desktop):
            _sessions.pop(key, None)


def session_for_key(key: str) -> dict | None:
    with _registry_lock:
        session = _sessions.get(key)
    if session and session["desktop"].alive():
        return session
    return None


def session_for_ticket(ticket: str | None) -> dict | None:
    if not ticket:
        return None
    with _registry_lock:
        sessions = list(_sessions.values())
    for session in sessions:
        if secrets.compare_digest(session["ticket"], ticket) and session["desktop"].alive():
            return session
    return None

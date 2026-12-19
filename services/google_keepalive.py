"""Background keepalive for Google authorized-email profiles.

周期性扫描 platform="google" 且已有持久 profile 的账号，距上次保活超过
google_keepalive_interval_seconds（默认 6 小时）时，用同一 profile 打开
myaccount/Gmail 刷新会话；会话失效且 google_keepalive_relogin=true 时
自动用保存的密码重登。串行执行，避免多个 profile 浏览器同时抢资源。
"""
from __future__ import annotations

import threading
import time


class GoogleKeepaliveWorker:
    def __init__(self) -> None:
        self._running = False
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._thread = threading.Thread(target=self._loop, daemon=True, name="google-keepalive")
            self._thread.start()
            print("[GoogleKeepalive] 已启动")

    def stop(self) -> None:
        with self._lock:
            self._running = False
        print("[GoogleKeepalive] 停止中")

    def _is_running(self) -> bool:
        with self._lock:
            return self._running

    def _sleep(self, seconds: int) -> None:
        deadline = time.time() + max(1, int(seconds))
        while time.time() < deadline:
            if not self._is_running():
                return
            time.sleep(min(1, max(0, deadline - time.time())))

    def run_once(self, log_fn=print) -> list[dict]:
        """跑一轮到期保活（可单测/手动触发），返回每个账号的结果。"""
        from application.google_accounts import GoogleAccountsService
        from core.google_profile import GoogleProfileConfig

        config = GoogleProfileConfig.from_store()
        if not config.keepalive_enabled:
            return []
        service = GoogleAccountsService()
        results = []
        for account_id in service.due_keepalive_account_ids(config):
            if not self._is_running() and self._thread is not None:
                break
            try:
                result = service.keepalive_account(
                    account_id, log_fn=lambda m: log_fn(f"[GoogleKeepalive] {m}")
                )
            except Exception as exc:
                result = {"ok": False, "account_id": account_id, "message": str(exc)}
                log_fn(f"[GoogleKeepalive] account {account_id} failed: {exc}")
            results.append(result)
        return results

    def _loop(self) -> None:
        self._sleep(30)
        while self._is_running():
            try:
                self.run_once()
            except Exception as exc:
                print(f"[GoogleKeepalive] scan failed: {exc}")
            self._sleep(300)


google_keepalive_worker = GoogleKeepaliveWorker()

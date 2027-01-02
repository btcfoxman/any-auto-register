"""2026-12-31 pre35 大量任务报错的回归测试。

覆盖：SQLite WAL/busy_timeout、Google 保活失败退避、Freebeat
终止性错误（401 被踢 / Verification failed）不再同 token 重试。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text
from sqlmodel import create_engine


def test_sqlite_engine_uses_wal_and_busy_timeout(tmp_path):
    from core.db import _configure_sqlite_engine, _sqlite_connect_args

    url = f"sqlite:///{tmp_path / 'probe.db'}"
    engine = create_engine(url, connect_args=_sqlite_connect_args(url))
    _configure_sqlite_engine(engine)
    with engine.connect() as conn:
        assert conn.execute(text("PRAGMA journal_mode")).scalar() == "wal"
        assert conn.execute(text("PRAGMA busy_timeout")).scalar() == 30000
    engine.dispose()


def test_keepalive_due_backs_off_after_failures():
    from application.google_accounts import GoogleAccountsService

    now = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
    interval = 6 * 3600

    # 从未保活：到期
    assert GoogleAccountsService._keepalive_due({}, now, interval) is True
    # 成功后未到间隔：不到期
    recent = (now - timedelta(hours=1)).isoformat()
    assert GoogleAccountsService._keepalive_due(
        {"google_last_keepalive_at": recent}, now, interval
    ) is False
    # 失败后 5 分钟扫描：不再到期（旧逻辑每轮都重试刷屏）
    assert GoogleAccountsService._keepalive_due(
        {
            "google_keepalive_failures": 1,
            "google_last_keepalive_attempt_at": (now - timedelta(minutes=5)).isoformat(),
        },
        now,
        interval,
    ) is False
    # 连续失败 >=3 次：24 小时内不重试，超过后重试一次
    assert GoogleAccountsService._keepalive_due(
        {
            "google_keepalive_failures": 3,
            "google_last_keepalive_attempt_at": (now - timedelta(hours=12)).isoformat(),
        },
        now,
        interval,
    ) is False
    assert GoogleAccountsService._keepalive_due(
        {
            "google_keepalive_failures": 3,
            "google_last_keepalive_attempt_at": (now - timedelta(hours=25)).isoformat(),
        },
        now,
        interval,
    ) is True


def test_terminal_freebeat_error_classification():
    from platforms.freebeat.core import is_terminal_freebeat_error

    assert is_terminal_freebeat_error(
        'Freebeat findCredits failed: HTTP 401 {"code":401,"msg":'
        '"Your account is logged in an another device, you have been logged out."}'
    )
    assert is_terminal_freebeat_error(
        "Freebeat signin/submit rejected: code=-1 msg=Verification failed, please try again."
    )
    assert not is_terminal_freebeat_error("Freebeat findCredits failed: HTTP 502 bad gateway")
    assert not is_terminal_freebeat_error("connection timed out")


def test_clear_stale_profile_lock_from_previous_container(tmp_path):
    import os

    from core.google_cdp import clear_stale_profile_lock

    # 上一个容器留下的锁：hostname 不同 -> 清除
    os.symlink("ad8fe71df1fc-1802", tmp_path / "SingletonLock")
    (tmp_path / "SingletonCookie").write_text("x")
    assert clear_stale_profile_lock(tmp_path, hostname="newcontainer") is True
    assert not (tmp_path / "SingletonLock").is_symlink()
    assert not (tmp_path / "SingletonCookie").exists()


def test_clear_stale_profile_lock_keeps_live_local_lock(tmp_path):
    import os

    from core.google_cdp import clear_stale_profile_lock

    os.symlink("thishost-1234", tmp_path / "SingletonLock")
    # 本机 pid 仍存活：不碰，profile 确实被占用
    assert clear_stale_profile_lock(
        tmp_path, hostname="thishost", pid_alive=lambda pid: True
    ) is False
    assert (tmp_path / "SingletonLock").is_symlink()
    # 本机 pid 已退出：清除
    assert clear_stale_profile_lock(
        tmp_path, hostname="thishost", pid_alive=lambda pid: False
    ) is True
    assert not (tmp_path / "SingletonLock").is_symlink()


def test_promo_close_candidate_excludes_offscreen_footer_icon():
    from core.google_profile import pick_promo_close_candidate

    # pre35 实测：页脚图标 y=11966 被当关闭 X 连点 5 次
    footer = {"label": "", "x": 886, "y": 11966, "w": 32, "h": 32}
    assert pick_promo_close_candidate([footer]) is None
    assert pick_promo_close_candidate([footer], viewport=(1280, 800)) is None
    real = {"label": "", "x": 1100, "y": 90, "w": 32, "h": 32}
    assert pick_promo_close_candidate([footer, real], viewport=(1280, 800)) is real


def test_callback_error_text_detection():
    from core.google_profile import is_callback_error_text

    assert is_callback_error_text(
        "Please refresh and try again\nUnable to complete the request. "
        "Please try again later.\nSign in with Google"
    )
    assert not is_callback_error_text("Welcome back, loading your workspace")


def _bare_freebeat_client():
    from platforms.freebeat.core import FreebeatClient

    client = object.__new__(FreebeatClient)
    client._log = lambda *_args, **_kw: None
    return client


def test_daily_sign_in_does_not_retry_verification_failure():
    client = _bare_freebeat_client()
    calls = {"n": 0}

    def submit(_token):
        calls["n"] += 1
        raise RuntimeError(
            "Freebeat signin/submit rejected: code=-1 "
            "msg=Verification failed, please try again."
        )

    client.signin_submit = submit
    with pytest.raises(RuntimeError, match="Verification failed"):
        client.daily_sign_in(
            "token",
            retry_attempts=3,
            retry_delay_seconds=0,
            before_status={"data": {"canSignIn": True}},
        )
    assert calls["n"] == 1


def test_credits_refresh_does_not_retry_logged_out_session():
    client = _bare_freebeat_client()
    calls = {"n": 0}

    def fetch(_token, *, timeout_seconds=None):
        calls["n"] += 1
        raise RuntimeError(
            'Freebeat findCredits failed: HTTP 401 {"code":401,"msg":'
            '"Your account is logged in an another device, you have been logged out."}'
        )

    client.fetch_account_state = fetch
    with pytest.raises(RuntimeError, match="another device"):
        client.fetch_account_state_after_reward(
            "token", attempts=3, interval_seconds=0
        )
    assert calls["n"] == 1


def test_freebeat_stored_token_status_and_clear_storage():
    from core.google_profile import (
        _clear_site_web_storage,
        _freebeat_stored_token_status,
    )

    class FakePage:
        def __init__(self, status):
            self.status = status
            self.scripts = []

        def evaluate(self, script, arg=None):
            self.scripts.append(script)
            return self.status

    assert _freebeat_stored_token_status(FakePage(401), "tok") == 401
    assert _freebeat_stored_token_status(FakePage(200), "tok") == 200

    class BoomPage:
        def evaluate(self, script, arg=None):
            raise RuntimeError("cdp closed")

    assert _freebeat_stored_token_status(BoomPage(), "tok") == 0
    page = FakePage(0)
    _clear_site_web_storage(page)
    assert "localStorage.clear" in page.scripts[0]

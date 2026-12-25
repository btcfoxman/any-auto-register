"""代理 IP 轮换：手动切换 + CF 未通过自动换 IP 重试。"""
from __future__ import annotations

import pytest

from application.google_accounts import GoogleAccountsService
from core.db import AccountModel
from core.google_profile import GoogleProfileConfig

CURRENT = "http://user:pass@10.0.0.1:8080"
NEW = "http://user:pass@10.0.0.2:8080"


def _service(current=CURRENT, downstream=("freebeat",)):
    svc = GoogleAccountsService.__new__(GoogleAccountsService)
    saved: dict[int, dict] = {}
    svc.accounts = type("A", (), {
        "get_account": staticmethod(lambda _id: {"overview": {"google_proxy_url": current}}),
        "update_account": staticmethod(lambda _id, cmd: saved.setdefault(int(_id), {}).update(cmd.overview or {})),
    })()
    svc._get_model = lambda _id: AccountModel(id=7, platform="google", email="a@gmail.com", password="pw")
    svc._find = lambda email, platform="google": (
        AccountModel(id=11, platform=platform, email=email) if platform in downstream else None
    )
    return svc, saved


def test_rotate_prefers_dynamic_and_syncs_downstream(monkeypatch):
    svc, saved = _service()
    monkeypatch.setattr("core.proxy_providers.get_dynamic_proxy", lambda extra=None: NEW)
    failed = []
    monkeypatch.setattr("core.proxy_pool.proxy_pool.report_fail", lambda url: failed.append(url))
    result = svc.rotate_proxy(7, log_fn=lambda *_: None)
    assert result["ok"] and result["source"] == "动态代理 provider"
    assert NEW not in str(result) and CURRENT not in str(result)  # 脱敏
    assert saved[7]["google_proxy_url"] == NEW
    assert saved[11]["proxy_url"] == NEW and saved[11]["google_proxy_url"] == NEW
    assert failed == [CURRENT]


def test_rotate_pool_excludes_current(monkeypatch):
    svc, saved = _service()
    monkeypatch.setattr("core.proxy_providers.get_dynamic_proxy", lambda extra=None: None)
    seen_exclude = []
    def fake_get_next(region="", exclude=None):
        seen_exclude.append(set(exclude or []))
        return NEW
    monkeypatch.setattr("core.proxy_pool.proxy_pool.get_next", fake_get_next)
    monkeypatch.setattr("core.proxy_pool.proxy_pool.report_fail", lambda url: None)
    result = svc.rotate_proxy(7, log_fn=lambda *_: None)
    assert result["source"] == "静态代理池"
    assert saved[7]["google_proxy_url"] == NEW
    assert seen_exclude == [{CURRENT}]  # 排除当前后负载均衡选最少


def test_rotate_no_new_proxy_errors(monkeypatch):
    svc, saved = _service()
    monkeypatch.setattr("core.proxy_providers.get_dynamic_proxy", lambda extra=None: CURRENT)
    monkeypatch.setattr("core.proxy_pool.proxy_pool.get_next", lambda region="", exclude=None: None)
    with pytest.raises(ValueError, match="无可用新代理"):
        svc.rotate_proxy(7, log_fn=lambda *_: None)
    assert saved == {}


def _authorize_service(monkeypatch, outcomes, retries=2, rotate_error=None):
    svc, _saved = _service()
    config = GoogleProfileConfig(proxy=CURRENT, cf_rotate_retries=retries)
    svc._config_for_account = lambda model, overrides=None, log_fn=print: config
    svc._report_proxy = staticmethod(lambda cfg, ok: None)
    svc._save_overview = lambda _id, updates: None
    calls = {"authorize": 0, "rotate": 0, "proxies": []}

    def fake_authorize(email, password, cfg, *, site, url, log_fn):
        calls["authorize"] += 1
        calls["proxies"].append(cfg.proxy)
        return dict(outcomes[min(calls["authorize"] - 1, len(outcomes) - 1)])

    def fake_rotate(account_id, log_fn=print):
        calls["rotate"] += 1
        if rotate_error:
            raise ValueError(rotate_error)
        return NEW, "静态代理池"

    monkeypatch.setattr("application.google_accounts.authorize_site", fake_authorize)
    svc._rotate_proxy = fake_rotate
    return svc, calls


CHALLENGE = {"ok": False, "state": "challenge_required", "site": "higgsfield", "message": "CF 未通过"}
OK = {"ok": True, "state": "authorized", "site": "higgsfield", "message": "成功"}


def test_authorize_rotates_and_retries_until_success(monkeypatch):
    svc, calls = _authorize_service(monkeypatch, [CHALLENGE, CHALLENGE, OK])
    logs = []
    result = svc.authorize_account(7, site="higgsfield", log_fn=logs.append)
    assert result["ok"]
    assert calls["authorize"] == 3 and calls["rotate"] == 2
    assert calls["proxies"] == [CURRENT, NEW, NEW]
    assert any("切换代理 IP 后整轮重试授权 (1/2)" in line for line in logs)


def test_authorize_retry_cap(monkeypatch):
    svc, calls = _authorize_service(monkeypatch, [CHALLENGE])
    result = svc.authorize_account(7, site="higgsfield", log_fn=lambda *_: None)
    assert not result["ok"] and result["state"] == "challenge_required"
    assert calls["authorize"] == 3 and calls["rotate"] == 2  # 上限 2 次重试


def test_authorize_rotate_failure_reports(monkeypatch):
    svc, calls = _authorize_service(monkeypatch, [CHALLENGE], rotate_error="无可用新代理：池为空")
    result = svc.authorize_account(7, site="higgsfield", log_fn=lambda *_: None)
    assert not result["ok"]
    assert calls["authorize"] == 1
    assert "自动切换代理失败" in result["message"] and "无可用新代理" in result["message"]


def test_authorize_no_rotate_when_disabled_or_other_state(monkeypatch):
    svc, calls = _authorize_service(monkeypatch, [CHALLENGE], retries=0)
    svc.authorize_account(7, site="higgsfield", log_fn=lambda *_: None)
    assert calls["authorize"] == 1 and calls["rotate"] == 0

    other = {"ok": False, "state": "timeout", "site": "higgsfield", "message": "超时"}
    svc, calls = _authorize_service(monkeypatch, [other])
    svc.authorize_account(7, site="higgsfield", log_fn=lambda *_: None)
    assert calls["authorize"] == 1 and calls["rotate"] == 0


def test_cf_rotate_retries_config_default():
    assert GoogleProfileConfig.from_store({}).cf_rotate_retries == 2
    assert GoogleProfileConfig.from_store({"google_cf_rotate_retries": "0"}).cf_rotate_retries == 0

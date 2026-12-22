"""Google 注册成功后自动授权三站 + 自动同步开关测试（mock authorize/sync）。"""
from unittest.mock import MagicMock, patch

import application.google_accounts as ga
from application.google_accounts import AUTO_AUTHORIZE_SITES, GoogleAccountsService
from infrastructure.config_repository import ConfigRepository


def test_switch_defaults_and_allowlist():
    defaults = {site: (auth, sync) for site, _l, auth, sync, _d in AUTO_AUTHORIZE_SITES}
    assert defaults == {
        "freebeat": (True, True),
        "elevenlabs": (True, True),
        "higgsfield": (True, False),  # Higgsfield 同步暂关
    }
    assert [site for site, *_ in AUTO_AUTHORIZE_SITES] == ["freebeat", "elevenlabs", "higgsfield"]
    allowed = ConfigRepository().get_allowed_keys()
    for site, *_ in AUTO_AUTHORIZE_SITES:
        assert f"{site}_auto_authorize" in allowed
        assert f"{site}_auto_sync" in allowed
    # 未配置时取默认；overrides 优先
    with patch("core.config_store.config_store.get", return_value=""):
        assert GoogleAccountsService._switch_enabled("freebeat_auto_authorize", True) is True
        assert GoogleAccountsService._switch_enabled("higgsfield_auto_sync", False) is False
        assert GoogleAccountsService._switch_enabled(
            "freebeat_auto_authorize", True, {"freebeat_auto_authorize": "false"}) is False


def _service_with_authorize(side_effect):
    service = GoogleAccountsService.__new__(GoogleAccountsService)
    service.authorize_account = MagicMock(side_effect=side_effect)
    return service


def test_auto_authorize_order_and_failure_isolation():
    calls = []

    def fake_authorize(account_id, *, site, overrides=None, log_fn=print):
        calls.append(site)
        if site == "elevenlabs":
            raise RuntimeError("boom")
        if site == "higgsfield":
            return {"ok": False, "state": "challenge_required", "message": "CF 未通过"}
        return {"ok": True, "state": "authorized", "message": "ok",
                "freebeat_account": {"id": 1, "keepalive_synced": True}}

    service = _service_with_authorize(fake_authorize)
    logs = []
    with patch("core.config_store.config_store.get", return_value=""):
        results = service.auto_authorize_sites(7, log_fn=logs.append)
    assert calls == ["freebeat", "elevenlabs", "higgsfield"]  # 串行顺序，失败不阻断
    assert results["freebeat"]["ok"] is True
    assert results["elevenlabs"]["state"] == "error"
    assert results["higgsfield"]["ok"] is False
    assert any("汇总" in line for line in logs)


def test_auto_authorize_switch_off_skips():
    service = _service_with_authorize(lambda *a, **k: {"ok": True, "state": "authorized", "message": ""})
    with patch("core.config_store.config_store.get", return_value=""):
        results = service.auto_authorize_sites(
            7, overrides={"elevenlabs_auto_authorize": "false"}, log_fn=lambda *_: None)
    assert results["elevenlabs"]["skipped"] is True
    assert [c.kwargs["site"] for c in service.authorize_account.call_args_list] == ["freebeat", "higgsfield"]


def test_login_success_triggers_auto_authorize_only_when_requested():
    service = GoogleAccountsService.__new__(GoogleAccountsService)
    service.accounts = MagicMock()
    model = MagicMock(email="a@example.com", password="pw")
    service._get_model = MagicMock(return_value=model)
    service._config_for_account = MagicMock(return_value=MagicMock(proxy=""))
    service._save_overview = MagicMock()
    service.auto_authorize_sites = MagicMock(return_value={"freebeat": {"ok": True}})
    login_result = MagicMock(ok=True, state="logged_in", profile_dir="/tmp/p", message="ok")
    login_result.to_dict.return_value = {"ok": True, "state": "logged_in"}
    with patch.object(ga, "login_google", return_value=login_result):
        data = service.login_account(3, log_fn=lambda *_: None)  # 手动登录不触发
        assert "auto_authorize" not in data
        service.auto_authorize_sites.assert_not_called()
        data = service.login_account(3, log_fn=lambda *_: None, auto_authorize=True)
        assert data["auto_authorize"] == {"freebeat": {"ok": True}}


def test_elevenlabs_sync_switch_controls_ele2api():
    service = GoogleAccountsService.__new__(GoogleAccountsService)
    service.accounts = MagicMock()
    service.accounts.create_account.return_value = {"id": 9}
    service._find = MagicMock(return_value=None)
    auth = {"token": "", "firebase": {"access_token": "tok", "refresh_token": "r"},
            "cookie_header": "c=1", "cookies": [], "user_agent": "ua"}
    with patch.object(ga, "sync_account_to_ele2api", return_value={"ok": True}) as sync:
        out = service._upsert_elevenlabs_account(
            "a@example.com", auth, proxy_url="", log_fn=lambda *_: None, sync_downstream=True)
        assert out["ele2api_synced"] is True
        sync.assert_called_once()
        out = service._upsert_elevenlabs_account(
            "a@example.com", auth, proxy_url="", log_fn=lambda *_: None, sync_downstream=False)
        assert out["ele2api_synced"] is False
        sync.assert_called_once()  # 关闭时不再调用

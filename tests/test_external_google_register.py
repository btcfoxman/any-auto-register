"""外部触发 Google 授权自动注册接口：鉴权/校验/async/同步脱敏摘要。"""
from __future__ import annotations

import json

import pytest

from application.external_google import (
    build_external_overrides,
    summarize_external_register_result,
)
from application.google_accounts import GoogleAccountsService


def _fake_acquire_result():
    return {
        "ok": True,
        "order_sn": "ORD1",
        "goods_id": 3283,
        "sub_id": 4765,
        "accounts": [{
            "id": 7,
            "email": "a@example.com",
            "password": "should-not-leak",
            "overview": {"google_proxy_url": "socks5://user:pass@1.2.3.4:1080"},
            "login": {
                "ok": True, "state": "logged_in", "message": "ok",
                "auto_authorize": {
                    "freebeat": {"ok": True, "state": "authorized", "message": "",
                                 "freebeat_account": {"id": 8, "keepalive_synced": True}},
                    "elevenlabs": {"ok": False, "state": "auto_authorize_disabled",
                                   "message": "关", "skipped": True},
                },
            },
        }],
    }


# -- 纯函数 ---------------------------------------------------------------
def test_overrides_defaults_no_override():
    assert build_external_overrides() == {}
    assert build_external_overrides(proxy="socks5://xray:20001") == {
        "google_proxy_url": "socks5://xray:20001"}


def test_overrides_sites_subset_and_auto_authorize():
    ov = build_external_overrides(sites=["freebeat"])
    assert ov == {"freebeat_auto_authorize": True,
                  "elevenlabs_auto_authorize": False,
                  "higgsfield_auto_authorize": False}
    ov = build_external_overrides(auto_authorize=False, sites=["freebeat"])
    assert all(v is False for v in ov.values())
    ov = build_external_overrides(auto_authorize=True)
    assert all(v is True for v in ov.values())


def test_summary_is_sanitized():
    summary = summarize_external_register_result(_fake_acquire_result())
    text = json.dumps(summary)
    assert "should-not-leak" not in text and "pass@" not in text
    assert summary["success_count"] == 1 and summary["total_count"] == 1
    acct = summary["accounts"][0]
    assert acct["email"] == "a@example.com" and acct["google"]["ok"]
    assert acct["sites"]["freebeat"]["keepalive_synced"] is True
    assert acct["sites"]["elevenlabs"]["skipped"] is True


# -- 接口 -----------------------------------------------------------------
@pytest.fixture()
def fake_acquire(monkeypatch):
    calls = {}

    def _acquire(self, *, quantity=1, login_after=True, overrides=None, log_fn=print):
        calls["quantity"] = quantity
        calls["overrides"] = overrides
        log_fn("[外部触发] fake acquire")
        return _fake_acquire_result()

    monkeypatch.setattr(GoogleAccountsService, "acquire", _acquire)
    return calls


def test_no_auth_configured_401(client, monkeypatch):
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    monkeypatch.delenv("EXTERNAL_API_TOKEN", raising=False)
    resp = client.post("/api/external/google/register", json={"count": 1})
    assert resp.status_code == 401


def test_wrong_api_key_401_and_admin_bearer_ok(client, monkeypatch, fake_acquire):
    monkeypatch.setenv("EXTERNAL_API_TOKEN", "ext-secret")
    monkeypatch.setenv("APP_PASSWORD", "admin-pw")
    resp = client.post("/api/external/google/register", json={},
                       headers={"X-API-Key": "wrong"})
    assert resp.status_code == 401
    resp = client.post("/api/external/google/register",
                       json={"count": 1, "async": False},
                       headers={"Authorization": "Bearer admin-pw"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["result"]["accounts"][0]["email"] == "a@example.com"


def test_api_key_sync_summary_sanitized(client, monkeypatch, fake_acquire):
    monkeypatch.setenv("EXTERNAL_API_TOKEN", "ext-secret")
    resp = client.post(
        "/api/external/google/register",
        json={"count": 2, "proxy": "socks5://xray:20001",
              "sites": ["freebeat"], "async": False},
        headers={"X-API-Key": "ext-secret"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "succeeded" and body["terminal"] is True
    assert "should-not-leak" not in resp.text
    assert fake_acquire["quantity"] == 2
    assert fake_acquire["overrides"]["google_proxy_url"] == "socks5://xray:20001"
    assert fake_acquire["overrides"]["elevenlabs_auto_authorize"] is False
    # 状态查询同鉴权
    resp2 = client.get(body["status_url"], headers={"X-API-Key": "ext-secret"})
    assert resp2.status_code == 200 and resp2.json()["task_id"] == body["task_id"]
    assert client.get(body["status_url"]).status_code == 401
    assert client.get("/api/external/google/register/task_nope",
                      headers={"X-API-Key": "ext-secret"}).status_code == 404


def test_async_returns_202_task(client, monkeypatch, fake_acquire):
    monkeypatch.setenv("EXTERNAL_API_TOKEN", "ext-secret")
    resp = client.post("/api/external/google/register", json={"count": 1},
                       headers={"X-API-Key": "ext-secret"})
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["task_id"] and body["status_url"].endswith(body["task_id"])
    assert body["events_url"] == f"/api/tasks/{body['task_id']}/events"


def test_field_validation_422(client, monkeypatch):
    monkeypatch.setenv("EXTERNAL_API_TOKEN", "ext-secret")
    headers = {"X-API-Key": "ext-secret"}
    assert client.post("/api/external/google/register", json={"count": 0},
                       headers=headers).status_code == 422
    assert client.post("/api/external/google/register", json={"count": 51},
                       headers=headers).status_code == 422
    assert client.post("/api/external/google/register",
                       json={"sites": ["nope"]}, headers=headers).status_code == 422


def test_api_key_from_settings_config(client, monkeypatch, fake_acquire):
    monkeypatch.delenv("EXTERNAL_API_TOKEN", raising=False)
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    from core.config_store import config_store
    config_store.set("external_api_token", "from-settings")
    resp = client.post("/api/external/google/register",
                       json={"async": False},
                       headers={"X-API-Key": "from-settings"})
    assert resp.status_code == 200, resp.text

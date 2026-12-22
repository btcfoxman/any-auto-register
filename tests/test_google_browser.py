"""vid2api 同款 VNC 查看：桌面注册表 + noVNC 网关鉴权/路径安全。"""
from __future__ import annotations

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import main
from api.google_browser import asset_path, same_origin
from core.google_desktop import (
    GoogleDesktop,
    desktop_available,
    register_session,
    session_for_key,
    session_for_ticket,
    unregister_session,
)


class _FakeDesktop(GoogleDesktop):
    def __init__(self):
        super().__init__()
        self.password = "testpass"
        self.vnc_port = 59999
        self.display = ":100"

    def alive(self):
        return True


@pytest.fixture()
def session():
    fake = _FakeDesktop()
    sess = register_session("key1", "a@example.com", fake)
    yield sess
    unregister_session("key1", fake)


def test_registry_ticket_lookup(session):
    assert session_for_key("key1") is session
    assert session_for_ticket(session["ticket"]) is session
    assert session_for_ticket("wrong") is None
    assert session_for_ticket(None) is None
    assert session_for_key("missing") is None


def test_desktop_unavailable_without_components(monkeypatch):
    monkeypatch.setenv("GOOGLE_VNC_DISABLED", "1")
    assert desktop_available() is False


def test_asset_path_rejects_traversal():
    for bad in ("../secret", "core/../../etc/passwd", "app.js", ".hidden/x"):
        with pytest.raises(HTTPException):
            asset_path(bad)


class _Req:
    def __init__(self, headers, scheme="http"):
        self.headers = headers
        self.url = type("U", (), {"scheme": scheme})()


def test_same_origin():
    assert same_origin(_Req({"origin": "http://x.test", "host": "x.test"}))
    assert not same_origin(_Req({"origin": "http://evil.test", "host": "x.test"}))
    assert same_origin(_Req({}))
    assert not same_origin(_Req({}), required=True)
    assert not same_origin(_Req({"sec-fetch-site": "cross-site"}))


def test_gateway_requires_ticket(session):
    client = TestClient(main.app, raise_server_exceptions=False)
    assert client.get("/api/google-browser/viewer").status_code == 401  # 无 ticket
    assert client.get("/api/google-browser/credentials").status_code == 401
    client.cookies.set("google_browser_viewer", session["ticket"])
    resp = client.get("/api/google-browser/credentials")
    assert resp.status_code == 200
    assert resp.json()["email"] == "a@example.com"
    # 截图方案已移除
    assert client.get("/api/google-accounts/1/live-screenshot").status_code == 404


def test_gateway_admin_password(monkeypatch, session):
    # 新 tab 导航带不了 Bearer：ticket 本身即凭证（由已鉴权 POST 发放），
    # 设了 APP_PASSWORD 时带 ticket 仍可看，无 ticket 仍 401。
    monkeypatch.setenv("APP_PASSWORD", "secret123")
    client = TestClient(main.app, raise_server_exceptions=False)
    assert client.get("/api/google-browser/credentials").status_code == 401
    client.cookies.set("google_browser_viewer", session["ticket"])
    assert client.get("/api/google-browser/credentials").status_code == 200
    assert client.get("/api/google-browser/viewer").status_code == 200

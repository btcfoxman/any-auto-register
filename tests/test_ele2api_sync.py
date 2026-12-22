from __future__ import annotations

import json
from unittest.mock import Mock, patch

import pytest

from core.base_platform import Account
from core.ele2api_sync import (
    build_ele2api_payload,
    sync_account_to_ele2api,
    sync_accounts_to_ele2api,
)


def _account() -> Account:
    return Account(
        platform="elevenlabs",
        email="user@example.com",
        password="",
        extra={
            "account_overview": {
                "access_token": "fake-access",
                "refresh_token": "fake-refresh",
                "token_expires_at": 1893456000,
                "firebase_api_key": "fake-api-key",
                "cookie_header": "session=fake",
                "elevenlabs_cookies": [
                    {
                        "name": "session",
                        "value": "fake",
                        "domain": ".elevenlabs.io",
                        "path": "/",
                        "expires": 1893456000,
                        "httpOnly": True,
                        "secure": True,
                        "sameSite": "Lax",
                        "extra_field": "dropped",
                    }
                ],
                "proxy_url": "http://127.0.0.1:10809",
                "user_agent": "FakeUA/1.0",
            }
        },
    )


def test_build_ele2api_payload():
    payload = build_ele2api_payload(_account())
    assert payload == {
        "name": "user@example.com",
        "profile": {
            "session": {
                "access_token": "fake-access",
                "refresh_token": "fake-refresh",
                "firebase_api_key": "fake-api-key",
                "token_expires_at": 1893456000,
            },
            "browser": {
                "user_agent": "FakeUA/1.0",
                "cookies": [
                    {
                        "name": "session",
                        "value": "fake",
                        "domain": ".elevenlabs.io",
                        "path": "/",
                        "expires": 1893456000,
                        "httpOnly": True,
                        "secure": True,
                        "sameSite": "Lax",
                    }
                ],
            },
        },
    }
    # 下游自动分配代理，不再传 proxy_url；也无需邮箱密码
    assert "proxy_url" not in payload
    assert "password" not in payload


def test_build_ele2api_payload_cookie_header_fallback():
    account = _account()
    account.extra["account_overview"].pop("elevenlabs_cookies")
    account.extra["account_overview"]["cookie_header"] = "session=fake; theme=dark"
    payload = build_ele2api_payload(account)
    assert payload["profile"]["browser"]["cookies"] == [
        {"name": "session", "value": "fake"},
        {"name": "theme", "value": "dark"},
    ]


def test_build_ele2api_payload_sts_token_manager():
    account = Account(
        platform="elevenlabs",
        email="sts@example.com",
        password="",
        extra={
            "account_overview": {
                "firebase_api_key": "fake-api-key",
                "stsTokenManager": {
                    "accessToken": "sts-access",
                    "refreshToken": "sts-refresh",
                    "expirationTime": 1893456000000,
                },
            }
        },
    )
    session = build_ele2api_payload(account)["profile"]["session"]
    assert session == {
        "access_token": "sts-access",
        "refresh_token": "sts-refresh",
        "firebase_api_key": "fake-api-key",
        "token_expires_at": 1893456000,
    }


def test_build_ele2api_payload_missing_token():
    account = Account(platform="elevenlabs", email="user@example.com", password="", extra={})
    with pytest.raises(ValueError, match="missing access_token"):
        build_ele2api_payload(account)


def test_sync_account_to_ele2api_posts_sync_endpoint():
    synced = Mock(status_code=200)
    synced.json.return_value = {"id": 7, "name": "user@example.com", "status": "active"}
    logs: list[str] = []
    with patch("core.ele2api_sync._get_ele2api_config", return_value=("http://localhost:8792", "admin-secret")):
        with patch("core.ele2api_sync.requests.post", return_value=synced) as post:
            result = sync_account_to_ele2api(_account(), log_fn=logs.append)
    assert result["ok"] is True
    assert result["status"] == "active"
    assert result["account"]["id"] == 7
    # payload 回传打码（session token 与 cookie value）
    assert result["payload"]["profile"]["session"]["access_token"] == "***"
    assert result["payload"]["profile"]["session"]["refresh_token"] == "***"
    assert result["payload"]["profile"]["browser"]["cookies"][0]["value"] == "***"
    # 只调一次新 sync 接口，不再调 /check
    assert post.call_count == 1
    call = post.call_args_list[0]
    assert call.args[0] == "http://localhost:8792/api/accounts/sync"
    assert call.kwargs["headers"]["X-Admin-Token"] == "admin-secret"
    assert call.kwargs["headers"]["Content-Type"] == "application/json"
    body = json.loads(call.kwargs["data"])
    assert body["name"] == "user@example.com"
    assert "proxy_url" not in body
    assert body["profile"]["session"] == {
        "access_token": "fake-access",
        "refresh_token": "fake-refresh",
        "firebase_api_key": "fake-api-key",
        "token_expires_at": 1893456000,
    }
    assert body["profile"]["browser"]["user_agent"] == "FakeUA/1.0"
    assert body["profile"]["browser"]["cookies"][0]["name"] == "session"
    assert any("active" in line for line in logs)


def test_sync_accounts_to_ele2api_batch_summary():
    synced = Mock(status_code=200)
    synced.json.return_value = {"account_id": 8, "ok": True}
    other = _account()
    other.email = "other@example.com"
    with patch("core.ele2api_sync._get_ele2api_config", return_value=("http://localhost:8792", "k")):
        with patch("core.ele2api_sync.requests.post", return_value=synced) as post:
            summary = sync_accounts_to_ele2api([_account(), other], log_fn=lambda m: None)
    assert summary["ok"] is True
    assert summary["total"] == 2
    assert summary["succeeded"] == 2
    assert summary["failed"] == 0
    assert [r["name"] for r in summary["results"]] == ["user@example.com", "other@example.com"]
    assert post.call_count == 2
    assert all(c.args[0].endswith("/api/accounts/sync") for c in post.call_args_list)


def test_sync_account_to_ele2api_unconfigured_returns_false():
    logs: list[str] = []
    with patch("core.ele2api_sync._get_ele2api_config", return_value=("", "")):
        result = sync_account_to_ele2api(_account(), log_fn=logs.append)
    assert result is False
    assert any("未配置" in line for line in logs)


def test_sync_account_to_ele2api_failed_status_returns_false():
    synced = Mock(status_code=200)
    synced.json.return_value = {"ok": False, "status": "failed"}
    with patch("core.ele2api_sync._get_ele2api_config", return_value=("http://localhost:8792", "k")):
        with patch("core.ele2api_sync.requests.post", return_value=synced):
            result = sync_account_to_ele2api(_account(), log_fn=lambda m: None)
    assert result is False


def test_elevenlabs_platform_registered():
    from core.registry import list_platforms
    from platforms.elevenlabs.plugin import ElevenLabsPlatform

    assert "elevenlabs" in [p["name"] for p in list_platforms()]
    platform = ElevenLabsPlatform()
    assert platform.display_name == "ElevenLabs"
    assert platform.needs_mailbox is False
    assert [a["id"] for a in platform.get_platform_actions()] == ["sync_ele2api"]
    assert platform.check_valid(_account()) is True
    empty = Account(platform="elevenlabs", email="a@b.c", password="", extra={})
    assert platform.check_valid(empty) is False
    with pytest.raises(RuntimeError, match="Google"):
        platform.register()

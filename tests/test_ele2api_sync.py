from __future__ import annotations

import json
from unittest.mock import Mock, patch

import pytest

from core.base_platform import Account
from core.ele2api_sync import build_ele2api_payload, sync_account_to_ele2api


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
                "proxy_url": "http://127.0.0.1:10809",
                "user_agent": "FakeUA/1.0",
            }
        },
    )


def test_build_ele2api_payload():
    payload = build_ele2api_payload(_account())
    assert payload == {
        "name": "user@example.com",
        "proxy_url": "http://127.0.0.1:10809",
        "access_token": "fake-access",
        "refresh_token": "fake-refresh",
        "token_expires_at": 1893456000,
        "firebase_api_key": "fake-api-key",
        "cookie": "session=fake",
        "user_agent": "FakeUA/1.0",
    }


def test_build_ele2api_payload_missing_token():
    account = Account(platform="elevenlabs", email="user@example.com", password="", extra={})
    with pytest.raises(ValueError, match="missing access_token"):
        build_ele2api_payload(account)


def test_sync_account_to_ele2api_posts_and_checks():
    created = Mock(status_code=200)
    created.json.return_value = {"id": 7, "name": "user@example.com"}
    checked = Mock(status_code=200)
    checked.json.return_value = {"ok": True}
    with patch("core.ele2api_sync._get_ele2api_config", return_value=("http://localhost:8792", "admin-secret")):
        with patch("core.ele2api_sync.requests.post", side_effect=[created, checked]) as post:
            result = sync_account_to_ele2api(_account(), log_fn=lambda m: None)
    assert result["ok"] is True
    assert result["account"]["id"] == 7
    assert result["check"] == {"ok": True}
    # payload 回传打码
    assert result["payload"]["access_token"] == "***"
    first = post.call_args_list[0]
    assert first.args[0] == "http://localhost:8792/api/accounts"
    assert first.kwargs["headers"]["X-Admin-Token"] == "admin-secret"
    body = json.loads(first.kwargs["data"])
    assert body["access_token"] == "fake-access"
    assert body["refresh_token"] == "fake-refresh"
    assert body["token_expires_at"] == 1893456000
    assert body["firebase_api_key"] == "fake-api-key"
    assert body["proxy_url"] == "http://127.0.0.1:10809"
    second = post.call_args_list[1]
    assert second.args[0] == "http://localhost:8792/api/accounts/7/check"


def test_sync_account_to_ele2api_unconfigured_returns_false():
    logs: list[str] = []
    with patch("core.ele2api_sync._get_ele2api_config", return_value=("", "")):
        result = sync_account_to_ele2api(_account(), log_fn=logs.append)
    assert result is False
    assert any("未配置" in line for line in logs)


def test_sync_account_to_ele2api_check_failure_not_blocking():
    created = Mock(status_code=200)
    created.json.return_value = {"id": 7}
    with patch("core.ele2api_sync._get_ele2api_config", return_value=("http://localhost:8792", "k")):
        with patch(
            "core.ele2api_sync.requests.post",
            side_effect=[created, RuntimeError("check boom")],
        ):
            result = sync_account_to_ele2api(_account(), log_fn=lambda m: None)
    assert result["ok"] is True
    assert result["check"]["ok"] is False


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

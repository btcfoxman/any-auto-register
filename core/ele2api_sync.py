"""Sync ElevenLabs accounts to an ele2api instance.

ele2api 管理员导入已有 Firebase 会话：POST /api/accounts（头 X-Admin-Token），
body 含 name/proxy_url/access_token/refresh_token/token_expires_at（Unix 秒）/
firebase_api_key/cookie/user_agent；之后 POST /api/accounts/{id}/check 验证。
"""
from __future__ import annotations

import json
import logging
from typing import Any

import requests


logger = logging.getLogger(__name__)


class Ele2ApiClient:
    def __init__(self, base_url: str, api_key: str = "", *, timeout: int = 15):
        self.base_url = str(base_url or "").rstrip("/")
        self.api_key = str(api_key or "").strip()
        self.timeout = int(timeout or 15)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["X-Admin-Token"] = self.api_key
        return headers

    def _post(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        response = requests.post(
            f"{self.base_url}{path}",
            data=json.dumps(body or {}, ensure_ascii=False, default=str).encode("utf-8"),
            headers=self._headers(),
            timeout=self.timeout,
        )
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, dict) else {"data": data}

    def upsert_account(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._post("/api/accounts", payload)

    def check_account(self, account_id: int) -> dict[str, Any]:
        return self._post(f"/api/accounts/{int(account_id)}/check")


def _text(value: Any) -> str:
    return str(value or "").strip()


def _first_text(*values: Any) -> str:
    for value in values:
        text = _text(value)
        if text:
            return text
    return ""


def _merged_extra(account: Any, extra_overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    base_extra = dict(getattr(account, "extra", {}) or {})
    overview = base_extra.get("account_overview") if isinstance(base_extra.get("account_overview"), dict) else {}
    legacy_extra = overview.get("legacy_extra") if isinstance(overview.get("legacy_extra"), dict) else {}
    extra = dict(legacy_extra)
    extra.update({key: value for key, value in overview.items() if key != "legacy_extra"})
    extra.update(base_extra)
    if extra_overrides:
        extra.update(extra_overrides)
    return extra


def _get_ele2api_config() -> tuple[str, str]:
    try:
        from core.config_store import config_store

        return _text(config_store.get("ele2api_url", "")), _text(config_store.get("ele2api_api_key", ""))
    except Exception:
        return "", ""


def is_ele2api_configured() -> bool:
    base_url, _ = _get_ele2api_config()
    return bool(base_url)


def build_ele2api_payload(
    account: Any,
    *,
    extra_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    extra = _merged_extra(account, extra_overrides)
    access_token = _first_text(
        extra.get("access_token"),
        extra.get("accessToken"),
        getattr(account, "token", ""),
    )
    if not access_token:
        raise ValueError("ElevenLabs account is missing access_token; re-authorize via Google account before syncing to ele2api")
    email = _first_text(extra.get("email"), getattr(account, "email", ""))
    name = _first_text(extra.get("ele2api_name"), email)
    if not name:
        raise ValueError("ElevenLabs account has no usable ele2api account name")
    try:
        token_expires_at = int(float(extra.get("token_expires_at") or 0))
    except (TypeError, ValueError):
        token_expires_at = 0
    # 毫秒时间戳归一到 Unix 秒
    if token_expires_at > 10_000_000_000:
        token_expires_at //= 1000
    return {
        "name": name[:80],
        "proxy_url": _first_text(
            extra.get("ele2api_proxy_url"),
            extra.get("proxy_url"),
            extra.get("proxyUrl"),
            extra.get("google_proxy_url"),
            extra.get("proxy"),
        ),
        "access_token": access_token,
        "refresh_token": _text(extra.get("refresh_token")),
        "token_expires_at": token_expires_at,
        "firebase_api_key": _text(extra.get("firebase_api_key")),
        "cookie": _first_text(extra.get("cookie_header"), extra.get("cookies"), extra.get("cookie")),
        "user_agent": _text(extra.get("user_agent")),
    }


def sync_account_to_ele2api(
    account: Any,
    *,
    log_fn=None,
    check: bool = True,
    extra_overrides: dict[str, Any] | None = None,
) -> dict[str, Any] | bool:
    log = log_fn or logger.info
    base_url, api_key = _get_ele2api_config()
    if not base_url:
        log("  [ele2api] 未配置 ele2api_url，跳过同步（设置 -> ElevenLabs 填写接口地址与 Admin Token）")
        return False
    try:
        payload = build_ele2api_payload(account, extra_overrides=extra_overrides)
        client = Ele2ApiClient(base_url, api_key)
        account_result = client.upsert_account(payload)
        account_id = int(account_result.get("id") or account_result.get("account_id") or 0)
        check_result = None
        if check and account_id > 0:
            try:
                check_result = client.check_account(account_id)
            except Exception as exc:
                log(f"  [ele2api] check 验证失败（账号已同步）: {exc}")
                check_result = {"ok": False, "error": str(exc)}
        log(f"  [ele2api] synced ElevenLabs account: {payload['name']}")
        return {
            "ok": True,
            "account": account_result,
            "check": check_result,
            "payload": {
                **payload,
                "access_token": "***",
                "refresh_token": "***" if payload.get("refresh_token") else "",
                "cookie": "***" if payload.get("cookie") else "",
            },
        }
    except Exception as exc:
        log(f"  [ele2api] sync failed: {exc}")
        return False

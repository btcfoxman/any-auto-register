"""Sync ElevenLabs accounts to an ele2api instance.

ele2api 新同步接口：POST /api/accounts/sync（头 X-Admin-Token），body 为
name + profile.session（Firebase access/refresh token、api key、过期秒）+
profile.browser（user_agent、cookies 数组）。无需邮箱密码/完整浏览器目录；
下游自动分配代理、恢复托管浏览器登录态并验证，同步后无需再调 check。
"""
from __future__ import annotations

import copy
import json
import logging
from typing import Any, Iterable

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

    def sync_account(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /api/accounts/sync：重复同步即更新，下游自动分配代理并验证恢复。"""
        return self._post("/api/accounts/sync", payload)

    # 兼容旧调用名，语义已是新 sync 接口（不再 POST /api/accounts + check）
    def upsert_account(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.sync_account(payload)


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


_COOKIE_FIELDS = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")


def _normalize_cookies(raw: Any) -> list[dict[str, Any]]:
    """把 cookie 列表归一为 ele2api browser.cookies 数组，保留已有字段。"""
    if not isinstance(raw, (list, tuple)):
        return []
    cookies: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = _text(item.get("name"))
        if not name:
            continue
        cookie: dict[str, Any] = {"name": name, "value": _text(item.get("value"))}
        for field in _COOKIE_FIELDS[2:]:
            if field in item and item[field] is not None and item[field] != "":
                cookie[field] = item[field]
        cookies.append(cookie)
    return cookies


def _cookies_from_header(header: str) -> list[dict[str, Any]]:
    """只有 cookie_header 字符串时解析成 [{name, value}] 兜底。"""
    cookies: list[dict[str, Any]] = []
    for part in str(header or "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name.strip():
            cookies.append({"name": name.strip(), "value": value.strip()})
    return cookies


def _browser_cookies(extra: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("elevenlabs_cookies", "cookies", "cookie_list"):
        cookies = _normalize_cookies(extra.get(key))
        if cookies:
            return cookies
    return _cookies_from_header(
        _first_text(extra.get("cookie_header"), extra.get("cookies"), extra.get("cookie"))
    )


def _session_values(extra: dict[str, Any], account: Any) -> tuple[str, str, str, int]:
    """提取 Firebase 会话，兼容已提取字段与 stsTokenManager 原生结构。"""
    sts: dict[str, Any] = {}
    for candidate in (extra.get("stsTokenManager"), extra.get("sts_token_manager")):
        if isinstance(candidate, dict):
            sts = candidate
            break
    firebase = extra.get("firebase") if isinstance(extra.get("firebase"), dict) else {}
    if not sts and isinstance(firebase.get("stsTokenManager"), dict):
        sts = firebase["stsTokenManager"]

    access_token = _first_text(
        extra.get("access_token"),
        extra.get("accessToken"),
        firebase.get("access_token"),
        firebase.get("accessToken"),
        sts.get("accessToken"),
        sts.get("access_token"),
        getattr(account, "token", ""),
    )
    refresh_token = _first_text(
        extra.get("refresh_token"),
        extra.get("refreshToken"),
        firebase.get("refresh_token"),
        firebase.get("refreshToken"),
        sts.get("refreshToken"),
        sts.get("refresh_token"),
    )
    firebase_api_key = _first_text(
        extra.get("firebase_api_key"),
        extra.get("firebaseApiKey"),
        firebase.get("firebase_api_key"),
        firebase.get("firebaseApiKey"),
        firebase.get("apiKey"),
    )
    raw_expiry = (
        extra.get("token_expires_at")
        or extra.get("tokenExpiresAt")
        or firebase.get("token_expires_at")
        or sts.get("expirationTime")
        or sts.get("token_expires_at")
        or 0
    )
    try:
        token_expires_at = int(float(raw_expiry or 0))
    except (TypeError, ValueError):
        token_expires_at = 0
    # 毫秒时间戳（stsTokenManager.expirationTime）归一到 Unix 秒
    if token_expires_at > 10_000_000_000:
        token_expires_at //= 1000
    return access_token, refresh_token, firebase_api_key, token_expires_at


def build_ele2api_payload(
    account: Any,
    *,
    extra_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    extra = _merged_extra(account, extra_overrides)
    access_token, refresh_token, firebase_api_key, token_expires_at = _session_values(extra, account)
    if not access_token:
        raise ValueError("ElevenLabs account is missing access_token; re-authorize via Google account before syncing to ele2api")
    email = _first_text(extra.get("email"), getattr(account, "email", ""))
    name = _first_text(extra.get("ele2api_name"), email)
    if not name:
        raise ValueError("ElevenLabs account has no usable ele2api account name")
    # 下游自动分配代理，不再传 proxy_url；也无需邮箱密码/浏览器目录
    return {
        "name": name[:80],
        "profile": {
            "session": {
                "access_token": access_token,
                "refresh_token": refresh_token,
                "firebase_api_key": firebase_api_key,
                "token_expires_at": token_expires_at,
            },
            "browser": {
                "user_agent": _text(extra.get("user_agent")),
                "cookies": _browser_cookies(extra),
            },
        },
    }


def _masked_payload(payload: dict[str, Any]) -> dict[str, Any]:
    masked = copy.deepcopy(payload)
    session = masked.get("profile", {}).get("session", {})
    if session.get("access_token"):
        session["access_token"] = "***"
    if session.get("refresh_token"):
        session["refresh_token"] = "***"
    for cookie in masked.get("profile", {}).get("browser", {}).get("cookies", []):
        if isinstance(cookie, dict) and cookie.get("value"):
            cookie["value"] = "***"
    return masked


def _response_status(result: dict[str, Any]) -> str:
    """兼容 {id/account_id/ok/status/data:{...}} 等响应形态，提取状态文本。"""
    candidates = [result]
    for key in ("data", "account"):
        if isinstance(result.get(key), dict):
            candidates.append(result[key])
    for candidate in candidates:
        status = _text(candidate.get("status") or candidate.get("state"))
        if status:
            return status
    for candidate in candidates:
        if candidate.get("ok") is True:
            return "ok"
        if candidate.get("ok") is False:
            return "failed"
    for candidate in candidates:
        if candidate.get("id") or candidate.get("account_id"):
            return "synced"
    return "synced"


def sync_account_to_ele2api(
    account: Any,
    *,
    log_fn=None,
    check: bool = True,
    extra_overrides: dict[str, Any] | None = None,
) -> dict[str, Any] | bool:
    # check 参数仅为兼容旧调用保留：新 sync 接口已含验证恢复，不再调 /check
    _ = check
    log = log_fn or logger.info
    base_url, api_key = _get_ele2api_config()
    if not base_url:
        log("  [ele2api] 未配置 ele2api_url，跳过同步（设置 -> ElevenLabs 填写接口地址与 Admin Token）")
        return False
    try:
        payload = build_ele2api_payload(account, extra_overrides=extra_overrides)
        client = Ele2ApiClient(base_url, api_key)
        account_result = client.sync_account(payload)
        status = _response_status(account_result)
        if status.lower() in {"failed", "error", "invalid"} or account_result.get("ok") is False:
            log(f"  [ele2api] sync ElevenLabs account {payload['name']} 未成功，状态: {status}，响应: {account_result}")
            return False
        account_id = (
            account_result.get("id")
            or account_result.get("account_id")
            or (account_result.get("data") or {}).get("id")
            or (account_result.get("data") or {}).get("account_id")
            or ""
        )
        log(
            f"  [ele2api] synced ElevenLabs account: {payload['name']}"
            f"（状态: {status}{f'，id: {account_id}' if account_id else ''}）"
        )
        return {
            "ok": True,
            "status": status,
            "account": account_result,
            "payload": _masked_payload(payload),
        }
    except Exception as exc:
        log(f"  [ele2api] sync failed: {exc}")
        return False


def sync_accounts_to_ele2api(
    accounts: Iterable[Any],
    *,
    log_fn=None,
) -> dict[str, Any]:
    """批量同步：单账号结构已定，逐个调用 /api/accounts/sync 并汇总。

    不臆造批量 body 格式；重复同步由下游按 name 更新。
    """
    log = log_fn or logger.info
    results: list[dict[str, Any]] = []
    succeeded = 0
    for account in accounts or []:
        name = _first_text(getattr(account, "email", ""), getattr(account, "name", ""))
        result = sync_account_to_ele2api(account, log_fn=log)
        ok = bool(result)
        succeeded += int(ok)
        results.append({
            "name": name,
            "ok": ok,
            "status": result.get("status", "") if isinstance(result, dict) else "",
            "result": result if isinstance(result, dict) else None,
        })
    total = len(results)
    log(f"  [ele2api] 批量同步完成: {succeeded}/{total} 成功")
    return {
        "ok": total > 0 and succeeded == total,
        "total": total,
        "succeeded": succeeded,
        "failed": total - succeeded,
        "results": results,
    }

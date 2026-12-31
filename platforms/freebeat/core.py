"""Freebeat email login, rewards and account state protocol client."""
from __future__ import annotations

import json
import math
import re
import time
from http.cookiejar import Cookie
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urljoin

from curl_cffi.requests import Session

from core.base_platform import Account


FREEBEAT_BASE = "https://freebeat.ai"
FREEBEAT_UPLOAD_BASE = "https://api.freebeatfit.com"
FREEBEAT_DEFAULT_FRONTEND_PATH = "/tw"
FREEBEAT_EN_FRONTEND_PATH = "/ai-video-generator"
FREEBEAT_ROOT_FRONTEND_PATH = "/"
FREEBEAT_ZH_VIDEO_FRONTEND_PATH = "/zh/ai-video-generator"
FREEBEAT_LEGACY_FRONTEND_PATH = FREEBEAT_DEFAULT_FRONTEND_PATH
FREEBEAT_REGISTER_REFERER = f"{FREEBEAT_BASE}{FREEBEAT_DEFAULT_FRONTEND_PATH}"
FREEBEAT_SEND_CODE_PATH = "/api/proxy/v1/user/com/sendEmailVerifyCodeV2"
FREEBEAT_DEFAULT_VERIFY_SOURCE = "WEB_SHOPIFY_LOGIN"
FREEBEAT_DEFAULT_NEXT_ACTION = "40a25925cc12f5632437f61f804ab32eeb53bb0253"
FREEBEAT_FALLBACK_NEXT_ACTIONS = (
    "40c1adaebe2a1e7c344df818336407ce0f9b109d10",
    "407a6b1d1fe3baa68ae8e8623af1ca43e66a5a5d21",
    "404332890f476afd4eb2bcd3390fcbdec519c94140",
    "40fc8fc4444d87d8d54a31ebf3953a579839f75c07",
)
FREEBEAT_ROOT_NEXT_ROUTER_STATE_TREE = (
    "%5B%22%22%2C%7B%22children%22%3A%5B%5B%22locale%22%2C%22en%22%2C%22d%22%5D%2C"
    "%7B%22children%22%3A%5B%22__PAGE__%22%2C%7B%7D%2Cnull%2Cnull%5D%7D%2Cnull"
    "%2Cnull%2Ctrue%5D%7D%2Cnull%2Cnull%5D"
)
FREEBEAT_EN_VIDEO_NEXT_ROUTER_STATE_TREE = (
    "%5B%22%22%2C%7B%22children%22%3A%5B%5B%22locale%22%2C%22en%22%2C%22d%22%5D"
    "%2C%7B%22children%22%3A%5B%22(apps)%22%2C%7B%22children%22%3A%5B%22ai-video-generator%22"
    "%2C%7B%22children%22%3A%5B%22__PAGE__%22%2C%7B%7D%2Cnull%2Cnull%5D%7D%2Cnull"
    "%2Cnull%5D%7D%2Cnull%2Cnull%5D%7D%2Cnull%2Cnull%2Ctrue%5D%7D%2Cnull%2Cnull%5D"
)
FREEBEAT_ZH_VIDEO_NEXT_ROUTER_STATE_TREE = (
    "%5B%22%22%2C%7B%22children%22%3A%5B%5B%22locale%22%2C%22zh%22%2C%22d%22%5D"
    "%2C%7B%22children%22%3A%5B%22(apps)%22%2C%7B%22children%22%3A%5B%22ai-video-generator%22"
    "%2C%7B%22children%22%3A%5B%22__PAGE__%22%2C%7B%7D%2Cnull%2Cnull%5D%7D%2Cnull"
    "%2Cnull%5D%7D%2Cnull%2Cnull%5D%7D%2Cnull%2Cnull%2Ctrue%5D%7D%2Cnull%2Cnull%5D"
)
FREEBEAT_EN_NEXT_ROUTER_STATE_TREE = FREEBEAT_EN_VIDEO_NEXT_ROUTER_STATE_TREE
FREEBEAT_LEGACY_NEXT_ROUTER_STATE_TREE = (
    "%5B%22%22%2C%7B%22children%22%3A%5B%5B%22locale%22%2C%22tw%22%2C%22d%22%5D%2C"
    "%7B%22children%22%3A%5B%22__PAGE__%22%2C%7B%7D%2Cnull%2Cnull%5D%7D%2Cnull%2Cnull"
    "%2Ctrue%5D%7D%2Cnull%2Cnull%5D"
)
FREEBEAT_DEFAULT_NEXT_ROUTER_STATE_TREE = FREEBEAT_LEGACY_NEXT_ROUTER_STATE_TREE
FREEBEAT_ONBOARDING_CODE = "onboarding_v1"
FREEBEAT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)
FREEBEAT_SEC_CH_UA = '"Chromium";v="142", "Google Chrome";v="142", "Not_A Brand";v="99"'
FREEBEAT_ACCEPT_LANGUAGE = "en-US,en;q=0.9"
FREEBEAT_TW_ACCEPT_LANGUAGE = "zh-HK,zh;q=0.9"
FREEBEAT_ZH_ACCEPT_LANGUAGE = "zh-CN,zh;q=0.9,en;q=0.8"
FREEBEAT_EN_ACCEPT_LANGUAGE = FREEBEAT_ACCEPT_LANGUAGE
FREEBEAT_REWARD_REFRESH_ATTEMPTS = 4
FREEBEAT_REWARD_REFRESH_INTERVAL_SECONDS = 1.0
FREEBEAT_REWARD_REFRESH_TIMEOUT_SECONDS = 12.0

DEFAULT_ONBOARDING_ANSWERS = [
    {"questionKey": "q1_describe_you", "options": ["content_creator"]},
    {"questionKey": "q2_hear_about", "options": ["google"]},
    {"questionKey": "q3_use_for", "options": ["client_projects"]},
]

FREEBEAT_COOKIE_DOMAINS = ("freebeat.ai", "freebeatfit.com")


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _valid_cookie_pair(name: Any, value: Any) -> tuple[str, str] | None:
    cookie_name = str(name or "").strip()
    cookie_value = str(value or "").strip()
    if not cookie_name or cookie_value == "":
        return None
    if any(ch in cookie_name for ch in ";\r\n\t "):
        return None
    if any(ch in cookie_value for ch in ";\r\n"):
        return None
    return cookie_name, cookie_value


def _cookie_header_from_any(value: Any) -> str:
    if value in (None, "", [], {}):
        return ""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ""
        if text.startswith(("[", "{")):
            try:
                return _cookie_header_from_any(json.loads(text))
            except Exception:
                return text
        return text
    pairs: list[str] = []
    if isinstance(value, dict):
        if "name" in value and "value" in value:
            pair = _valid_cookie_pair(value.get("name"), value.get("value"))
            return f"{pair[0]}={pair[1]}" if pair else ""
        iterable = value.items()
        for name, cookie_value in iterable:
            if isinstance(cookie_value, (dict, list)):
                continue
            pair = _valid_cookie_pair(name, cookie_value)
            if pair:
                pairs.append(f"{pair[0]}={pair[1]}")
    elif isinstance(value, list):
        for item in value:
            if not isinstance(item, dict):
                continue
            pair = _valid_cookie_pair(item.get("name"), item.get("value"))
            if pair:
                pairs.append(f"{pair[0]}={pair[1]}")
    return "; ".join(dict.fromkeys(pairs))


def _cookie_records_to_header(records: list[dict[str, Any]]) -> str:
    return _cookie_header_from_any(records)


def _merge_cookie_headers(*headers: Any) -> str:
    pairs: dict[str, str] = {}
    for header in headers:
        raw = _cookie_header_from_any(header)
        if not raw:
            continue
        for item in raw.split(";"):
            if "=" not in item:
                continue
            name, value = item.split("=", 1)
            pair = _valid_cookie_pair(name.strip(), value.strip())
            if pair:
                pairs[pair[0]] = pair[1]
    return "; ".join(f"{name}={value}" for name, value in pairs.items())


def _auth_token_cookie(token: str) -> str:
    pair = _valid_cookie_pair("authToken", token)
    return f"{pair[0]}={pair[1]}" if pair else ""


def _clip(value: Any, left: int = 10, right: int = 6) -> str:
    text = str(value or "").strip()
    if len(text) <= left + right + 3:
        return text
    return f"{text[:left]}...{text[-right:]}"


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(float(str(value).strip()))
    except Exception:
        return default


def _ms_to_iso(value: Any) -> str:
    raw = _safe_int(value)
    if raw <= 0:
        return ""
    seconds = raw / 1000 if raw > 10_000_000_000 else raw
    try:
        return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")
    except Exception:
        return ""


def _days_until_ms(value: Any) -> int | None:
    raw = _safe_int(value)
    if raw <= 0:
        return None
    seconds = raw / 1000 if raw > 10_000_000_000 else raw
    return max(math.floor((seconds - datetime.now(timezone.utc).timestamp()) / 86400), 0)


def _email_domain(email: Any) -> str:
    text = str(email or "").strip()
    if "@" not in text:
        return ""
    return text.rsplit("@", 1)[1].strip().lower()


def _response_text(response: Any) -> str:
    try:
        return str(response.text or "")
    except Exception:
        return ""


def _normalize_frontend_path(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return FREEBEAT_DEFAULT_FRONTEND_PATH
    if text.startswith(FREEBEAT_BASE):
        text = text[len(FREEBEAT_BASE) :]
    if text.startswith("http://") or text.startswith("https://"):
        return text
    if not text.startswith("/"):
        text = f"/{text}"
    return text.rstrip("/") or "/"


def _display_path(value: str) -> str:
    try:
        parsed = re.match(r"^https?://[^/]+(?P<path>/.*)?$", value)
        if parsed:
            return parsed.group("path") or "/"
    except Exception:
        pass
    return value or "/"


def _is_server_action_not_found(response: Any) -> bool:
    if getattr(response, "status_code", None) != 404:
        return False
    return "server action not found" in _response_text(response).lower()


def _extract_login_action_id(value: Any) -> str:
    text = str(value or "")
    patterns = (
        r"createServerReference\)?\s*\(\s*['\"]([0-9a-f]{40,64})['\"][^)]{0,1200}?loginWithCode",
        r"['\"]([0-9a-f]{40,64})['\"][^\n]{0,1200}?['\"]loginWithCode['\"]",
        r"['\"]loginWithCode['\"][^\n]{0,1200}?['\"]([0-9a-f]{40,64})['\"]",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return match.group(1).lower()
    return ""


def _next_chunk_urls(html: Any, page_url: str) -> list[str]:
    sources = re.findall(r"<script\b[^>]*\bsrc=['\"]([^'\"]+)['\"]", str(html or ""), flags=re.IGNORECASE)
    urls = []
    for source in reversed(sources):
        source = source.replace("&amp;", "&")
        if "/_next/static/chunks/" not in source:
            continue
        urls.append(urljoin(page_url, source))
    return list(dict.fromkeys(urls))


def _router_state_for_frontend_path(path: str) -> str:
    normalized = _normalize_frontend_path(path)
    if normalized == FREEBEAT_EN_FRONTEND_PATH:
        return FREEBEAT_EN_NEXT_ROUTER_STATE_TREE
    if normalized == FREEBEAT_ROOT_FRONTEND_PATH:
        return FREEBEAT_ROOT_NEXT_ROUTER_STATE_TREE
    if normalized == FREEBEAT_ZH_VIDEO_FRONTEND_PATH:
        return FREEBEAT_ZH_VIDEO_NEXT_ROUTER_STATE_TREE
    if normalized == FREEBEAT_LEGACY_FRONTEND_PATH:
        return FREEBEAT_LEGACY_NEXT_ROUTER_STATE_TREE
    return FREEBEAT_DEFAULT_NEXT_ROUTER_STATE_TREE


def _accept_language_for_frontend_path(path: str) -> str:
    normalized = _normalize_frontend_path(path)
    if normalized == FREEBEAT_LEGACY_FRONTEND_PATH:
        return FREEBEAT_TW_ACCEPT_LANGUAGE
    if normalized == FREEBEAT_ZH_VIDEO_FRONTEND_PATH:
        return FREEBEAT_ZH_ACCEPT_LANGUAGE
    if normalized == FREEBEAT_EN_FRONTEND_PATH:
        return FREEBEAT_EN_ACCEPT_LANGUAGE
    return FREEBEAT_ACCEPT_LANGUAGE


def _json_from_response(response: Any) -> dict[str, Any]:
    text = _response_text(response).strip()
    if not text:
        return {"code": 0, "msg": "", "data": None}
    try:
        payload = response.json()
    except Exception:
        try:
            payload = json.loads(text)
        except Exception as exc:
            headers = {}
            try:
                headers = {str(k).lower(): str(v) for k, v in dict(response.headers or {}).items()}
            except Exception:
                pass
            # A 200 HTML body here means the request landed on a Next.js page
            # instead of the /api/proxy route (redirect, locale middleware or
            # a broken deployment). Record where it actually landed so the
            # next occurrence is diagnosable from the log alone.
            diag = [f"content-type={headers.get('content-type') or 'unknown'}"]
            final_url = str(getattr(response, "url", "") or "")
            if final_url:
                diag.append(f"final-url={final_url}")
            history = getattr(response, "history", None) or []
            hops = []
            for hop in history:
                hop_headers = {}
                try:
                    hop_headers = {str(k).lower(): str(v) for k, v in dict(hop.headers or {}).items()}
                except Exception:
                    pass
                hops.append(
                    f"{getattr(hop, 'status_code', '?')}->{hop_headers.get('location') or getattr(hop, 'url', '')}"
                )
            if hops:
                diag.append(f"redirects=[{'; '.join(hops)}]")
            for name in ("x-matched-path", "x-vercel-id", "location"):
                if headers.get(name):
                    diag.append(f"{name}={headers[name]}")
            snippet = text[:200].replace("\n", " ")
            raise RuntimeError(
                f"Freebeat API returned non-JSON body ({', '.join(diag)}): {snippet}"
            ) from exc
    if isinstance(payload, dict):
        return payload
    return {"code": 0, "msg": "", "data": payload}


def _validate_api_payload(payload: dict[str, Any], *, label: str) -> dict[str, Any]:
    if "code" not in payload:
        return payload
    code = payload.get("code")
    if code in (0, "0", None):
        return payload
    msg = str(payload.get("msg") or payload.get("message") or "").strip()
    snippet = _json_dumps(payload)[:300]
    raise RuntimeError(f"Freebeat {label} rejected: code={code} msg={msg or snippet}")


def is_terminal_freebeat_error(message: Any) -> bool:
    """重试也不会自愈的 Freebeat 错误（纯函数）：会话已被踢/失效（401、
    logged in an another device）或服务端验证拒绝（Verification failed）。
    这类错误继续同 token 重试只会刷屏并放大请求量，应立即上抛，
    由上层标记账号需重新登录/授权。"""
    lowered = str(message or "").lower()
    return any(marker in lowered for marker in (
        "http 401",
        "logged in an another device",
        "logged in on another device",
        "you have been logged out",
        "verification failed",
        "invalid token",
        "token expired",
        "unauthorized",
    ))


def _is_send_code_already_sent(payload: dict[str, Any]) -> bool:
    code = payload.get("code")
    msg = str(payload.get("msg") or payload.get("message") or "").strip().lower()
    return code in (409, "409") and "already" in msg and "sent" in msg


def _extract_login_payload(text: str) -> dict[str, Any]:
    """Parse Next.js text/x-component response and return the login result object."""
    raw = str(text or "").strip()
    if not raw:
        raise RuntimeError("Freebeat login returned an empty response")

    candidates: list[Any] = []
    try:
        candidates.append(json.loads(raw))
    except Exception:
        pass

    for line in raw.splitlines():
        _, sep, tail = line.partition(":")
        if not sep:
            continue
        payload = tail.strip()
        if not payload.startswith("{"):
            continue
        try:
            candidates.append(json.loads(payload))
        except Exception:
            continue

    for item in candidates:
        if not isinstance(item, dict):
            continue
        if "code" in item:
            _validate_api_payload(item, label="WebLogin")
            data = item.get("data")
            if isinstance(data, dict) and (
                data.get("token") or data.get("accessToken") or data.get("deviceToken")
            ):
                return item
            if item.get("code") in (0, "0") and isinstance(data, dict):
                return item

    snippet = raw[:500].replace("\n", "\\n")
    raise RuntimeError(f"Freebeat login response did not include token payload: {snippet}")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _boolish(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _credit_value(credits: dict[str, Any], key: str) -> int:
    return _safe_int(credits.get(key), 0)



_CREDIT_PART_KEYS = ("free", "boost", "event", "membership")
_CREDIT_REMAINING_KEYS = ("remainingCredits", "remaining_credits", "availableCredits", "available_credits", "balance", "remaining", "available")
_CREDIT_TOTAL_KEYS = ("totalCredits", "total_credits", "total")


def _find_credits_dict(node: Any, depth: int = 0) -> dict[str, Any]:
    """递归找含积分字段的字典（data / data.credits / data.balance 等嵌套）。"""
    if depth > 4 or not isinstance(node, dict):
        return {}
    markers = set(_CREDIT_PART_KEYS) | set(_CREDIT_REMAINING_KEYS) | set(_CREDIT_TOTAL_KEYS) | {"userSubscriptionType"}
    if any(key in markers and not isinstance(node.get(key), (dict, list)) for key in node):
        return node
    for key in ("credits", "data", "balance", "result", "account", "user"):
        found = _find_credits_dict(node.get(key), depth + 1)
        if found:
            return found
    for value in node.values():
        found = _find_credits_dict(value, depth + 1)
        if found:
            return found
    return {}


def parse_freebeat_credits(payload: Any) -> dict[str, Any]:
    """解析 findCredits 响应，返回归一化积分与 remaining 计算来源。

    remaining 口径：remainingCredits/availableCredits/balance 优先；
    其次分项 free+boost+event+membership 求和（分项是可用额度构成，
    totalCredits 可能含已用/总量，与分项和不一致时以分项和为准）；
    最后 totalCredits。
    """
    credits = _find_credits_dict(payload if isinstance(payload, dict) else {})
    parts = {key: _credit_value(credits, key) for key in _CREDIT_PART_KEYS}
    # 分项别名 freeCredits 等
    for key in _CREDIT_PART_KEYS:
        if not parts[key]:
            parts[key] = _credit_value(credits, f"{key}Credits") or _credit_value(credits, f"{key}_credits")
    parts_sum = sum(parts.values())
    has_parts = any(key in credits or f"{key}Credits" in credits for key in _CREDIT_PART_KEYS)
    total = 0
    total_key = ""
    for key in _CREDIT_TOTAL_KEYS:
        if credits.get(key) not in (None, ""):
            total = _safe_int(credits.get(key))
            total_key = key
            break
    remaining = None
    source = ""
    for key in _CREDIT_REMAINING_KEYS:
        if credits.get(key) not in (None, ""):
            remaining = _safe_int(credits.get(key))
            source = key
            break
    if remaining is None and has_parts:
        remaining = parts_sum
        source = "parts_sum(free+boost+event+membership)"
    if remaining is None:
        remaining = total
        source = total_key or "none"
    return {
        "credits": credits,
        "remaining_credits": remaining,
        "remaining_source": source,
        "total_credits": total,
        "parts": parts,
        "parts_sum": parts_sum,
        "fields": {k: v for k, v in credits.items() if isinstance(v, (int, float)) or (isinstance(v, str) and v.replace(".", "", 1).isdigit())},
    }

def _total_credits_from_state(state: dict[str, Any] | None) -> int | None:
    if not isinstance(state, dict):
        return None
    if isinstance(state.get("credits"), dict) and state["credits"]:
        return parse_freebeat_credits(state["credits"])["remaining_credits"]
    if isinstance(state.get("credits_payload"), dict) and state["credits_payload"]:
        return parse_freebeat_credits(state["credits_payload"])["remaining_credits"]
    for container in (state.get("summary"), state.get("account_overview"), state):
        if isinstance(container, dict):
            for key in ("remaining_credits", "total_credits"):
                if container.get(key) not in (None, ""):
                    return _safe_int(container.get(key), 0)
    return None


def summarize_freebeat_account_state(state: dict[str, Any], *, fallback_email: str = "") -> dict[str, Any]:
    login = dict(state.get("login") or {})
    login_data = dict(login.get("data") or login)
    credits = dict(state.get("credits") or {})
    signin = dict(state.get("signin_status") or state.get("signin") or {})
    token = str(state.get("token") or login_data.get("token") or login_data.get("accessToken") or "").strip()
    user_id = str(state.get("user_id") or login_data.get("userId") or login_data.get("user_id") or "").strip()
    expire_time = login_data.get("expireTime") or state.get("expire_time") or state.get("token_expire_time_ms")

    parsed_credits = parse_freebeat_credits(credits)
    credits = parsed_credits["credits"] or credits
    total_credits = parsed_credits["remaining_credits"]
    free_credits = parsed_credits["parts"]["free"]
    boost_credits = parsed_credits["parts"]["boost"]
    event_credits = parsed_credits["parts"]["event"]
    membership_credits = parsed_credits["parts"]["membership"]
    subscription_type = str(credits.get("userSubscriptionType") or login_data.get("member") or "0").strip()
    is_member = _boolish(login_data.get("vip")) or membership_credits > 0 or subscription_type not in {"", "0", "free"}
    plan_name = "Member" if is_member else "Free"
    plan_state = "subscribed" if is_member else "free"
    signed_today = bool(signin.get("signedToday"))
    can_sign_in = bool(signin.get("canSignIn"))
    token_expire_at = _ms_to_iso(expire_time)
    token_expire_days = _days_until_ms(expire_time)

    chips = [f"积分 {total_credits}"]
    chips.append("今日已签到" if signed_today else "今日未签到")
    if token_expire_days is not None:
        chips.append(f"Token {token_expire_days}天")

    summary: dict[str, Any] = {
        "valid": bool(token and (credits or state.get("valid", True))),
        "email": str(state.get("email") or login_data.get("email") or fallback_email or "").strip(),
        "remote_email": str(state.get("email") or fallback_email or "").strip(),
        "user_id": user_id,
        "account_id": user_id,
        "plan": plan_name,
        "plan_name": plan_name,
        "plan_state": plan_state,
        "remaining_credits": str(total_credits),
        "total_credits": total_credits,
        "credits_total_raw": parsed_credits["total_credits"],
        "credits_remaining_source": parsed_credits["remaining_source"],
        "free_credits": free_credits,
        "boost_credits": boost_credits,
        "event_credits": event_credits,
        "membership_credits": membership_credits,
        "user_subscription_type": subscription_type,
        "signed_today": signed_today,
        "can_sign_in": can_sign_in,
        "next_refresh_at": signin.get("nextRefreshAt") or "",
        "next_refresh_at_iso": _ms_to_iso(signin.get("nextRefreshAt")),
        "server_utc_date": str(signin.get("serverUtcDate") or ""),
        "token_expire_time_ms": _safe_int(expire_time),
        "token_expire_at": token_expire_at,
        "token_expire_in_days": token_expire_days,
        "last_keepalive_at": str(state.get("last_keepalive_at") or ""),
        "account_state_partial": bool(state.get("account_state_partial")),
        "account_state_error": str(state.get("account_state_error") or ""),
        "last_questionnaire_status": str(state.get("last_questionnaire_status") or ""),
        "last_daily_sign_in_status": str(state.get("last_daily_sign_in_status") or ""),
        "credits": credits,
        "signin": signin,
        "chips": chips,
    }
    summary["account_overview"] = {
        key: value
        for key, value in summary.items()
        if key not in {"account_overview", "credits", "signin"}
    }
    return summary


def partial_freebeat_account_state(token: str, *, client: Any = None, error: Any = "") -> dict[str, Any]:
    state: dict[str, Any] = {
        "token": str(token or "").strip(),
        "credits": {},
        "signin_status": {},
        "credits_payload": {},
        "signin_payload": {},
        "last_keepalive_at": _now_iso(),
        "account_state_partial": True,
        "account_state_error": str(error or ""),
        "valid": True,
    }
    if client is not None and hasattr(client, "auth_state"):
        try:
            state.update(client.auth_state())
        except Exception:
            pass
    return state


def extract_freebeat_account_context(account: Account | Any) -> dict[str, str]:
    extra = dict(getattr(account, "extra", {}) or {})
    overview = extra.get("account_overview") if isinstance(extra.get("account_overview"), dict) else {}
    legacy_extra = overview.get("legacy_extra") if isinstance(overview.get("legacy_extra"), dict) else {}
    cookies_header = _cookie_header_from_any(
        overview.get("cookies") or overview.get("cookie_header")
        or extra.get("cookies") or extra.get("cookie_header") or extra.get("freebeat_cookies")
        or legacy_extra.get("cookies") or legacy_extra.get("cookie_header")
    )
    cookie_token = ""
    for pair in cookies_header.split(";"):
        _name, _, _value = pair.strip().partition("=")
        if _name == "authToken" and _value:
            cookie_token = _value
            break
    token = (
        extra.get("access_token")
        or extra.get("accessToken")
        or extra.get("token")
        or extra.get("device_token")
        or extra.get("legacy_token")
        or getattr(account, "token", "")
        or ""
    )
    return {
        "token": str(token or "").strip(),
        "access_token": str(overview.get("access_token") or overview.get("accessToken") or cookie_token or extra.get("access_token") or extra.get("accessToken") or token or "").strip(),
        "device_token": str(extra.get("device_token") or extra.get("deviceToken") or "").strip(),
        "user_id": str(extra.get("user_id") or extra.get("userId") or getattr(account, "user_id", "") or "").strip(),
        "email": str(extra.get("email") or getattr(account, "email", "") or "").strip(),
        "expire_time": str(extra.get("expire_time") or extra.get("expireTime") or "").strip(),
        "cookies": cookies_header,
    }


class FreebeatClient:
    def __init__(
        self,
        *,
        proxy: str | None = None,
        log_fn: Callable[[str], None] = print,
        cookie_header: str = "",
        cookies: Any = None,
        frontend_path: str = "",
        deployment_id: str = "",
    ):
        self._log = log_fn
        self._cookie_header = _cookie_header_from_any(cookie_header or cookies)
        self.frontend_path = _normalize_frontend_path(frontend_path)
        self.frontend_url = self._url(self.frontend_path)
        self._deployment_id = str(deployment_id or "").strip()
        self._next_action_id = ""
        proxies = {"http": proxy, "https": proxy} if proxy else None
        self.s = Session(impersonate="chrome", proxies=proxies, timeout=30)
        self.s.headers.update(
            {
                "accept": "*/*",
                "accept-language": FREEBEAT_ACCEPT_LANGUAGE,
                "referer": self.frontend_url,
                "sec-ch-ua": FREEBEAT_SEC_CH_UA,
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": '"Windows"',
                "fb-language": "en",
                "x-platform-type": "web",
                "user-agent": FREEBEAT_USER_AGENT,
            }
        )

    def log(self, message: str) -> None:
        self._log(message)

    def cookie_records(self) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        try:
            jar = self.s.cookies.jar
        except Exception:
            return records
        for cookie in list(jar):
            if not isinstance(cookie, Cookie):
                continue
            domain = str(cookie.domain or "")
            if domain and not any(domain.lstrip(".").endswith(item) for item in FREEBEAT_COOKIE_DOMAINS):
                continue
            records.append(
                {
                    "name": cookie.name,
                    "value": cookie.value,
                    "domain": cookie.domain,
                    "path": cookie.path or "/",
                    "expires": cookie.expires,
                    "secure": bool(cookie.secure),
                }
            )
        return records

    def cookie_header(self) -> str:
        header = _cookie_records_to_header(self.cookie_records())
        return header or self._cookie_header

    def merge_cookie_header(self, cookie_header: Any) -> str:
        self._cookie_header = _merge_cookie_headers(self._cookie_header, cookie_header)
        return self._cookie_header

    def update_deployment_id(self, deployment_id: Any) -> str:
        value = str(deployment_id or "").strip()
        if re.fullmatch(r"dpl_[A-Za-z0-9]+", value):
            self._deployment_id = value
        return self._deployment_id

    def update_next_action_id(self, action_id: Any) -> str:
        value = str(action_id or "").strip().lower()
        if re.fullmatch(r"[0-9a-f]{40,64}", value):
            self._next_action_id = value
        return self._next_action_id

    def auth_state(self) -> dict[str, Any]:
        cookie_header = self.cookie_header()
        return {
            "cookies": cookie_header,
            "cookie_header": cookie_header,
            "freebeat_cookies": self.cookie_records(),
        }

    def _url(self, path_or_url: str, *, base: str = FREEBEAT_BASE) -> str:
        raw = str(path_or_url or "").strip()
        if raw.startswith("http://") or raw.startswith("https://"):
            return raw
        if not raw.startswith("/"):
            raw = f"/{raw}"
        return f"{base}{raw}"

    def _frontend_headers(
        self,
        *,
        accept: str = "application/json, text/plain, */*",
        content_type: str = "",
        token: str = "",
        include_cookie: bool = True,
        include_fetch_headers: bool = True,
    ) -> dict[str, str]:
        request_headers = {
            "accept": accept,
            "accept-language": FREEBEAT_ACCEPT_LANGUAGE,
            "referer": self.frontend_url,
            "sec-ch-ua": FREEBEAT_SEC_CH_UA,
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
            "user-agent": FREEBEAT_USER_AGENT,
        }
        if include_fetch_headers:
            request_headers["fb-language"] = "en"
            request_headers["x-platform-type"] = "web"
            request_headers["priority"] = "u=1, i"
            request_headers["sec-fetch-dest"] = "empty"
            request_headers["sec-fetch-mode"] = "cors"
            request_headers["sec-fetch-site"] = "same-origin"
        if content_type:
            request_headers["content-type"] = content_type
        if token:
            request_headers["Authorization"] = token
            request_headers["token"] = token
            request_headers["udt"] = token
        if include_cookie:
            cookie_header = self.cookie_header() or _auth_token_cookie(token)
            if cookie_header:
                request_headers["cookie"] = cookie_header
        return request_headers

    def _warmup_frontend_session(self) -> None:
        try:
            response = self.s.get(
                self.frontend_url,
                headers=self._frontend_headers(
                    accept=(
                        "text/html,application/xhtml+xml,application/xml;q=0.9,"
                        "image/avif,image/webp,image/apng,*/*;q=0.8"
                    ),
                    include_cookie=False,
                    include_fetch_headers=False,
                ),
            )
            text = _response_text(response)
            match = re.search(r"\bdpl_[A-Za-z0-9]+", text)
            if match:
                discovered_deployment_id = match.group(0)
                if self._deployment_id and self._deployment_id != discovered_deployment_id:
                    self.log("Freebeat frontend deployment changed; using the current deployment id")
                self.update_deployment_id(discovered_deployment_id)
            discovered_action_id = _extract_login_action_id(text)
            if not discovered_action_id:
                headers = self._frontend_headers(
                    accept="*/*",
                    include_cookie=True,
                    include_fetch_headers=False,
                )
                for chunk_url in _next_chunk_urls(text, self.frontend_url)[:48]:
                    try:
                        chunk_response = self.s.get(chunk_url, headers=headers)
                    except Exception:
                        continue
                    if getattr(chunk_response, "status_code", 0) != 200:
                        continue
                    discovered_action_id = _extract_login_action_id(_response_text(chunk_response))
                    if discovered_action_id:
                        break
            if discovered_action_id:
                self.update_next_action_id(discovered_action_id)
                self.log("Freebeat login action discovered from current frontend bundle")
            self.log(f"GET {_display_path(self.frontend_path)} warmup -> {response.status_code}")
        except Exception as exc:
            self.log(f"Freebeat frontend warmup failed: {exc}")

    def _api_json(
        self,
        method: str,
        path_or_url: str,
        *,
        json_body: Any = None,
        token: str = "",
        headers: dict[str, str] | None = None,
        label: str = "api",
        base: str = FREEBEAT_BASE,
        validate_code: bool = True,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        request_headers = self._frontend_headers(
            content_type="application/json" if json_body is not None else "",
            token=token,
        )
        if json_body is not None and base == FREEBEAT_BASE:
            request_headers["origin"] = FREEBEAT_BASE
        if headers:
            request_headers.update(headers)
        data = _json_dumps(json_body) if json_body is not None else None
        url = self._url(path_or_url, base=base)
        response = None
        for attempt in range(2):
            request_kwargs = {
                "headers": request_headers,
                "data": data,
            }
            if timeout_seconds is not None:
                request_kwargs["timeout"] = max(0.1, float(timeout_seconds))
            response = self.s.request(
                method.upper(),
                url,
                **request_kwargs,
            )
            if response.status_code == 403 and attempt == 0 and base == FREEBEAT_BASE:
                self.log(f"{method.upper()} {path_or_url} -> 403, warming up frontend session and retrying")
                self._warmup_frontend_session()
                continue
            break
        self.log(f"{method.upper()} {path_or_url} -> {response.status_code}")
        if response.status_code != 200:
            snippet = _response_text(response)[:300]
            raise RuntimeError(f"Freebeat {label} failed: HTTP {response.status_code} {snippet}")
        payload = _json_from_response(response)
        return _validate_api_payload(payload, label=label) if validate_code else payload

    def send_email_verify_code(
        self,
        email: str,
        *,
        verify_source: str = FREEBEAT_DEFAULT_VERIFY_SOURCE,
        turnstile_token: str = "",
    ) -> dict[str, Any]:
        payload = {"email": str(email).strip(), "verifySource": str(verify_source or FREEBEAT_DEFAULT_VERIFY_SOURCE)}
        token = str(turnstile_token or "").strip()
        if token:
            payload["turnstileToken"] = token
        domain = _email_domain(email)
        label = f"sendEmailVerifyCodeV2 domain={domain}" if domain else "sendEmailVerifyCodeV2"
        result = self._api_json("POST", FREEBEAT_SEND_CODE_PATH, json_body=payload, label=label, validate_code=False)
        if _is_send_code_already_sent(result):
            self.log("Freebeat login code was already sent; continuing to wait for mailbox code")
            return result
        return _validate_api_payload(result, label=label)

    def verify_email_code(
        self,
        email: str,
        code: str,
        *,
        next_action: str | None = None,
        next_router_state_tree: str | None = None,
    ) -> dict[str, Any]:
        email = str(email or "").strip()
        code = str(code or "").strip()
        if not email:
            raise RuntimeError("Freebeat login requires email")
        if not re.fullmatch(r"\d{4,8}", code):
            raise RuntimeError(f"Freebeat email verification code is invalid: {code!r}")

        self._warmup_frontend_session()
        explicit_action_id = str(next_action or "").strip()
        primary_action_id = explicit_action_id or self._next_action_id or FREEBEAT_DEFAULT_NEXT_ACTION
        action_ids = [primary_action_id]
        if not explicit_action_id:
            action_ids.extend(
                action_id
                for action_id in FREEBEAT_FALLBACK_NEXT_ACTIONS
                if action_id and action_id not in action_ids
            )
        router_state = str(next_router_state_tree or _router_state_for_frontend_path(self.frontend_path)).strip()
        accept_language = _accept_language_for_frontend_path(self.frontend_path)
        body = _json_dumps([{"email": email, "code": code}])
        attempts = [(self.frontend_path, self.frontend_url, router_state, accept_language)]
        if next_router_state_tree is None:
            fallback_routes = (
                (
                    FREEBEAT_LEGACY_FRONTEND_PATH,
                    FREEBEAT_LEGACY_NEXT_ROUTER_STATE_TREE,
                    FREEBEAT_TW_ACCEPT_LANGUAGE,
                ),
                (
                    FREEBEAT_EN_FRONTEND_PATH,
                    FREEBEAT_EN_NEXT_ROUTER_STATE_TREE,
                    FREEBEAT_EN_ACCEPT_LANGUAGE,
                ),
                (
                    FREEBEAT_ROOT_FRONTEND_PATH,
                    FREEBEAT_ROOT_NEXT_ROUTER_STATE_TREE,
                    FREEBEAT_EN_ACCEPT_LANGUAGE,
                ),
                (
                    FREEBEAT_ZH_VIDEO_FRONTEND_PATH,
                    FREEBEAT_ZH_VIDEO_NEXT_ROUTER_STATE_TREE,
                    FREEBEAT_ZH_ACCEPT_LANGUAGE,
                ),
            )
            for path, state_tree, language in fallback_routes:
                if path == self.frontend_path:
                    continue
                attempts.append((path, self._url(path), state_tree, language))

        response = None
        for action_index, action_id in enumerate(action_ids):
            for index, (path, url, state_tree, accept_language) in enumerate(attempts):
                headers = {
                    "accept": "text/x-component",
                    "accept-language": accept_language,
                    "cache-control": "no-cache",
                    "content-type": "text/plain;charset=UTF-8",
                    "origin": FREEBEAT_BASE,
                    "pragma": "no-cache",
                    "referer": url,
                    "next-action": action_id,
                    "priority": "u=1, i",
                    "sec-ch-ua": FREEBEAT_SEC_CH_UA,
                    "sec-ch-ua-mobile": "?0",
                    "sec-ch-ua-platform": '"Windows"',
                    "sec-fetch-dest": "empty",
                    "sec-fetch-mode": "cors",
                    "sec-fetch-site": "same-origin",
                    "user-agent": FREEBEAT_USER_AGENT,
                }
                cookie_header = self.cookie_header()
                if cookie_header:
                    headers["cookie"] = cookie_header
                if state_tree:
                    headers["next-router-state-tree"] = state_tree
                if self._deployment_id:
                    headers["x-deployment-id"] = self._deployment_id
                response = self.s.post(url, headers=headers, data=body)
                self.log(f"POST {_display_path(path)} WebLogin -> {response.status_code}")
                if response.status_code == 200:
                    break
                if index + 1 < len(attempts) and _is_server_action_not_found(response):
                    self.log("Freebeat WebLogin action not found on current path, retrying alternate route")
                    continue
                break
            if response is not None and response.status_code == 200:
                break
            if (
                response is not None
                and _is_server_action_not_found(response)
                and action_index + 1 < len(action_ids)
            ):
                self.log("Freebeat WebLogin action not found for current server action, retrying fallback action")
                continue
            break
        assert response is not None
        if response.status_code != 200:
            snippet = _response_text(response)[:500]
            raise RuntimeError(f"Freebeat WebLogin failed: HTTP {response.status_code} {snippet}")
        payload = _extract_login_payload(_response_text(response))
        data = dict(payload.get("data") or {})
        token = str(data.get("token") or data.get("accessToken") or data.get("deviceToken") or "").strip()
        if not token:
            raise RuntimeError(f"Freebeat WebLogin did not return token: {_json_dumps(payload)[:300]}")
        self.log(f"Freebeat WebLogin ok: user={data.get('userId', '')} token={_clip(token)}")
        return payload

    def find_credits(self, token: str, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        return self._api_json(
            "GET",
            "/api/proxy/v1/user/credits/findCredits",
            token=token,
            label="findCredits",
            timeout_seconds=timeout_seconds,
        )

    def signin_status(self, token: str, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        return self._api_json(
            "GET",
            "/api/proxy/v1/user/signin/status",
            token=token,
            label="signin/status",
            timeout_seconds=timeout_seconds,
        )

    def signin_submit(self, token: str) -> dict[str, Any]:
        return self._api_json("POST", "/api/proxy/v1/user/signin/submit", json_body={}, token=token, label="signin/submit")

    def questionnaire_check(
        self,
        token: str,
        *,
        questionnaire_code: str = FREEBEAT_ONBOARDING_CODE,
    ) -> dict[str, Any]:
        path = f"/api/proxy/v1/user/questionnaire/check?questionnaireCode={questionnaire_code}"
        return self._api_json("GET", path, token=token, label="questionnaire/check")

    def questionnaire_submit(
        self,
        token: str,
        *,
        questionnaire_code: str = FREEBEAT_ONBOARDING_CODE,
        answers: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        payload = {
            "questionnaireCode": questionnaire_code,
            "source": "TRIGGER",
            "triggerEvent": "register_success",
            "answers": answers or DEFAULT_ONBOARDING_ANSWERS,
        }
        return self._api_json("POST", "/api/proxy/v1/user/questionnaire/submit", json_body=payload, token=token, label="questionnaire/submit")

    def claim_questionnaire(
        self,
        token: str,
        *,
        questionnaire_code: str = FREEBEAT_ONBOARDING_CODE,
        answers: list[dict[str, Any]] | None = None,
        retry_attempts: int = 3,
        retry_delay_seconds: float = 2.0,
        submit_delay_seconds: float = 0.0,
    ) -> dict[str, Any]:
        try:
            check = self.questionnaire_check(token, questionnaire_code=questionnaire_code)
        except Exception as exc:
            check = {"status": "check_failed", "error": str(exc)}
        delay = max(0.0, float(submit_delay_seconds or 0))
        if delay:
            time.sleep(delay)
        attempts = max(1, int(retry_attempts or 1))
        submitted: dict[str, Any] | None = None
        last_error = ""
        for attempt in range(1, attempts + 1):
            try:
                submitted = self.questionnaire_submit(
                    token,
                    questionnaire_code=questionnaire_code,
                    answers=answers,
                )
                break
            except Exception as exc:
                message = str(exc)
                lowered = message.lower()
                if any(marker in lowered for marker in ("already", "duplicate", "submitted", "complete", "已", "重复")):
                    return {
                        "status": "already_claimed",
                        "credits_granted": 0,
                        "check": check,
                        "message": message,
                    }
                last_error = message
                if attempt >= attempts or is_terminal_freebeat_error(message):
                    raise
                self.log(f"Freebeat questionnaire submit failed, retrying ({attempt}/{attempts}): {message}")
                time.sleep(max(0.0, float(retry_delay_seconds or 0)))
        if submitted is None:
            raise RuntimeError(f"Freebeat questionnaire submit failed: {last_error}")
        data = dict(submitted.get("data") or {})
        return {
            "status": "claimed",
            "credits_granted": _safe_int(data.get("creditsGranted")),
            "check": check,
            "submit": submitted,
        }

    def daily_sign_in(
        self,
        token: str,
        *,
        retry_attempts: int = 3,
        retry_delay_seconds: float = 2.0,
        before_status: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        status_available = True
        if before_status is not None:
            before = before_status
        else:
            try:
                before = self.signin_status(token)
            except Exception as exc:
                status_available = False
                before = {"status": "status_failed", "error": str(exc)}
        info = dict(before.get("data") or {})
        if status_available and not info.get("canSignIn"):
            return {
                "status": "already_signed" if info.get("signedToday") else "not_available",
                "reward_amount": 0,
                "before": before,
                "after": before,
            }
        attempts = max(1, int(retry_attempts or 1))
        submitted: dict[str, Any] | None = None
        last_error = ""
        for attempt in range(1, attempts + 1):
            try:
                submitted = self.signin_submit(token)
                break
            except Exception as exc:
                last_error = str(exc)
                if attempt >= attempts or is_terminal_freebeat_error(last_error):
                    raise
                self.log(f"Freebeat sign-in submit failed, retrying ({attempt}/{attempts}): {last_error}")
                time.sleep(max(0.0, float(retry_delay_seconds or 0)))
        if submitted is None:
            raise RuntimeError(f"Freebeat sign-in submit failed: {last_error}")
        submit_info = dict(submitted.get("data") or {})
        return {
            "status": (
                "already_signed"
                if submit_info.get("signedToday") is True and submit_info.get("granted") is False
                else ("signed" if submit_info.get("granted") else "not_granted")
            ),
            "reward_amount": _safe_int(submit_info.get("rewardAmount")),
            "before": before,
            "after": submitted,
        }

    def get_rule_config(self, token: str = "") -> dict[str, Any]:
        return self._api_json("GET", "/api/proxy/v1/aiVideo/getRuleConfig", token=token, label="getRuleConfig")

    def get_model_rule_config(self, token: str, *, model_id: int = 101, business_type: int = 3) -> dict[str, Any]:
        payload = {"businessType": int(business_type), "modelId": int(model_id)}
        return self._api_json(
            "POST",
            "/api/proxy/v1/aiModelConfig/model/getModelRuleConfig",
            json_body=payload,
            token=token,
            label="getModelRuleConfig",
        )

    def fetch_account_state(self, token: str, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        token = str(token or "").strip()
        if not token:
            raise RuntimeError("缺少 Freebeat token")
        credits_payload = self.find_credits(token, timeout_seconds=timeout_seconds)
        parsed = parse_freebeat_credits(credits_payload)
        self.log(
            "Freebeat findCredits 字段: "
            f"{parsed['fields']} -> remaining={parsed['remaining_credits']} "
            f"(来源 {parsed['remaining_source']}, 分项和={parsed['parts_sum']}, totalRaw={parsed['total_credits']})"
        )
        signin_payload = self.signin_status(token, timeout_seconds=timeout_seconds)
        state = {
            "token": token,
            "credits": parsed["credits"],
            "signin_status": dict(signin_payload.get("data") or {}),
            "credits_payload": credits_payload,
            "signin_payload": signin_payload,
            "last_keepalive_at": _now_iso(),
        }
        state.update(self.auth_state())
        return state

    def fetch_account_state_after_reward(
        self,
        token: str,
        *,
        expected_min_total_credits: int | None = None,
        attempts: int = FREEBEAT_REWARD_REFRESH_ATTEMPTS,
        interval_seconds: float = FREEBEAT_REWARD_REFRESH_INTERVAL_SECONDS,
        timeout_seconds: float | None = FREEBEAT_REWARD_REFRESH_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        expected_total = expected_min_total_credits if expected_min_total_credits is not None else None
        total_attempts = max(1, int(attempts or 1))
        wait_seconds = max(0.0, float(interval_seconds or 0))
        last_state: dict[str, Any] | None = None
        last_error: Exception | None = None
        for attempt in range(1, total_attempts + 1):
            try:
                state = self.fetch_account_state(token, timeout_seconds=timeout_seconds)
                last_state = state
                current_total = _total_credits_from_state(state)
                if expected_total is None or current_total is None or current_total >= expected_total:
                    return state
                if attempt < total_attempts:
                    self.log(
                        "Freebeat credits not refreshed yet: "
                        f"{current_total}/{expected_total}, retrying ({attempt}/{total_attempts})"
                    )
            except Exception as exc:
                last_error = exc
                if attempt >= total_attempts or is_terminal_freebeat_error(exc):
                    break
                self.log(f"Freebeat credits refresh failed, retrying ({attempt}/{total_attempts}): {exc}")
            if attempt < total_attempts and wait_seconds:
                time.sleep(wait_seconds)
        if last_state is not None:
            return last_state
        raise last_error or RuntimeError("Freebeat credits refresh failed")


def load_freebeat_account_state(
    account: Any,
    *,
    proxy: str | None = None,
    log_fn: Callable[[str], None] = print,
    force_refresh: bool = False,
    auto_sign_in: bool = False,
    expected_min_total_credits: int | None = None,
) -> dict[str, Any]:
    context = extract_freebeat_account_context(account)
    client = FreebeatClient(proxy=proxy, log_fn=log_fn, cookie_header=context["cookies"])
    token = context["token"]
    if not token:
        raise RuntimeError("缺少 Freebeat token，无法查询账号状态")

    daily_result: dict[str, Any] | None = None
    pre_sign_state: dict[str, Any] | None = None
    if auto_sign_in:
        before_status = None
        try:
            pre_sign_state = client.fetch_account_state(token, timeout_seconds=FREEBEAT_REWARD_REFRESH_TIMEOUT_SECONDS)
            before_status = {"code": 0, "msg": "", "data": dict(pre_sign_state.get("signin_status") or {})}
        except Exception:
            pass
        daily_result = client.daily_sign_in(token, before_status=before_status)
        before_total = _total_credits_from_state(pre_sign_state)
        reward_amount = _safe_int(daily_result.get("reward_amount"))
        if daily_result.get("status") == "signed" and reward_amount > 0 and before_total is not None:
            expected_min_total_credits = max(
                _safe_int(expected_min_total_credits, before_total + reward_amount),
                before_total + reward_amount,
            )
    state = client.fetch_account_state_after_reward(
        token,
        expected_min_total_credits=expected_min_total_credits,
    )
    state.update(
        {
            "email": context["email"],
            "user_id": context["user_id"],
            "expire_time": context["expire_time"],
            "access_token": context["access_token"] or token,
            "device_token": context["device_token"],
            "force_refresh": bool(force_refresh),
        }
    )
    if daily_result:
        state["daily_sign_in"] = daily_result
        state["last_daily_sign_in_status"] = daily_result.get("status", "")
    state["summary"] = summarize_freebeat_account_state(state, fallback_email=context["email"])
    return state

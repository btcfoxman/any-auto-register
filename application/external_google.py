"""外部触发 Google 授权自动注册：请求覆盖项构造与结果脱敏摘要。

复用 GoogleAccountsService.acquire（tkvip 取号 -> 入库 -> Google 登录 ->
按开关自动授权 Freebeat/ElevenLabs/Higgsfield 并同步下游），本模块只负责
把外部请求参数翻译成 overrides，并把结果压成不含密码/token/cookie 的摘要。
"""
from __future__ import annotations

from typing import Any

from application.google_accounts import AUTO_AUTHORIZE_SITES

EXTERNAL_SITES = tuple(site for site, *_ in AUTO_AUTHORIZE_SITES)
_SENSITIVE_KEYS = {
    "password", "token", "access_token", "refresh_token", "primary_token",
    "credentials", "cookies", "cookie_header", "firebase", "proxy_url",
    "google_proxy_url", "api_key", "firebase_api_key",
}


def build_external_overrides(
    *,
    proxy: str = "",
    auto_authorize: bool | None = None,
    sites: list[str] | None = None,
) -> dict[str, Any]:
    """外部参数 -> acquire overrides。

    - proxy 非空时作为 google_proxy_url（粘性绑定到新账号）；空则走
      既有逻辑（设置 google_proxy_url > 代理池负载均衡分配 > 直连）。
    - auto_authorize=None 且 sites=None：不覆盖，按各站设置开关。
    - sites 给定：子集内强制开、子集外强制关。
    - auto_authorize=False：全部关（优先于 sites）。
    - auto_authorize=True 且无 sites：全部开。
    """
    overrides: dict[str, Any] = {}
    if str(proxy or "").strip():
        overrides["google_proxy_url"] = str(proxy).strip()
    if auto_authorize is False:
        for site in EXTERNAL_SITES:
            overrides[f"{site}_auto_authorize"] = False
    elif sites is not None:
        wanted = {str(s).strip().lower() for s in sites}
        for site in EXTERNAL_SITES:
            overrides[f"{site}_auto_authorize"] = site in wanted
    elif auto_authorize is True:
        for site in EXTERNAL_SITES:
            overrides[f"{site}_auto_authorize"] = True
    return overrides


def _site_summary(entry: Any) -> dict[str, Any]:
    entry = entry if isinstance(entry, dict) else {}
    summary: dict[str, Any] = {
        "ok": bool(entry.get("ok")),
        "state": str(entry.get("state") or ""),
        "message": str(entry.get("message") or ""),
    }
    if entry.get("skipped"):
        summary["skipped"] = True
    # 下游同步结果只保留布尔标志，不带账号明细
    for sub_key in ("freebeat_account", "elevenlabs_account", "higgsfield_account"):
        sub = entry.get(sub_key)
        if isinstance(sub, dict):
            for flag in ("keepalive_synced", "ele2api_synced", "firebase_token_present"):
                if flag in sub:
                    summary[flag] = bool(sub[flag])
    return summary


def summarize_external_register_result(result: dict[str, Any] | None) -> dict[str, Any]:
    """acquire 结果 -> 外部摘要（邮箱/Google 状态/各站授权同步，无敏感字段）。"""
    result = result or {}
    accounts = []
    for account in result.get("accounts") or []:
        if not isinstance(account, dict):
            continue
        login = account.get("login") if isinstance(account.get("login"), dict) else {}
        auto = login.get("auto_authorize") if isinstance(login.get("auto_authorize"), dict) else {}
        accounts.append({
            "id": account.get("id"),
            "email": str(account.get("email") or ""),
            "google": {
                "ok": bool(login.get("ok")),
                "state": str(login.get("state") or ""),
                "message": str(login.get("message") or ""),
            },
            "sites": {site: _site_summary(auto.get(site)) for site in EXTERNAL_SITES if site in auto},
        })
    summary = {
        "ok": bool(result.get("ok")),
        "order_sn": str(result.get("order_sn") or ""),
        "goods_id": result.get("goods_id"),
        "sub_id": result.get("sub_id"),
        "accounts": accounts,
        "success_count": sum(1 for a in accounts if a["google"]["ok"]),
        "total_count": len(accounts),
    }
    return _strip_sensitive(summary)


def _strip_sensitive(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_sensitive(v) for k, v in value.items() if k not in _SENSITIVE_KEYS}
    if isinstance(value, list):
        return [_strip_sensitive(v) for v in value]
    return value

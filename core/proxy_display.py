"""代理 URL 脱敏展示：账号列表只显示 scheme://host:port，不回显凭证。"""
from __future__ import annotations

from urllib.parse import urlsplit


def mask_proxy(url: object) -> str:
    """http://user:pass@1.2.3.4:8080 -> http://1.2.3.4:8080。

    无 scheme 的 host:port / user:pass@host:port 也可解析（补 // 后解析，
    展示不带 scheme）；解析不出 host 返回空串。
    """
    text = str(url or "").strip()
    if not text or any(ch.isspace() for ch in text):
        return ""
    try:
        parts = urlsplit(text if "://" in text else f"//{text}")
        host = parts.hostname or ""
        if not host:
            return ""
        if ":" in host and not host.startswith("["):  # IPv6
            host = f"[{host}]"
        port = parts.port
    except ValueError:
        return ""
    display = f"{host}:{port}" if port else host
    return f"{parts.scheme}://{display}" if parts.scheme else display


def proxy_display_from_overview(overview: dict | None) -> str:
    """从账号 overview 取代理展示值：google_proxy_url 优先，其次 proxy_url。"""
    data = overview or {}
    for key in ("google_proxy_url", "proxy_url"):
        display = mask_proxy(data.get(key))
        if display:
            return display
    return ""

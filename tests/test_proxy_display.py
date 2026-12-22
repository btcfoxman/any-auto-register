"""账号列表代理 IP 脱敏展示：mask_proxy 纯函数 + 公开序列化不含凭证。"""
from application.accounts import AccountsService
from application.google_accounts import GoogleAccountsService
from core.proxy_display import mask_proxy, proxy_display_from_overview
from domain.accounts import AccountRecord


def test_mask_proxy_hides_credentials():
    assert mask_proxy("http://user:pass@1.2.3.4:8080") == "http://1.2.3.4:8080"
    assert mask_proxy("socks5://u:p@proxy.example.com:1080") == "socks5://proxy.example.com:1080"
    assert mask_proxy("http://1.2.3.4:8080") == "http://1.2.3.4:8080"
    assert mask_proxy("1.2.3.4:8080") == "1.2.3.4:8080"
    assert mask_proxy("user:pass@1.2.3.4:8080") == "1.2.3.4:8080"
    assert mask_proxy("") == ""
    assert mask_proxy(None) == ""
    assert mask_proxy("not a proxy") == ""


def test_proxy_display_from_overview_priority():
    assert proxy_display_from_overview(
        {"google_proxy_url": "http://u:p@5.6.7.8:3128", "proxy_url": "http://9.9.9.9:80"}
    ) == "http://5.6.7.8:3128"
    assert proxy_display_from_overview({"proxy_url": "socks5://u:p@9.9.9.9:1080"}) == "socks5://9.9.9.9:1080"
    assert proxy_display_from_overview({}) == ""


def _record(platform, overview):
    return AccountRecord(
        id=1, platform=platform, email="a@example.com", password="x",
        user_id="", primary_token="", trial_end_time=None, cashier_url="",
        lifecycle_status="registered", validity_status="", plan_state="",
        plan_name="", display_status="", overview=overview,
        display_summary={}, credentials={}, provider_accounts=[],
        provider_resources=[], created_at=None, updated_at=None,
    )


def test_public_serialize_strips_raw_proxy():
    item = _record("freebeat", {"proxy_url": "http://user:secret@1.2.3.4:8080"})
    public = AccountsService._serialize(item, public=True)
    assert public["overview"]["proxy_display"] == "http://1.2.3.4:8080"
    assert "proxy_url" not in public["overview"]
    assert "secret" not in str(public["overview"])
    # 内部序列化保留原文（粘性代理/轮换依赖），同时带脱敏展示
    internal = AccountsService._serialize(item)
    assert internal["overview"]["proxy_url"] == "http://user:secret@1.2.3.4:8080"
    assert internal["overview"]["proxy_display"] == "http://1.2.3.4:8080"


def test_google_public_proxy_display():
    account = {
        "email": "a@example.com", "password": "x",
        "overview": {"google_proxy_url": "socks5://u:secret@5.6.7.8:1080"},
    }
    public = GoogleAccountsService._public(account)
    assert public["overview"]["proxy_display"] == "socks5://5.6.7.8:1080"
    assert public["overview"]["google_proxy_set"] is True
    assert "google_proxy_url" not in public["overview"]
    assert "secret" not in str(public)

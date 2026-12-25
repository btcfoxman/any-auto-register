"""Google 授权邮箱：卡密解析、tkvip 取号、登录页分类、保活到期判定。"""
from __future__ import annotations

import pytest

from core.google_profile import (
    DEFAULT_TKVIP_GOODS_ID,
    DEFAULT_TKVIP_SUB_ID,
    GoogleProfileConfig,
    TkvipClient,
    TkvipRejected,
    classify_google_page,
    is_cloudflare_challenge,
    parse_account_lines,
    parse_google_card,
    parse_google_cards,
    profile_dir_for,
    profile_key,
)


def test_parse_pipe_card():
    card = parse_google_card("zhanghaoxxx@gmail.com|mimayyy")
    assert card == {"email": "zhanghaoxxx@gmail.com", "password": "mimayyy", "extra": ""}


def test_parse_pipe_card_with_prefixes_and_extra():
    # 仅 账号|密码 两段：第二个 | 之后都算密码的一部分，不再拆 extra
    card = parse_google_card("账号:a@b.example|密码:pw123|recovery")
    assert card["email"] == "a@b.example"
    assert card["password"] == "pw123|recovery"
    assert card["extra"] == ""


def test_parse_legacy_dash_card():
    card = parse_google_card("账号:xxx@gmail.com----mmm密码----no----https://example.com/login")
    assert card["email"] == "xxx@gmail.com"
    assert card["password"] == "mmm密码"


def test_parse_cards_multiline_and_list():
    cards = parse_google_cards("a@x.example|pw1\nb@x.example|pw2\n")
    assert [c["email"] for c in cards] == ["a@x.example", "b@x.example"]
    assert parse_google_cards(["a@x.example|pw1"])[0]["password"] == "pw1"
    with pytest.raises(ValueError):
        parse_google_cards("")


def test_parse_account_lines_rejects_garbage():
    with pytest.raises(ValueError):
        parse_account_lines("not-an-account")
    with pytest.raises(ValueError):
        parse_google_card("has space|pw")
    with pytest.raises(ValueError):
        parse_google_card("a@gmail.com|")


def test_default_goods_ids():
    config = GoogleProfileConfig()
    assert (config.tkvip_goods_id, config.tkvip_sub_id) == (3283, 4765)
    assert (DEFAULT_TKVIP_GOODS_ID, DEFAULT_TKVIP_SUB_ID) == (3283, 4765)


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200
        self.text = ""

    def json(self):
        return self._payload


class _FakeSession:
    """模拟 tkvip：下单 -> 第一次查待处理 -> 第二次查已交付。"""

    def __init__(self):
        self.calls = []
        self.trust_env = True
        self._order_polls = 0

    def request(self, method, url, headers=None, timeout=None, json=None):
        self.calls.append((method, url, headers, json))
        if url.endswith("/api/v2/purchase"):
            return _FakeResponse({
                "success": True,
                "data": {"order_sn": "ORD1", "status": 1},
            })
        self._order_polls += 1
        if self._order_polls == 1:
            return _FakeResponse({"success": True, "data": {"order_sn": "ORD1", "status": 1, "items": []}})
        return _FakeResponse({
            "success": True,
            "data": {
                "order_sn": "ORD1", "status": 4,
                "items": [{"goods_id": 3283, "sub_id": 4765,
                           "cards": "user1@gmail.com|pw-one\nuser2@gmail.com|pw-two"}],
            },
        })


def test_tkvip_acquire_polls_until_delivered():
    session = _FakeSession()
    client = TkvipClient("https://www.tkhao.vip", "key-123", session=session)
    assert session.trust_env is False
    result = client.acquire(quantity=2, poll_interval_seconds=0.5, sleep_fn=lambda _: None, log_fn=lambda _: None)
    assert result["order_sn"] == "ORD1"
    assert [c["email"] for c in result["cards"]] == ["user1@gmail.com", "user2@gmail.com"]
    purchase = session.calls[0]
    assert purchase[3] == {"goods_id": 3283, "sub_id": 4765, "quantity": 2}
    assert purchase[2] == {"X-API-Key": "key-123"}


def test_tkvip_rejected_is_distinct():
    class RejectSession:
        trust_env = True

        def request(self, *args, **kwargs):
            return _FakeResponse({"success": False, "message": "余额不足"})

    client = TkvipClient("https://www.tkhao.vip", "k", session=RejectSession())
    with pytest.raises(TkvipRejected):
        client.purchase(3283, 4765, 1)


def test_tkvip_requires_https_and_key():
    with pytest.raises(Exception):
        TkvipClient("http://www.tkhao.vip", "k")
    with pytest.raises(Exception):
        TkvipClient("https://www.tkhao.vip", "")


def test_classify_login_pages():
    assert classify_google_page(
        "https://accounts.google.com/v3/signin/identifier", "Sign in Email or phone"
    ) == "identifier"
    assert classify_google_page(
        "https://accounts.google.com/v3/signin/challenge/pwd", "Welcome Enter your password"
    ) == "password"
    assert classify_google_page("https://myaccount.google.com/", "Google Account") == "logged_in"
    # 开通 2FA 推销页（实测 interstitial）是可跳过提示，不是真挑战
    assert classify_google_page(
        "https://myaccount.google.com/interstitials/twosvrequired",
        "Don't get locked out. Your domain will soon enforce 2-Step Verification. "
        "please enroll into 2-Step Verification now. ENROLL Do this later",
    ) == "skip_prompt"
    assert classify_google_page(
        "https://accounts.google.com/signin/challenge/ipp",
        "2-Step Verification. Enter a code",
    ) == "two_factor_required"
    assert classify_google_page(
        "https://accounts.google.com/v3/signin/challenge/pwd", "Wrong password. Try again"
    ) == "wrong_password"
    # profile 已有会话时 myaccount 校验跳账号选择器（headed/VNC 回归实测 URL）：
    # 必须分类为可点选的 account_chooser，不能 unknown stall 后误报未完成
    assert classify_google_page(
        "https://accounts.google.com/v3/signin/accountchooser?continue=https://myaccount.google.com",
        "Choose an account to continue to Google Account",
    ) == "account_chooser"
    assert classify_google_page(
        "https://accounts.google.com/AccountChooser?continue=x", "选择账号"
    ) == "account_chooser"
    assert classify_google_page(
        "https://accounts.google.com/v3/signin/selectaccount", ""
    ) == "account_chooser"
    assert classify_google_page(
        "https://accounts.google.com/signin/oauth", "Choose an account"
    ) == "account_chooser"
    # 同意页顶部账号 chip 不是选择器
    assert classify_google_page(
        "https://accounts.google.com/signin/oauth/consent",
        "a@gmail.com freebeat.ai wants access to your Google Account Continue Cancel",
    ) == "consent"


def test_cloudflare_detection():
    assert is_cloudflare_challenge("https://freebeat.ai/?__cf_chl_rt_tk=x", "", "")
    assert is_cloudflare_challenge("https://freebeat.ai/", "Just a moment...", "")
    assert not is_cloudflare_challenge("https://freebeat.ai/", "Freebeat", "Sign in")


def test_yescaptcha_key_reads_provider_settings(monkeypatch):
    """设置页验证服务填的 YesCaptcha key 在 provider 设置里，不在 configs 表。"""
    import core.config_store as config_store_module
    import infrastructure.provider_settings_repository as provider_repo_module
    from core.google_profile import _yescaptcha_client_key

    class FakeRepo:
        def resolve_runtime_settings(self, provider_type, provider_key, overrides=None):
            assert (provider_type, provider_key) == ("captcha", "yescaptcha_api")
            return {"yescaptcha_key": " provider-key "}

    class FakeConfigStore:
        def get(self, key, default=""):
            return "legacy-key"

    monkeypatch.setattr(provider_repo_module, "ProviderSettingsRepository", FakeRepo)
    monkeypatch.setattr(config_store_module, "config_store", FakeConfigStore())
    assert _yescaptcha_client_key() == "provider-key"

    class EmptyRepo:
        def resolve_runtime_settings(self, provider_type, provider_key, overrides=None):
            return {}

    monkeypatch.setattr(provider_repo_module, "ProviderSettingsRepository", EmptyRepo)
    assert _yescaptcha_client_key() == "legacy-key"


def test_profile_dir_is_stable_and_opaque(tmp_path):
    config = GoogleProfileConfig(profile_root=str(tmp_path))
    first = profile_dir_for("User@Gmail.com", config)
    second = profile_dir_for("user@gmail.com", config)
    assert first == second
    assert "user" not in first.name
    assert profile_key("a@b.example") != profile_key("c@d.example")


def test_google_platform_registered_with_actions():
    from core.registry import load_all, list_platforms

    load_all()
    assert "google" in [p["name"] for p in list_platforms()]
    from platforms.google.plugin import GooglePlatform

    action_ids = [a["id"] for a in GooglePlatform().get_platform_actions()]
    assert action_ids == [
        "google_login", "keepalive_sync", "authorize_freebeat", "authorize_elevenlabs", "authorize_higgsfield",
        "authorize_site", "rotate_proxy", "stop_keepalive", "resume_keepalive",
    ]


def test_import_and_due_keepalive(client, tmp_path, monkeypatch):
    """导入入库（不登录）+ 保活到期判定，不触网。"""
    from application.google_accounts import GoogleAccountsService
    from core.google_profile import GoogleProfileConfig as Cfg

    monkeypatch.setattr(
        "application.google_accounts.GoogleProfileConfig.from_store",
        classmethod(lambda cls, overrides=None: Cfg(profile_root=str(tmp_path))),
    )
    service = GoogleAccountsService()
    result = service.import_accounts("someone@example.com|pw123", login_after=False, log_fn=lambda _: None)
    account = result["accounts"][0]
    assert account["email"] == "someone@example.com"
    assert "password" not in account
    # profile 目录不存在 -> 不到期
    assert service.due_keepalive_account_ids(Cfg(profile_root=str(tmp_path))) == []
    # 建 profile 目录且从未保活 -> 到期
    profile_dir_for("someone@example.com", Cfg(profile_root=str(tmp_path))).mkdir(parents=True)
    assert service.due_keepalive_account_ids(Cfg(profile_root=str(tmp_path))) == [account["id"]]


def test_google_accounts_api_list(client):
    response = client.get("/api/google-accounts")
    assert response.status_code == 200
    assert response.json() == {"accounts": []}
    response = client.post("/api/google-accounts/import", json={"text": "bad-line", "login_after": False})
    assert response.status_code == 400


def test_parse_card_only_account_pipe_password():
    # 3283/4765 仅 账号|密码 两段；密码含 | 不截断
    card = parse_google_card("zhanghao@gmail.com|mi|ma|yyy")
    assert card == {"email": "zhanghao@gmail.com", "password": "mi|ma|yyy", "extra": ""}
    assert parse_google_card("zhanghao|mimayyy")["email"] == "zhanghao"


def test_proxy_pool_default_on_and_sticky(monkeypatch):
    from application.google_accounts import GoogleAccountsService
    from core.db import AccountModel

    assert GoogleProfileConfig.from_store({}).use_proxy_pool is True
    svc = GoogleAccountsService.__new__(GoogleAccountsService)
    saved = {}
    svc.accounts = type("A", (), {
        "get_account": staticmethod(lambda _id: {"overview": {}}),
        "update_account": staticmethod(lambda _id, cmd: saved.update(cmd.overview or {})),
    })()
    monkeypatch.setattr("core.proxy_pool.proxy_pool.get_next", lambda region="": "http://127.0.0.1:18080")
    model = AccountModel(id=7, platform="google", email="a@gmail.com", password="x")
    cfg = svc._config_for_account(model, {}, log_fn=lambda *_: None)
    assert cfg.proxy == "http://127.0.0.1:18080"
    assert saved["google_proxy_url"] == "http://127.0.0.1:18080"
    # 已绑定则粘性复用，不再取新代理
    svc.accounts.get_account = staticmethod(lambda _id: {"overview": {"google_proxy_url": "http://127.0.0.1:18081"}})
    monkeypatch.setattr("core.proxy_pool.proxy_pool.get_next", lambda region="": "http://127.0.0.1:19999")
    assert svc._config_for_account(model, {}, log_fn=lambda *_: None).proxy == "http://127.0.0.1:18081"
    # 显式代理优先；关掉代理池则直连
    assert svc._config_for_account(model, {"google_proxy_url": "http://127.0.0.1:18082"}).proxy == "http://127.0.0.1:18082"
    svc.accounts.get_account = staticmethod(lambda _id: {"overview": {}})
    assert svc._config_for_account(model, {"google_use_proxy_pool": "false"}).proxy == ""


def test_register_task_builds_google_without_mailbox_provider():
    # 注册页选 mailbox 身份时，Google 平台不应要求系统邮箱 provider
    from application.tasks import _build_platform_instance

    class _Logger:
        task_id = "t"
        def log(self, *a, **k):
            pass

    platform = _build_platform_instance(
        "google",
        {"executor_type": "headless", "extra": {"identity_provider": "mailbox"}},
        _Logger(),
    )
    assert platform.name == "google"
    assert platform.mailbox is None


def test_account_chooser_detection():
    from core.google_profile import is_account_chooser

    assert is_account_chooser(
        "https://accounts.google.com/AccountChooser?continue=x", "Choose an account"
    )
    assert is_account_chooser("https://accounts.google.com/signin/oauth", "选择账号")
    # 同意页：顶部有账号 chip，但不是选择器，不能点邮箱
    assert not is_account_chooser(
        "https://accounts.google.com/signin/oauth/consent",
        "a@gmail.com freebeat.ai wants access to your Google Account Continue Cancel",
    )


def test_elevenlabs_higgsfield_presets():
    from core.google_profile import SITE_PRESETS
    assert SITE_PRESETS["elevenlabs"].success_host == "elevenlabs.io"
    assert SITE_PRESETS["higgsfield"].success_host == "higgsfield.ai"


def test_onboarding_detection_and_turnstile_point():
    from core.google_profile import _turnstile_checkbox_point, is_onboarding_page
    assert is_onboarding_page("https://elevenlabs.io/onboarding", "")
    assert is_onboarding_page("https://higgsfield.ai/", "Welcome to Higgsfield, tell us how will you use it")
    assert not is_onboarding_page("https://elevenlabs.io/app/speech-synthesis", "Text to Speech Generate")
    assert _turnstile_checkbox_point({"x": 100, "y": 50, "height": 65}) == (128, 78)


def test_parse_firebase_auth_entry():
    import json as _json

    from core.google_profile import parse_firebase_auth_entry

    raw = _json.dumps({
        "uid": "fake-uid",
        "stsTokenManager": {
            "accessToken": "fake-access",
            "refreshToken": "fake-refresh",
            "expirationTime": 1893456000000,
        },
    })
    parsed = parse_firebase_auth_entry("firebase:authUser:fake-api-key:[DEFAULT]", raw)
    assert parsed == {
        "access_token": "fake-access",
        "refresh_token": "fake-refresh",
        "token_expires_at": 1893456000,
        "firebase_api_key": "fake-api-key",
    }
    assert parse_firebase_auth_entry("other:key", raw) == {}
    assert parse_firebase_auth_entry("firebase:authUser:k:[DEFAULT]", "not-json") == {}
    assert parse_firebase_auth_entry("firebase:authUser:k:[DEFAULT]", "{}") == {}


def test_identify_challenge_frames_vid2api_style():
    from core.google_profile import identify_challenge_frames, is_cf_blocked
    wrapper = {"src": "https://higgsfield.ai/cdn-cgi/challenge-platform/h/b/turnstile/x",
               "x": 0, "y": 0, "width": 1280, "height": 800}
    nested = {"src": "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/b/turnstile/if/ov2/av0/rcv14/0x4AAAAAAA?sitekey=0x4AAAAAAA",
              "x": 490, "y": 300, "width": 300, "height": 65, "nested": True}
    # 内嵌帧优先于 wrapper，坐标是绝对坐标
    found = identify_challenge_frames([wrapper, nested])
    assert found["kind"] == "turnstile" and found["frame"] is nested
    assert found["sitekey"] == "0x4AAAAAAA"
    # 只有 wrapper 时兜底 wrapper
    assert identify_challenge_frames([wrapper])["frame"] is wrapper
    # hCaptcha checkbox 帧
    hc = {"src": "https://newassets.hcaptcha.com/captcha/v1/x/static/hcaptcha.html#frame=checkbox-invisible",
          "x": 10, "y": 10, "width": 300, "height": 65}
    assert identify_challenge_frames([hc])["kind"] == "hcaptcha"
    assert identify_challenge_frames([]) is None
    assert identify_challenge_frames([], "0xKEY")["sitekey"] == "0xKEY"
    assert is_cf_blocked("...incompatible browser extension or network configuration...")
    assert is_cf_blocked("blocked the security verification process")
    assert not is_cf_blocked("Verify you are human")


def test_human_click_path_curve():
    from core.google_profile import human_click_path
    steps = 12
    pts = human_click_path(0, 0, 300, 200, steps=steps, bend=20,
                           jitters=[(0.0, 0.0)] * steps)
    assert len(pts) == steps
    assert pts[-1] == (300, 200)  # 终点精确落在目标
    # 中段弯曲：x 偏离直线插值
    mid = pts[steps // 2 - 1]
    assert mid[0] > 150
    # 单调推进（ease）
    xs = [p[0] for p in pts]
    assert xs == sorted(xs)


def test_auth_callback_and_onboarding_next_matching():
    from core.google_profile import is_auth_callback_url, onboarding_next_matches
    assert is_auth_callback_url("https://higgsfield.ai/auth/sso-callback?code=x")
    assert is_auth_callback_url("https://elevenlabs.io/oauth/callback")
    assert not is_auth_callback_url("https://higgsfield.ai/create/image")
    assert not is_auth_callback_url("https://elevenlabs.io/app/onboarding")
    assert onboarding_next_matches("Continue") == "Continue"
    assert onboarding_next_matches("Continue\n→") == "Continue"
    assert onboarding_next_matches("  Continue  ") == "Continue"
    assert onboarding_next_matches("Skip for now") == "Skip for now"
    assert onboarding_next_matches("ElevenCreative") == ""
    assert onboarding_next_matches("") == ""


def test_profile_never_deleted_and_higgsfield_platform_registered():
    import pathlib
    src = pathlib.Path("core/google_profile.py").read_text()
    assert "rmtree" not in src and "shutil.rm" not in src
    from core.registry import load_all, list_platforms
    load_all()
    assert "higg" in [p["name"] for p in list_platforms()]
    assert "higgsfield" not in [p["name"] for p in list_platforms()]  # 不与已有 higg 菜单重复


def test_onboarding_age_checkbox_and_plan_skip():
    from core.google_profile import (
        choose_plan_skip, is_avoid_onboarding_option, is_plan_page_text,
        onboarding_next_matches, should_check_onboarding_checkbox,
    )
    age = ("By checking this box, you confirm you have reached the age of 18 years old "
           "(or the age of legal majority where you live).")
    assert should_check_onboarding_checkbox(age, checked=False)
    assert not should_check_onboarding_checkbox(age, checked=True)
    assert not should_check_onboarding_checkbox("Send me marketing offers and newsletter updates")
    assert not should_check_onboarding_checkbox("Creator content")
    # 计划页：付费选项一律 avoid，只挑 Skip/免费
    assert is_plan_page_text("Select plan Explore all plans")
    assert is_avoid_onboarding_option("Select plan")
    assert is_avoid_onboarding_option("Subscribe now")
    assert is_avoid_onboarding_option("Start trial")
    assert choose_plan_skip(["Select plan", "Explore all plans", "Skip for now"]) == "Skip for now"
    assert choose_plan_skip(["Select plan", "Continue with free"]) == "Continue with free"
    assert choose_plan_skip(["Select plan", "Explore all plans"]) == ""
    # Skip to content 是导航链接，不是 Skip 按钮
    assert onboarding_next_matches("Skip to content") == ""
    assert onboarding_next_matches("Skip") == "Skip"


def test_functional_app_page_not_onboarding():
    from core.google_profile import is_functional_app_page, is_onboarding_page, is_onboarding_url
    home_text = "Skip to content Home Voices Studio Flows Producer Apps Assets"
    assert is_functional_app_page("https://elevenlabs.io/app/home", home_text)
    assert not is_onboarding_page("https://elevenlabs.io/app/home", home_text + " welcome to")
    assert not is_functional_app_page("https://elevenlabs.io/app/onboarding")
    assert not is_functional_app_page("https://elevenlabs.io/app/sign-in")
    assert is_onboarding_url("https://elevenlabs.io/app/onboarding")
    assert is_onboarding_page("https://elevenlabs.io/app/onboarding", "")


def test_promo_offer_popup_close_pick():
    from core.google_profile import is_promo_offer_text, pick_promo_close_candidate
    assert is_promo_offer_text("Your first music video is free 40% OFF Claim 40% off")
    assert is_promo_offer_text("Welcome offer: 40% off Ultimate · $23.99 first month")
    assert not is_promo_offer_text("Home Voices Studio Create a new voice")
    cands = [
        {"label": "Make my free video", "x": 500, "y": 700, "w": 200, "h": 48},
        {"label": "Claim 40% off", "x": 700, "y": 700, "w": 180, "h": 48},
        {"label": "Close", "x": 850, "y": 180, "w": 36, "h": 36},
        {"label": "", "x": 60, "y": 700, "w": 40, "h": 40},
    ]
    picked = pick_promo_close_candidate(cands)
    assert picked["label"] == "Close"
    # 无 Close 标签时取右上无文本小图标，仍不碰 Claim
    picked2 = pick_promo_close_candidate([
        {"label": "Claim 40% off", "x": 700, "y": 700, "w": 36, "h": 36},
        {"label": "", "x": 850, "y": 180, "w": 36, "h": 36},
        {"label": "×", "x": 820, "y": 200, "w": 30, "h": 30},
    ])
    assert picked2["label"] == "×"
    assert pick_promo_close_candidate([
        {"label": "Claim 40% off", "x": 700, "y": 700, "w": 36, "h": 36},
    ]) is None


def test_account_row_candidate_and_click_points():
    from core.google_profile import account_row_click_point, pick_account_row_candidate
    email = "t.perezbryce14@uvarioml.omlo.us"
    cands = [
        {"text": email, "x": 700, "y": 380, "w": 260, "h": 20},          # 邮箱文本子元素
        {"text": f"Tyler Perez Bryce {email}", "x": 700, "y": 370, "w": 460, "h": 72},  # 整行
        {"text": "Use another account", "x": 700, "y": 440, "w": 460, "h": 56},
        {"text": f"Choose an account {email} Use another account", "x": 640, "y": 400, "w": 900, "h": 500},
    ]
    row = pick_account_row_candidate(cands, email)
    assert (row["w"], row["h"]) == (460, 72)
    assert account_row_click_point(row, 0) == (700, 370)
    assert account_row_click_point(row, 1)[0] > 700      # 右侧
    assert account_row_click_point(row, 2)[0] < 560      # 头像区
    assert pick_account_row_candidate(cands, "nobody@example.com") is None


def test_vercel_checkpoint_detection():
    from core.google_profile import (
        is_vercel_checkpoint,
        vercel_checkpoint_action,
        vercel_checkpoint_code,
    )
    # Freebeat /callback 实测页
    text = "Failed to verify your browser\nCode 11\nVercel Security Checkpoint | iad1::..."
    assert is_vercel_checkpoint("https://freebeat.ai/callback?state=x", "", text)
    assert is_vercel_checkpoint(
        "https://freebeat.ai/.well-known/vercel/security/checkpoint", "", "")
    assert is_vercel_checkpoint("https://example.com/", "", "Verifying your browser...")
    # 「Code 11」单独出现不算（普通错误页），正常页不误判
    assert not is_vercel_checkpoint("https://freebeat.ai/", "Freebeat", "Error Code 11 Sign in")
    assert not is_vercel_checkpoint("https://freebeat.ai/", "Freebeat", "Sign in Continue with Google")
    assert vercel_checkpoint_code(text) == "11"
    assert vercel_checkpoint_code("no code here") == ""
    # 等待判定：未满 60s 耐心等，等满放弃触发代理轮换
    assert vercel_checkpoint_action(1000.0, 1059.0) == "wait"
    assert vercel_checkpoint_action(1000.0, 1060.0) == "give_up"
    assert vercel_checkpoint_action(0.0, 9999.0) == "wait"


def test_authorize_vercel_checkpoint_returns_challenge_required(tmp_path, monkeypatch):
    """callback 页 Vercel checkpoint 等满仍失败：返回 challenge_required
    （触发既有代理轮换整轮重试），不刷新旧 callback、不假装成功。"""
    from types import SimpleNamespace

    import core.google_profile as gp

    class FakePage:
        url = "https://freebeat.ai/callback?state=once"

        def is_closed(self):
            return False

        def title(self):
            return ""

        def evaluate(self, _js):
            return "Failed to verify your browser\nCode 11\nVercel Security Checkpoint"

        def reload(self, **_kw):  # 绝不能刷新一次性 callback
            raise AssertionError("must not reload callback")

    class FakeBrowser:
        profile_dir = tmp_path

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def goto(self, _url):
            pass

        def active_page(self):
            return FakePage()

        def screenshot(self, _name):
            return ""

        def cookies(self, _domains):
            return []

        def cookie_header(self, _domains):
            return ""

    monkeypatch.setattr(gp, "GoogleProfileBrowser", lambda *a, **k: FakeBrowser())
    monkeypatch.setattr(
        gp, "_login_google_in_browser",
        lambda *a, **k: SimpleNamespace(ok=True, trace=[]),
    )
    monkeypatch.setattr(gp, "VERCEL_CHECKPOINT_WAIT_SECONDS", 0)
    logs = []
    result = gp.authorize_site(
        "a@example.com", "pw", gp.GoogleProfileConfig(profile_root=str(tmp_path)),
        site="freebeat", log_fn=logs.append,
    )
    assert result["ok"] is False
    assert result["state"] == "challenge_required"
    assert "vercel_checkpoint" in result["trace"]
    assert "Code 11" in result["message"]
    assert any("vercel_checkpoint" in line for line in logs)


# --- 多组商品/规格自动切换 ---------------------------------------------------

def test_parse_tkvip_goods_list_multi_and_dedupe():
    from core.google_profile import parse_tkvip_goods_list

    raw = '[{"goods_id": 3283, "sub_id": 4765}, {"goods_id": "4001", "sub_id": "88"}, {"goods_id": 3283, "sub_id": 4765}, {"goods_id": 0, "sub_id": 1}, {"goodsId": 5002, "subId": 99}]'
    assert parse_tkvip_goods_list(raw) == [
        {"goods_id": 3283, "sub_id": 4765},
        {"goods_id": 4001, "sub_id": 88},
        {"goods_id": 5002, "sub_id": 99},
    ]
    # list 对象 / 二元组形态
    assert parse_tkvip_goods_list([[3283, 4765], {"goods_id": 1, "sub_id": 2}]) == [
        {"goods_id": 3283, "sub_id": 4765},
        {"goods_id": 1, "sub_id": 2},
    ]


def test_parse_tkvip_goods_list_legacy_fallback():
    from core.google_profile import parse_tkvip_goods_list

    # 未配置/无效 JSON/空数组 -> 旧单组作为第一组
    for raw in ("", None, "not-json", "[]", '[{"goods_id": 0, "sub_id": 0}]'):
        assert parse_tkvip_goods_list(raw, legacy_goods_id=111, legacy_sub_id=222) == [
            {"goods_id": 111, "sub_id": 222}
        ]
    # 旧单组也无效 -> 默认 3283/4765
    assert parse_tkvip_goods_list("", legacy_goods_id=0, legacy_sub_id=0) == [
        {"goods_id": 3283, "sub_id": 4765}
    ]


def test_config_goods_list_priority_and_legacy_compat(monkeypatch):
    import core.google_profile as gp

    monkeypatch.setattr(gp, "_config_get", lambda key, default="": default)
    # 多组优先，第一组同步旧字段
    config = GoogleProfileConfig.from_store({
        "google_tkvip_goods_list": '[{"goods_id": 4001, "sub_id": 88}, {"goods_id": 3283, "sub_id": 4765}]',
        "google_tkvip_goods_id": "111",
        "google_tkvip_sub_id": "222",
    })
    assert config.tkvip_goods_list == [
        {"goods_id": 4001, "sub_id": 88},
        {"goods_id": 3283, "sub_id": 4765},
    ]
    assert (config.tkvip_goods_id, config.tkvip_sub_id) == (4001, 88)
    # 只有旧单组 -> 一组列表
    legacy = GoogleProfileConfig.from_store({
        "google_tkvip_goods_id": "111",
        "google_tkvip_sub_id": "222",
    })
    assert legacy.tkvip_goods_list == [{"goods_id": 111, "sub_id": 222}]


class _GoodsSession:
    """按 goods_id 决定下单结果：reject 集合业务拒绝，boom 集合传输异常。"""

    def __init__(self, reject=(), boom=()):
        self.reject = set(reject)
        self.boom = set(boom)
        self.purchases = []
        self.trust_env = True

    def request(self, method, url, headers=None, timeout=None, json=None):
        if url.endswith("/api/v2/purchase"):
            self.purchases.append((json["goods_id"], json["sub_id"]))
            if json["goods_id"] in self.boom:
                import requests as _requests

                raise _requests.ConnectionError("connection reset")
            if json["goods_id"] in self.reject:
                return _FakeResponse({"success": False, "message": "库存不足"})
            return _FakeResponse({"success": True, "data": {"order_sn": "ORD9", "status": 4}})
        return _FakeResponse({
            "success": True,
            "data": {"order_sn": "ORD9", "status": 4,
                     "items": [{"cards": "u@gmail.com|pw"}]},
        })


def test_acquire_goods_list_switches_on_business_reject():
    session = _GoodsSession(reject={3283})
    client = TkvipClient("https://www.tkhao.vip", "k", session=session)
    logs, remembered = [], []
    result = client.acquire_from_goods_list(
        [{"goods_id": 3283, "sub_id": 4765}, {"goods_id": 4001, "sub_id": 88}],
        log_fn=logs.append, sleep_fn=lambda _: None,
        on_success=remembered.append,
    )
    assert session.purchases == [(3283, 4765), (4001, 88)]
    assert (result["goods_id"], result["sub_id"], result["goods_index"]) == (4001, 88, 1)
    assert remembered == [{"goods_id": 4001, "sub_id": 88}]
    assert any("切换下一组" in line and "库存不足" in line for line in logs)


def test_acquire_goods_list_no_switch_on_transport_uncertain():
    from core.google_profile import TkvipError

    session = _GoodsSession(boom={3283})
    client = TkvipClient("https://www.tkhao.vip", "k", session=session)
    logs = []
    with pytest.raises(TkvipError) as excinfo:
        client.acquire_from_goods_list(
            [{"goods_id": 3283, "sub_id": 4765}, {"goods_id": 4001, "sub_id": 88}],
            log_fn=logs.append, sleep_fn=lambda _: None,
        )
    assert not isinstance(excinfo.value, TkvipRejected)
    assert session.purchases == [(3283, 4765)]  # 没切第二组重复购买
    assert any("不切换" in line for line in logs)


def test_acquire_goods_list_no_switch_after_order_placed():
    """已下单后查单被拒：转 TkvipError，不切组。"""
    from core.google_profile import TkvipError

    class PlacedThenRejected:
        trust_env = True

        def __init__(self):
            self.purchases = []

        def request(self, method, url, headers=None, timeout=None, json=None):
            if url.endswith("/api/v2/purchase"):
                self.purchases.append(json["goods_id"])
                return _FakeResponse({"success": True, "data": {"order_sn": "ORD7", "status": 1}})
            return _FakeResponse({"success": False, "message": "订单不存在"})

    session = PlacedThenRejected()
    client = TkvipClient("https://www.tkhao.vip", "k", session=session)
    with pytest.raises(TkvipError) as excinfo:
        client.acquire_from_goods_list(
            [{"goods_id": 3283, "sub_id": 4765}, {"goods_id": 4001, "sub_id": 88}],
            log_fn=lambda _: None, sleep_fn=lambda _: None,
        )
    assert not isinstance(excinfo.value, TkvipRejected)
    assert session.purchases == [3283]


def test_acquire_goods_list_all_rejected_aggregate_and_wrap_start():
    session = _GoodsSession(reject={3283, 4001})
    client = TkvipClient("https://www.tkhao.vip", "k", session=session)
    with pytest.raises(TkvipRejected) as excinfo:
        client.acquire_from_goods_list(
            [{"goods_id": 3283, "sub_id": 4765}, {"goods_id": 4001, "sub_id": 88}],
            start_index=1,  # 上次成功组优先，整圈轮完
            log_fn=lambda _: None, sleep_fn=lambda _: None,
        )
    assert session.purchases == [(4001, 88), (3283, 4765)]
    message = str(excinfo.value)
    assert "全部 2 组" in message and "goods=3283" in message and "goods=4001" in message


class _RateLimitSession:
    """goods_id -> 限流拒绝次数（之后成功）；reject 集合恒业务拒绝。"""

    def __init__(self, rate_limited=None, reject=()):
        self.rate_limited = dict(rate_limited or {})
        self.reject = set(reject)
        self.purchases = []
        self.trust_env = True

    def request(self, method, url, headers=None, timeout=None, json=None):
        if url.endswith("/api/v2/purchase"):
            goods_id = json["goods_id"]
            self.purchases.append((goods_id, json["sub_id"]))
            if goods_id in self.reject:
                return _FakeResponse({"success": False, "message": "商品不存在或已下架"})
            if self.rate_limited.get(goods_id, 0) > 0:
                self.rate_limited[goods_id] -= 1
                return _FakeResponse({
                    "success": False,
                    "message": "购买请求过于频繁，请 1 秒后再试",
                })
            return _FakeResponse({"success": True, "data": {"order_sn": "ORD9", "status": 4}})
        return _FakeResponse({
            "success": True,
            "data": {"order_sn": "ORD9", "status": 4,
                     "items": [{"cards": "u@gmail.com|pw"}]},
        })


def test_tkvip_rate_limit_wait_parsing():
    from core.google_profile import tkvip_rate_limit_wait

    assert 1.5 <= tkvip_rate_limit_wait("tkvip 接口拒绝：购买请求过于频繁，请 1 秒后再试") <= 2.0
    assert 5.5 <= tkvip_rate_limit_wait("请求过于频繁，请 5 秒后再试") <= 6.0
    assert 1.5 <= tkvip_rate_limit_wait("购买请求过于频繁") <= 2.0
    assert tkvip_rate_limit_wait("商品不存在或已下架") is None
    assert tkvip_rate_limit_wait("库存不足") is None


def test_acquire_goods_list_rate_limit_retries_same_group():
    # 第 1 组限流 2 次后成功：同组等待重试，不切组
    session = _RateLimitSession(rate_limited={3283: 2})
    client = TkvipClient("https://www.tkhao.vip", "k", session=session)
    logs, sleeps = [], []
    result = client.acquire_from_goods_list(
        [{"goods_id": 3283, "sub_id": 4765}, {"goods_id": 4001, "sub_id": 88}],
        log_fn=logs.append, sleep_fn=sleeps.append,
    )
    assert session.purchases == [(3283, 4765)] * 3
    assert result["goods_id"] == 3283
    assert len(sleeps) == 2 and all(1.5 <= s <= 2.0 for s in sleeps)
    assert sum("同组重试" in line for line in logs) == 2


def test_acquire_goods_list_rate_limit_exhausted_switches_with_delay():
    # 第 1 组一直限流：重试 3 次后切第 2 组，组间再等 1~2s
    session = _RateLimitSession(rate_limited={3283: 99})
    client = TkvipClient("https://www.tkhao.vip", "k", session=session)
    logs, sleeps = [], []
    result = client.acquire_from_goods_list(
        [{"goods_id": 3283, "sub_id": 4765}, {"goods_id": 4001, "sub_id": 88}],
        log_fn=logs.append, sleep_fn=sleeps.append,
    )
    assert session.purchases == [(3283, 4765)] * 4 + [(4001, 88)]
    assert result["goods_id"] == 4001
    # 3 次同组限流等待（1.5~2s）+ 1 次组间切换等待（1~2s）
    assert len(sleeps) == 4
    assert all(1.5 <= s <= 2.0 for s in sleeps[:3])
    assert 1.0 <= sleeps[3] <= 2.0
    assert any("切换下一组" in line for line in logs)


def test_acquire_goods_list_business_reject_switches_after_delay():
    # 商品下架不重试同组，组间等 1~2s 后切下一组（连打防限流）
    session = _RateLimitSession(reject={3283})
    client = TkvipClient("https://www.tkhao.vip", "k", session=session)
    sleeps = []
    result = client.acquire_from_goods_list(
        [{"goods_id": 3283, "sub_id": 4765}, {"goods_id": 4001, "sub_id": 88}],
        log_fn=lambda _: None, sleep_fn=sleeps.append,
    )
    assert session.purchases == [(3283, 4765), (4001, 88)]
    assert result["goods_id"] == 4001
    assert len(sleeps) == 1 and 1.0 <= sleeps[0] <= 2.0


@pytest.mark.parametrize("raw,password,extra", [
    ("a@gmail.com|pw123", "pw123", ""),
    ("a@gmail.com|pw|with|pipes", "pw|with|pipes", ""),  # | 分隔密码不截断
    ("a@gmail.com----pw123", "pw123", ""),
    ("a@gmail.com----pw123----https://example.com/login", "pw123", "https://example.com/login"),
    ("a@gmail.com---pw123---https://x.example", "pw123", "https://x.example"),
    ("a@gmail.com--pw123", "pw123", ""),
    ("a@gmail.com;pw123", "pw123", ""),
    ("a@gmail.com；pw123", "pw123", ""),
    ("a@gmail.com:pw123", "pw123", ""),
    ("a@gmail.com：pw123", "pw123", ""),
    ("a@gmail.com | pw123", "pw123", ""),
    ("a@gmail.com ---- pw123 ---- https://x.example", "pw123", "https://x.example"),
    ("账号：a@gmail.com 密码：pw123", "pw123", ""),
    ("zhanghaoxxx|mimayyy", "mimayyy", ""),  # 非邮箱账号兜底
    ("user01----pw123----link", "pw123", "link"),
    ("user01;pw123", "pw123", ""),
    ("user01:pw123", "pw123", ""),
])
def test_parse_card_supported_separators(raw, password, extra):
    card = parse_google_card(raw)
    assert card["password"] == password
    assert card["extra"] == extra
    assert card["email"].endswith(("gmail.com", "zhanghaoxxx", "user01"))


@pytest.mark.parametrize("raw", [
    "a@gmail.com pw123",   # 空格不支持
    "a@gmail.com\tpw123",  # tab 不支持
    "a@gmail.com,pw123",   # 逗号不支持
    "a@gmail.com，pw123",  # 全角逗号不支持
    "a@gmail.com-pw123",   # 单 - 不支持
])
def test_parse_card_unsupported_separators_rejected(raw):
    with pytest.raises(ValueError):
        parse_google_card(raw)


def test_parse_cards_mixed_separators_shared():
    # tkvip 取号与手动导入共用同一解析：混合分隔符多行
    cards = parse_google_cards("a@gmail.com|pw1\nb@gmail.com----pw2----https://x.example\nc@gmail.com;pw3")
    assert [(c["email"], c["password"]) for c in cards] == [
        ("a@gmail.com", "pw1"), ("b@gmail.com", "pw2"), ("c@gmail.com", "pw3"),
    ]
    assert parse_account_lines("a@gmail.com:pw1\nb@gmail.com；pw2")[1]["password"] == "pw2"

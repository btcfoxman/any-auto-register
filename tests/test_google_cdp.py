"""CDP 浏览器层纯逻辑测试（vid2api 同款启动/选择器/evaluate 包装）。"""
from core.google_cdp import (
    build_chromium_args,
    find_chromium,
    parse_proxy,
    parse_selector_part,
    split_selector_list,
    wrap_evaluate,
)


def test_build_args_headed_vnc():
    args = build_chromium_args("/usr/bin/chromium", "/data/prof/abc")
    assert args[0] == "/usr/bin/chromium"
    assert "--user-data-dir=/data/prof/abc" in args
    assert "--remote-debugging-port=0" in args
    assert "--remote-debugging-address=127.0.0.1" in args
    assert "--disable-blink-features=AutomationControlled" in args
    assert "--no-sandbox" in args
    # vid2api 同款：首启/默认浏览器检查关掉，不带自动化开关
    assert "--no-first-run" in args
    assert "--no-default-browser-check" in args
    assert "--disable-dev-shm-usage" in args
    assert "--password-store=basic" in args
    assert not any("enable-automation" in a for a in args)
    assert not any(a.startswith("--headless") for a in args)
    assert args[-1] == "about:blank"


def test_build_args_headless_and_proxy_credentials_stripped():
    args = build_chromium_args(
        "chromium", "/p", proxy="http://user:pass@1.2.3.4:8080",
        headless=True, ignore_https_errors=True,
    )
    assert "--headless=new" in args
    assert "--ignore-certificate-errors" in args
    assert "--proxy-server=http://1.2.3.4:8080" in args
    assert not any("user:pass" in a or "@1.2.3.4" in a for a in args)


def test_parse_proxy():
    assert parse_proxy("") == {}
    cfg = parse_proxy("socks5://u%40x:p%40ss@10.0.0.1:1080")
    assert cfg == {"server": "socks5://10.0.0.1:1080",
                   "username": "u@x", "password": "p@ss"}
    assert parse_proxy("10.0.0.2:3128")["server"] == "http://10.0.0.2:3128"


def test_wrap_evaluate():
    assert wrap_evaluate("() => 1+1") == "(() => 1+1)()"
    assert wrap_evaluate("(x) => x*2", 21, has_arg=True) == "((x) => x*2)(21)"
    assert wrap_evaluate("window.scrollTo(0, 1)") == "window.scrollTo(0, 1)"
    assert wrap_evaluate("async () => 1") == "(async () => 1)()"


def test_selector_parsing():
    assert split_selector_list('button:has-text("a,b"), a:has-text("x")') == [
        'button:has-text("a,b")', 'a:has-text("x")']
    part = parse_selector_part('button:has-text("Continue")')
    assert part == {"css": "button", "has_text": "Continue", "visible_only": False}
    part = parse_selector_part('input[type="password"]:visible')
    assert part == {"css": 'input[type="password"]', "has_text": "",
                    "visible_only": True}
    part = parse_selector_part('#identifierId')
    assert part["css"] == "#identifierId"


def test_find_chromium_explicit(tmp_path):
    exe = tmp_path / "chromium"
    exe.write_text("#!/bin/sh\n")
    assert find_chromium(str(exe)) == str(exe)


def test_google_paths_have_no_playwright_driver():
    """Google 授权路径不得 import playwright 驱动（用户明确要求）。"""
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent
    for rel in ("core/google_profile.py", "core/google_cdp.py",
                "core/google_desktop.py", "application/google_accounts.py"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "from playwright" not in text, rel
        assert "import playwright" not in text, rel
        assert "sync_playwright" not in text, rel
        assert "launch_persistent_context" not in text, rel

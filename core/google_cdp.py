"""Google profile 浏览器：CDP 直连（vid2api 同款），不用 Playwright。

用户明确要求不用 Playwright（含 ElevenLabs/Higgsfield/Freebeat 授权）：
Playwright 驱动的自动化特征让 Cloudflare 验证器判定更严。改为与
vid2api 相同的方式：

- Chromium 子进程启动（系统 chromium 二进制，镜像内已有），
  ``--user-data-dir=<profile>`` 持久 profile、
  ``--remote-debugging-port=0`` 读 DevToolsActivePort 拿 CDP 端口；
- headed 跑在每 profile 独立 Xvfb/VNC 桌面上（core/google_desktop.py），
  无桌面时回退 ``--headless=new``；
- 页面驱动全部走 CDP（Runtime.evaluate / Input.dispatchMouseEvent /
  Input.dispatchKeyEvent / Page.navigate / Network|Storage cookies /
  Page.captureScreenshot），参考 vid2api app/refill_login.py 的 Page 类
  与 app/browser_login.py 的启动 flags；
- Page/Locator 提供上层 google_profile 既有调用子集（url/goto/
  evaluate/wait_for_timeout/title/is_closed/mouse/keyboard/locator/
  get_by_text/get_by_role/frames/screenshot），上层登录/授权/保活
  逻辑与日志不变。

代理带账号密码时 Chromium 的 --proxy-server 不支持内嵌凭证，
改走 CDP Fetch.authRequired 应答（vid2api 代理无凭证故无此步）。
"""
from __future__ import annotations

import base64
import glob
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse

WINDOW_WIDTH = 1280
WINDOW_HEIGHT = 800


class CdpError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Chromium 二进制与启动参数（纯函数，可单测）
# ---------------------------------------------------------------------------

def find_chromium(explicit: str = "", channel: str = "") -> str:
    """找 Chromium/Chrome 二进制。只用二进制本身，不用任何驱动库。"""
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    for env_key in ("GOOGLE_CHROMIUM_PATH", "CHROMIUM_PATH", "CHROME_PATH"):
        if os.environ.get(env_key):
            candidates.append(os.environ[env_key])
    if channel:
        candidates.append(channel)
    candidates += [
        "chromium", "chromium-browser", "google-chrome", "google-chrome-stable",
        "/usr/bin/chromium", "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
    ]
    for cand in candidates:
        if not cand:
            continue
        found = shutil.which(cand) if "/" not in cand else (cand if Path(cand).is_file() else "")
        if found:
            return found
    # 本地开发兜底：已下载的浏览器二进制（仅取可执行文件路径）
    patterns = [
        "/ms-playwright/chromium-*/chrome-linux/chrome",
        str(Path.home() / ".cache/ms-playwright/chromium-*/chrome-linux/chrome"),
        str(Path.home() / ".cache/puppeteer/chrome/*/chrome-linux64/chrome"),
    ]
    for pattern in patterns:
        for path in sorted(glob.glob(pattern), reverse=True):
            if Path(path).is_file():
                return path
    return ""


def parse_proxy(proxy: str) -> dict[str, str]:
    """代理 URL -> {server, username, password}；server 不含凭证。"""
    proxy = str(proxy or "").strip()
    if not proxy:
        return {}
    parsed = urlparse(proxy if "://" in proxy else f"http://{proxy}")
    if not parsed.hostname or not parsed.port:
        return {"server": proxy, "username": "", "password": ""}
    return {
        "server": f"{parsed.scheme or 'http'}://{parsed.hostname}:{parsed.port}",
        "username": unquote(parsed.username or ""),
        "password": unquote(parsed.password or ""),
    }


def build_chromium_args(
    executable: str,
    profile_dir: str | Path,
    *,
    proxy: str = "",
    headless: bool = False,
    ignore_https_errors: bool = False,
) -> list[str]:
    """vid2api LoginDesktop 同款 flags（窗口 1280x800 对齐 VNC 桌面）。

    与 vid2api app/browser.py、app/browser_login.py 对照一致：
    --no-sandbox/--disable-dev-shm-usage/--password-store=basic/
    --no-first-run/--no-default-browser-check。--no-sandbox 的黄色
    警告条现代 Chromium 无 flag 可隐藏（--disable-infobars 早已失效，
    vid2api 也不带），警告条本身不进页面 DOM/指纹；自动化特征靠
    --disable-blink-features=AutomationControlled 去掉
    navigator.webdriver，且不传 --enable-automation。
    """
    args = [
        executable,
        f"--user-data-dir={profile_dir}",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--password-store=basic",
        "--no-first-run",
        "--no-default-browser-check",
        # 去掉 AutomationControlled 特征（navigator.webdriver）
        "--disable-blink-features=AutomationControlled",
        f"--window-size={WINDOW_WIDTH},{WINDOW_HEIGHT}",
        "--window-position=0,0",
        "--lang=en-US",
        "--remote-debugging-address=127.0.0.1",
        "--remote-debugging-port=0",
    ]
    if headless:
        args.append("--headless=new")
    if ignore_https_errors:
        args.append("--ignore-certificate-errors")
    proxy_cfg = parse_proxy(proxy)
    if proxy_cfg.get("server"):
        args.append(f"--proxy-server={proxy_cfg['server']}")
    args.append("about:blank")
    return args


# ---------------------------------------------------------------------------
# CDP websocket 连接（浏览器级，flatten session）
# ---------------------------------------------------------------------------

class CdpConnection:
    """一条浏览器级 CDP websocket；reader 线程分发响应与事件。"""

    def __init__(self, ws_url: str):
        import websocket  # websocket-client，requirements 已有

        self._ws = websocket.create_connection(ws_url, timeout=15, suppress_origin=True)
        self._seq = 0
        self._seq_lock = threading.Lock()
        self._pending: dict[int, dict] = {}
        self._pending_cond = threading.Condition()
        self._closed = False
        self._event_handlers: list[Callable[[dict], None]] = []
        self._reader = threading.Thread(target=self._read_loop, daemon=True, name="google-cdp-reader")
        self._reader.start()

    def on_event(self, handler: Callable[[dict], None]) -> None:
        self._event_handlers.append(handler)

    def _read_loop(self) -> None:
        while not self._closed:
            try:
                raw = self._ws.recv()
            except Exception:
                break
            if not raw:
                continue
            try:
                message = json.loads(raw)
            except Exception:
                continue
            msg_id = message.get("id")
            if msg_id is not None:
                with self._pending_cond:
                    self._pending[msg_id] = message
                    self._pending_cond.notify_all()
            elif message.get("method"):
                for handler in list(self._event_handlers):
                    try:
                        handler(message)
                    except Exception:
                        pass
        with self._pending_cond:
            self._closed = True
            self._pending_cond.notify_all()

    def call(self, method: str, params: dict | None = None, *,
             session_id: str | None = None, timeout: float = 30) -> dict:
        with self._seq_lock:
            self._seq += 1
            msg_id = self._seq
        payload: dict[str, Any] = {"id": msg_id, "method": method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id
        try:
            self._ws.send(json.dumps(payload))
        except Exception as exc:
            raise CdpError(f"CDP 发送失败 {method}: {exc}") from exc
        deadline = time.monotonic() + timeout
        with self._pending_cond:
            while msg_id not in self._pending:
                if self._closed:
                    raise CdpError(f"CDP 连接已关闭（{method}）")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CdpError(f"CDP 调用超时 {method}")
                self._pending_cond.wait(timeout=min(remaining, 1.0))
            reply = self._pending.pop(msg_id)
        if reply.get("error"):
            raise CdpError(f"{method}: {str(reply['error'])[:200]}")
        return reply.get("result") or {}

    def send_only(self, method: str, params: dict | None = None,
                  *, session_id: str | None = None) -> None:
        """fire-and-forget（事件应答用，不等响应）。"""
        with self._seq_lock:
            self._seq += 1
            msg_id = self._seq
        payload: dict[str, Any] = {"id": msg_id, "method": method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id
        try:
            self._ws.send(json.dumps(payload))
        except Exception:
            pass

    def close(self) -> None:
        self._closed = True
        try:
            self._ws.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# evaluate 表达式包装（兼容上层 "() => ..." / "(x) => ..." / 裸表达式）
# ---------------------------------------------------------------------------

_ARROW_RE = re.compile(r"^\s*(async\s+)?(\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>")
_FUNCTION_RE = re.compile(r"^\s*(async\s+)?function\b")


def wrap_evaluate(expression: str, arg: Any = None, *, has_arg: bool = False) -> str:
    expr = str(expression or "").strip()
    if _ARROW_RE.match(expr) or _FUNCTION_RE.match(expr):
        if has_arg:
            return f"({expr})({json.dumps(arg)})"
        return f"({expr})()"
    return expr


# ---------------------------------------------------------------------------
# Locator：选择器解析（CSS + :has-text("..") + :visible）走 evaluate
# ---------------------------------------------------------------------------

def split_selector_list(selector: str) -> list[str]:
    """按顶层逗号拆选择器列表（忽略括号/引号/属性内的逗号）。"""
    parts, buf, depth, quote = [], [], 0, ""
    for ch in str(selector or ""):
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in "\"'":
            quote = ch
            buf.append(ch)
        elif ch in "([":
            depth += 1
            buf.append(ch)
        elif ch in ")]":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())
    return [p for p in parts if p]


_HAS_TEXT_RE = re.compile(r':has-text\(\s*"((?:[^"\\]|\\.)*)"\s*\)|:has-text\(\s*\'((?:[^\'\\]|\\.)*)\'\s*\)')


def parse_selector_part(part: str) -> dict[str, Any]:
    """单个选择器 -> {css, has_text, visible_only}。"""
    has_text = ""
    match = _HAS_TEXT_RE.search(part)
    if match:
        has_text = (match.group(1) or match.group(2) or "").replace('\\"', '"').replace("\\'", "'")
        part = (part[:match.start()] + part[match.end():]).strip()
    visible_only = False
    if part.endswith(":visible"):
        visible_only = True
        part = part[: -len(":visible")].strip()
    return {"css": part or "*", "has_text": has_text, "visible_only": visible_only}


_QUERY_JS = r"""
(spec) => {
  const roots = [document];
  const collect = (root) => {
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot) { roots.push(el.shadowRoot); collect(el.shadowRoot); }
    }
  };
  try { collect(document); } catch (e) {}
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = getComputedStyle(el);
    return cs.display !== 'none' && cs.visibility !== 'hidden';
  };
  const info = (el) => {
    const r = el.getBoundingClientRect();
    return {
      text: (el.innerText || el.textContent || '').trim().replace(/\s+/g, ' '),
      visible: visible(el),
      x: r.left + r.width / 2, y: r.top + r.height / 2,
      box: {x: r.left, y: r.top, width: r.width, height: r.height},
    };
  };
  let els = [];
  if (spec.mode === 'css') {
    for (const part of spec.parts) {
      for (const root of roots) {
        let found = [];
        try { found = [...root.querySelectorAll(part.css)]; } catch (e) { found = []; }
        for (const el of found) {
          if (part.has_text && !(el.innerText || el.textContent || '').includes(part.has_text)) continue;
          if (part.visible_only && !visible(el)) continue;
          if (!els.includes(el)) els.push(el);
        }
      }
    }
  } else if (spec.mode === 'text') {
    const want = spec.text;
    for (const root of roots) {
      for (const el of root.querySelectorAll('a,button,[role="button"],[role="link"],[role="checkbox"],[role="radio"],label,div,span,li,td')) {
        const text = (el.innerText || '').trim().replace(/\s+/g, ' ');
        if (!text) continue;
        const hit = spec.exact ? text === want : text.includes(want);
        if (hit && visible(el) && !els.includes(el)) els.push(el);
      }
    }
    // 只留最小元素（父容器文本相同会重复命中）
    els = els.filter(el => !els.some(other => other !== el && el.contains(other)));
  } else if (spec.mode === 'role') {
    const sel = spec.role === 'button' ? 'button,[role="button"],input[type="button"],input[type="submit"]' : `[role="${spec.role}"]`;
    for (const root of roots) {
      let found = [];
      try { found = [...root.querySelectorAll(sel)]; } catch (e) { found = []; }
      for (const el of found) {
        const name = ((el.getAttribute('aria-label') || el.innerText || el.value || '')
          .trim().replace(/\s+/g, ' '));
        const hit = spec.exact ? name === spec.name : name.includes(spec.name);
        if (hit && !els.includes(el)) els.push(el);
      }
    }
  }
  window.__googleCdpEls = els;
  return els.slice(0, 50).map(info);
}
"""

_ACT_JS = r"""
(spec) => {
  const el = (window.__googleCdpEls || [])[spec.index];
  if (!el) return null;
  if (spec.action === 'scroll') {
    el.scrollIntoView({block: 'center', inline: 'center'});
    const r = el.getBoundingClientRect();
    return {x: r.left + r.width / 2, y: r.top + r.height / 2,
            box: {x: r.left, y: r.top, width: r.width, height: r.height}};
  }
  if (spec.action === 'focus') { el.focus(); return true; }
  if (spec.action === 'fill') {
    el.focus();
    const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value');
    if (setter && setter.set) setter.set.call(el, spec.value); else el.value = spec.value;
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
    return true;
  }
  return null;
}
"""


class CdpLocator:
    """上层用到的 Locator 子集：count/is_visible/inner_text/bounding_box/
    click/fill/press_sequentially/first/nth。每次操作重新 query（DOM 会变）。"""

    def __init__(self, page: "CdpPage", spec: dict, index: int | None = None):
        self._page = page
        self._spec = spec
        self._index = index

    @property
    def first(self) -> "CdpLocator":
        return CdpLocator(self._page, self._spec, 0)

    def nth(self, index: int) -> "CdpLocator":
        return CdpLocator(self._page, self._spec, index)

    def _query(self) -> list[dict]:
        try:
            result = self._page.evaluate(_QUERY_JS, self._spec)
            return result if isinstance(result, list) else []
        except Exception:
            return []

    def _pick(self, items: list[dict]) -> dict | None:
        index = self._index if self._index is not None else 0
        return items[index] if 0 <= index < len(items) else None

    def count(self) -> int:
        return len(self._query())

    def is_visible(self) -> bool:
        item = self._pick(self._query())
        return bool(item and item.get("visible"))

    def inner_text(self, timeout: int = 0) -> str:
        item = self._pick(self._query())
        return str(item.get("text") or "") if item else ""

    def bounding_box(self) -> dict | None:
        item = self._pick(self._query())
        return item.get("box") if item else None

    def click(self, timeout: int = 3000) -> None:
        items = self._query()
        item = self._pick(items)
        if not item:
            raise CdpError("locator 点击目标不存在")
        index = self._index if self._index is not None else 0
        scrolled = None
        try:
            scrolled = self._page.evaluate(_ACT_JS, {"action": "scroll", "index": index})
        except Exception:
            scrolled = None
        point = scrolled if isinstance(scrolled, dict) and scrolled.get("x") is not None else item
        self._page._cdp_click(float(point["x"]), float(point["y"]))

    def fill(self, value: str) -> None:
        self._query()
        index = self._index if self._index is not None else 0
        self._page.evaluate(_ACT_JS, {"action": "fill", "index": index, "value": value})

    def press_sequentially(self, value: str, delay: int = 0) -> None:
        self._query()
        index = self._index if self._index is not None else 0
        try:
            self._page.evaluate(_ACT_JS, {"action": "focus", "index": index})
        except Exception:
            pass
        for ch in str(value):
            self._page._call("Input.insertText", {"text": ch})
            if delay:
                time.sleep(delay / 1000)


class _Mouse:
    def __init__(self, page: "CdpPage"):
        self._page = page

    def move(self, x: float, y: float) -> None:
        self._page._call("Input.dispatchMouseEvent",
                         {"type": "mouseMoved", "x": round(x), "y": round(y)})

    def down(self) -> None:
        pos = getattr(self._page, "_human_mouse", None) or (0, 0)
        self._page._call("Input.dispatchMouseEvent",
                         {"type": "mousePressed", "x": round(pos[0]), "y": round(pos[1]),
                          "button": "left", "clickCount": 1})

    def up(self) -> None:
        pos = getattr(self._page, "_human_mouse", None) or (0, 0)
        self._page._call("Input.dispatchMouseEvent",
                         {"type": "mouseReleased", "x": round(pos[0]), "y": round(pos[1]),
                          "button": "left", "clickCount": 1})


_KEY_CODES = {"Enter": 13, "Tab": 9, "Escape": 27, "Backspace": 8, "Delete": 46,
              "ArrowDown": 40, "ArrowUp": 38, "ArrowLeft": 37, "ArrowRight": 39,
              " ": 32, "Space": 32}


class _Keyboard:
    def __init__(self, page: "CdpPage"):
        self._page = page

    def press(self, key: str) -> None:
        code = _KEY_CODES.get(key, 0)
        for kind in ("keyDown", "keyUp"):
            self._page._call("Input.dispatchKeyEvent", {
                "type": kind, "key": key, "code": key if len(key) > 1 else "",
                "windowsVirtualKeyCode": code, "nativeVirtualKeyCode": code,
            })

    def type(self, text: str, delay: int = 0) -> None:
        for ch in str(text):
            self._page._call("Input.insertText", {"text": ch})
            if delay:
                time.sleep(delay / 1000)


class CdpFrame:
    """frames 兜底用：url + frame_element().bounding_box() + locator。"""

    def __init__(self, browser: "CdpBrowser", page: "CdpPage", url: str,
                 target_id: str = ""):
        self._browser = browser
        self._page = page
        self.url = url
        self._target_id = target_id
        self._frame_page: CdpPage | None = None

    def frame_element(self) -> "_FrameElement":
        return _FrameElement(self)

    def _bounding_box(self) -> dict | None:
        # vid2api frame_box：DOM pierce 找 iframe 命中盒
        from urllib.parse import urlsplit

        part = urlsplit(self.url).netloc or self.url
        return self._page.frame_box(part)

    def locator(self, selector: str) -> CdpLocator:
        if self._target_id:
            if self._frame_page is None:
                self._frame_page = self._browser._attach(self._target_id)
            return self._frame_page.locator(selector)
        return self._page.locator(selector)


class _FrameElement:
    def __init__(self, frame: CdpFrame):
        self._frame = frame

    def bounding_box(self) -> dict | None:
        return self._frame._bounding_box()


class CdpPage:
    """一个 CDP page target。上层 google_profile 的 page 接口子集。"""

    def __init__(self, browser: "CdpBrowser", target_id: str, session_id: str):
        self._browser = browser
        self._conn = browser._conn
        self.target_id = target_id
        self.session_id = session_id
        self.mouse = _Mouse(self)
        self.keyboard = _Keyboard(self)
        self._human_mouse: tuple[float, float] | None = None
        self._closed = False

    def _call(self, method: str, params: dict | None = None, *, timeout: float = 30) -> dict:
        return self._conn.call(method, params, session_id=self.session_id, timeout=timeout)

    # -- 基础 ---------------------------------------------------------------
    @property
    def url(self) -> str:
        try:
            info = self._conn.call("Target.getTargetInfo",
                                   {"targetId": self.target_id}, timeout=5)
            return str((info.get("targetInfo") or {}).get("url") or "")
        except Exception:
            return ""

    def title(self) -> str:
        try:
            return str(self.evaluate("() => document.title || ''") or "")
        except Exception:
            return ""

    def is_closed(self) -> bool:
        if self._closed or self._browser._process_dead():
            return True
        return self.target_id not in self._browser._live_target_ids()

    def wait_for_timeout(self, ms: float) -> None:
        time.sleep(max(0, ms) / 1000)

    def evaluate(self, expression: str, arg: Any = None) -> Any:
        has_arg = arg is not None
        result = self._call("Runtime.evaluate", {
            "expression": wrap_evaluate(expression, arg, has_arg=has_arg),
            "returnByValue": True,
            "awaitPromise": True,
        })
        if result.get("exceptionDetails"):
            detail = result["exceptionDetails"]
            text = ((detail.get("exception") or {}).get("description")
                    or detail.get("text") or "evaluate 失败")
            if "Object reference chain is too long" in str(text):
                return None  # 返回 window/元素等不可序列化对象，上层不需要
            raise CdpError(str(text)[:300])
        return (result.get("result") or {}).get("value")

    def _wait_ready(self, timeout_ms: int) -> None:
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            try:
                state = self.evaluate("() => document.readyState")
            except Exception:
                state = ""
            if state in ("interactive", "complete"):
                return
            time.sleep(0.25)

    def goto(self, url: str, *, wait_until: str = "domcontentloaded",
             timeout: int = 60000) -> None:
        result = self._call("Page.navigate", {"url": url},
                            timeout=max(30, timeout / 1000 + 5))
        error = str(result.get("errorText") or "")
        if error:
            # 保留 ERR_* 文案，上层 goto 靠它判断可重试的连接错误
            raise CdpError(f"Page.navigate {url}: {error}")
        self._wait_ready(timeout)

    def reload(self, *, wait_until: str = "domcontentloaded",
               timeout: int = 30000) -> None:
        self._call("Page.reload", {"ignoreCache": False})
        self._wait_ready(timeout)

    def screenshot(self, path: str = "") -> bytes:
        result = self._call("Page.captureScreenshot", {"format": "png"}, timeout=30)
        data = base64.b64decode(result.get("data") or "")
        if path:
            Path(path).write_bytes(data)
        return data

    # -- 点击（vid2api Page.click：4 步接近，不是瞬移） ----------------------
    def _cdp_click(self, x: float, y: float) -> None:
        x, y = int(x), int(y)
        start_x, start_y = x - 46, y - 28
        for step in range(1, 5):
            self._call("Input.dispatchMouseEvent", {
                "type": "mouseMoved",
                "x": round(start_x + (x - start_x) * step / 4),
                "y": round(start_y + (y - start_y) * step / 4),
            })
            time.sleep(0.05)
        self._call("Input.dispatchMouseEvent",
                   {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1})
        time.sleep(0.09)
        self._call("Input.dispatchMouseEvent",
                   {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1})
        self._human_mouse = (x, y)
        time.sleep(0.3)

    # -- Locator 入口 ---------------------------------------------------------
    def locator(self, selector: str) -> CdpLocator:
        parts = [parse_selector_part(p) for p in split_selector_list(selector)]
        return CdpLocator(self, {"mode": "css", "parts": parts})

    def get_by_text(self, text: str, *, exact: bool = False) -> CdpLocator:
        return CdpLocator(self, {"mode": "text", "text": text, "exact": exact})

    def get_by_role(self, role: str, *, name: str = "", exact: bool = False) -> CdpLocator:
        return CdpLocator(self, {"mode": "role", "role": role, "name": name, "exact": exact})

    # -- frames（CF 兜底链） --------------------------------------------------
    @property
    def frames(self) -> list[CdpFrame]:
        frames: list[CdpFrame] = []
        targets = self._browser._targets()
        iframe_targets = {t.get("url", ""): t.get("targetId", "")
                          for t in targets if t.get("type") == "iframe"}
        try:
            tree = self._call("Page.getFrameTree")
        except Exception:
            tree = {}

        def walk(node: dict) -> None:
            frame = node.get("frame") or {}
            url = str(frame.get("url") or "")
            if url and url != "about:blank":
                frames.append(CdpFrame(self._browser, self, url,
                                       iframe_targets.get(url, "")))
            for child in node.get("childFrames") or []:
                walk(child)

        root = tree.get("frameTree") or {}
        for child in root.get("childFrames") or []:
            walk(child)
        seen = {f.url for f in frames}
        for url, target_id in iframe_targets.items():
            if url and url not in seen:
                frames.append(CdpFrame(self._browser, self, url, target_id))
        return frames

    def frame_box(self, url_part: str) -> dict | None:
        """vid2api Page.frame_box：DOM pierce 找 src 含 url_part 的 iframe 盒。"""
        try:
            self._call("DOM.enable")
        except Exception:
            pass
        try:
            doc = self._call("DOM.getDocument", {"depth": -1, "pierce": True})
        except Exception:
            return None
        found: list[dict] = []

        def walk(node: Any) -> None:
            if not isinstance(node, dict) or found:
                return
            if str(node.get("nodeName", "")).upper() == "IFRAME":
                attrs = node.get("attributes") or []
                pairs = dict(zip(attrs[::2], attrs[1::2]))
                if url_part in (pairs.get("src") or ""):
                    found.append(node)
                    return
            for key in ("children", "shadowRoots", "pseudoElements"):
                for child in node.get(key) or []:
                    walk(child)
            inner = node.get("contentDocument")
            if isinstance(inner, dict):
                walk(inner)

        walk(doc.get("root") or {})
        if not found:
            return None
        try:
            model = self._call("DOM.getBoxModel", {"nodeId": found[0].get("nodeId")})
        except Exception:
            return None
        content = ((model.get("model") or {}).get("content")) or []
        if len(content) < 8:
            return None
        xs, ys = content[0::2], content[1::2]
        return {"x": min(xs), "y": min(ys),
                "width": max(xs) - min(xs), "height": max(ys) - min(ys)}


class CdpBrowser:
    """Chromium 子进程 + 浏览器级 CDP 连接（context 兼容层）。"""

    def __init__(self, process: subprocess.Popen, conn: CdpConnection,
                 proxy_cfg: dict[str, str]):
        self._process = process
        self._conn = conn
        self._proxy_cfg = proxy_cfg
        self._pages: dict[str, CdpPage] = {}
        conn.on_event(self._on_event)

    # -- 事件：代理鉴权 -------------------------------------------------------
    def _on_event(self, message: dict) -> None:
        method = message.get("method") or ""
        session_id = message.get("sessionId")
        params = message.get("params") or {}
        if method == "Fetch.authRequired":
            username = self._proxy_cfg.get("username", "")
            password = self._proxy_cfg.get("password", "")
            auth = ({"response": "ProvideCredentials", "username": username,
                     "password": password} if username or password
                    else {"response": "CancelAuth"})
            self._conn.send_only("Fetch.continueWithAuth",
                                 {"requestId": params.get("requestId"), "authChallengeResponse": auth},
                                 session_id=session_id)
        elif method == "Fetch.requestPaused":
            self._conn.send_only("Fetch.continueRequest",
                                 {"requestId": params.get("requestId")},
                                 session_id=session_id)

    def _process_dead(self) -> bool:
        return self._process.poll() is not None

    def _targets(self) -> list[dict]:
        try:
            result = self._conn.call("Target.getTargets", timeout=5)
            return result.get("targetInfos") or []
        except Exception:
            return []

    def _live_target_ids(self) -> set[str]:
        return {str(t.get("targetId") or "") for t in self._targets()}

    def _attach(self, target_id: str) -> CdpPage:
        existing = self._pages.get(target_id)
        if existing:
            return existing
        result = self._conn.call("Target.attachToTarget",
                                 {"targetId": target_id, "flatten": True})
        page = CdpPage(self, target_id, str(result.get("sessionId") or ""))
        self._pages[target_id] = page
        for method, params in (
            ("Page.enable", {}),
            ("Runtime.enable", {}),
        ):
            try:
                page._call(method, params)
            except Exception:
                pass
        if self._proxy_cfg.get("username") or self._proxy_cfg.get("password"):
            try:
                page._call("Fetch.enable", {"handleAuthRequests": True})
            except Exception:
                pass
        return page

    @property
    def pages(self) -> list[CdpPage]:
        live = []
        for target in self._targets():
            if target.get("type") != "page":
                continue
            target_id = str(target.get("targetId") or "")
            if not target_id:
                continue
            try:
                live.append(self._attach(target_id))
            except Exception:
                continue
        live_ids = {p.target_id for p in live}
        for target_id in list(self._pages):
            if target_id not in live_ids and target_id not in self._live_target_ids():
                self._pages.pop(target_id, None)
        return live

    def new_page(self) -> CdpPage:
        result = self._conn.call("Target.createTarget", {"url": "about:blank"})
        return self._attach(str(result.get("targetId") or ""))

    def cookies(self) -> list[dict[str, Any]]:
        try:
            result = self._conn.call("Storage.getCookies", timeout=10)
            cookies = result.get("cookies") or []
        except Exception:
            cookies = []
            pages = self.pages
            if pages:
                try:
                    result = pages[0]._call("Network.getAllCookies", timeout=10)
                    cookies = result.get("cookies") or []
                except Exception:
                    cookies = []
        return [dict(c) for c in cookies]

    def clear_cookies(self, domain_substrings: tuple[str, ...] = ()) -> int:
        """删除指定域 cookie（含 httpOnly），返回删除数。

        JS document.cookie 清不掉 httpOnly 的 authToken；已存 token 401
        时必须经 CDP 真删，否则重新授权仍复用同一失效 cookie。
        """
        deleted = 0
        for cookie in self.cookies():
            domain = str(cookie.get("domain") or "")
            if domain_substrings and not any(p in domain for p in domain_substrings):
                continue
            params = {
                "name": str(cookie.get("name") or ""),
                "domain": domain,
                "path": str(cookie.get("path") or "/"),
            }
            for method in ("Storage.deleteCookies", "Network.deleteCookies"):
                try:
                    if method.startswith("Storage"):
                        self._conn.call(method, params, timeout=10)
                    else:
                        pages = self.pages
                        if not pages:
                            break
                        pages[0]._call(method, params, timeout=10)
                    deleted += 1
                    break
                except Exception:
                    continue
        return deleted

    def close(self) -> None:
        # 先 Browser.close 让 Chromium flush cookie/profile 再退出（vid2api 同款）
        try:
            self._conn.call("Browser.close", timeout=5)
        except Exception:
            pass
        try:
            self._process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self._process.terminate()
            try:
                self._process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
        self._conn.close()


def clear_stale_profile_lock(
    profile_dir: str | Path,
    *,
    hostname: str | None = None,
    pid_alive=None,
) -> bool:
    """清除失效的 Chromium SingletonLock。

    profile 持久化在数据卷、容器每次部署重建 hostname 都会变，旧容器
    留下的 SingletonLock（symlink 指向 ``<旧hostname>-<pid>``）会让新
    Chromium 判定 profile 被占用而拒绝启动 CDP（pre35 2026-12-31
    保活账号 8972 实测：profile appears to be in use by another
    Chromium process on another computer）。锁属于其他 hostname，或
    本机 pid 已不存在时，删除 SingletonLock/Cookie/Socket；本机 pid
    仍存活时不碰，交给上层报 profile 正被占用。
    """
    import socket

    profile = Path(profile_dir)
    lock = profile / "SingletonLock"
    try:
        target = os.readlink(lock)
    except OSError:
        return False
    lock_host, sep, lock_pid = str(target).rpartition("-")
    if not sep or not lock_pid.isdigit():
        return False
    current_host = hostname if hostname is not None else socket.gethostname()
    if lock_host == current_host:
        alive = pid_alive
        if alive is None:
            def alive(pid: int) -> bool:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return False
                except PermissionError:
                    return True
                except OSError:
                    return False
                return True

        if alive(int(lock_pid)):
            return False
    removed = False
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        try:
            (profile / name).unlink()
            removed = True
        except OSError:
            pass
    return removed


def launch_cdp_browser(
    profile_dir: str | Path,
    *,
    proxy: str = "",
    headless: bool = False,
    display: str = "",
    executable: str = "",
    channel: str = "",
    ignore_https_errors: bool = False,
) -> CdpBrowser:
    """启动 Chromium 子进程并连上 CDP。profile 目录即 user-data-dir。"""
    exe = find_chromium(executable, channel)
    if not exe:
        raise CdpError("未找到 Chromium 二进制（系统 chromium / google-chrome），无法启动 Google 浏览器")
    profile = Path(profile_dir)
    profile.mkdir(parents=True, exist_ok=True)
    # 容器重建后旧 SingletonLock 会让 Chromium 拒绝启动，先清失效锁
    clear_stale_profile_lock(profile)
    # 旧 DevToolsActivePort 残留会误导连接，先清掉等新进程重写
    port_file = profile / "DevToolsActivePort"
    try:
        port_file.unlink()
    except OSError:
        pass
    args = build_chromium_args(
        exe, profile, proxy=proxy, headless=headless and not display,
        ignore_https_errors=ignore_https_errors,
    )
    env = dict(os.environ)
    if display:
        env["DISPLAY"] = display
    # Chromium stderr 落到 profile 目录：CDP 起不来时（profile 锁、显示
    # 不可用、沙箱问题等）能直接看到原因，而不是只有一个超时报错。
    stderr_path = profile / "chromium-stderr.log"
    try:
        if stderr_path.exists() and stderr_path.stat().st_size > 1024 * 1024:
            stderr_path.unlink()
    except OSError:
        pass
    try:
        stderr_file = open(stderr_path, "ab")
    except OSError:
        stderr_file = None
    process = subprocess.Popen(
        args, env=env, stdout=subprocess.DEVNULL,
        stderr=stderr_file if stderr_file is not None else subprocess.DEVNULL,
    )
    if stderr_file is not None:
        stderr_file.close()

    def _stderr_tail() -> str:
        try:
            lines = stderr_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        tail = [line.strip() for line in lines[-5:] if line.strip()]
        return ("；Chromium stderr: " + " | ".join(tail)[:500]) if tail else ""

    try:
        deadline = time.monotonic() + 30
        ws_url = ""
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise CdpError(
                    f"Chromium 启动后立即退出（exit={process.returncode}）{_stderr_tail()}"
                )
            try:
                lines = port_file.read_text(encoding="utf-8").strip().splitlines()
            except OSError:
                lines = []
            if len(lines) >= 2 and lines[0].isdigit():
                ws_url = f"ws://127.0.0.1:{lines[0]}{lines[1]}"
                break
            time.sleep(0.2)
        if not ws_url:
            raise CdpError(
                f"Chromium CDP 端口未就绪（DevToolsActivePort 超时）{_stderr_tail()}"
            )
        conn = CdpConnection(ws_url)
        browser = CdpBrowser(process, conn, parse_proxy(proxy))
        if headless and not display:
            _strip_headless_ua(browser)
        return browser
    except Exception:
        try:
            process.terminate()
            process.wait(timeout=3)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass
        raise


def _strip_headless_ua(browser: CdpBrowser) -> None:
    """headless 回退时去掉 UA 里的 HeadlessChrome 字样。"""
    try:
        version = browser._conn.call("Browser.getVersion", timeout=5)
        ua = str(version.get("userAgent") or "")
        if "HeadlessChrome" not in ua:
            return
        clean = ua.replace("HeadlessChrome", "Chrome")
        for page in browser.pages:
            page._call("Emulation.setUserAgentOverride", {"userAgent": clean})
    except Exception:
        pass

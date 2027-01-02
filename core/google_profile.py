"""Google 授权邮箱：tkvip 取号 + 持久浏览器 profile 登录/保活/站点授权。

流程（2026-12-19 按需求落地）：
1. 从 tkhao.vip（tkvip）按商品 3283 / 规格 4765 下单，轮询订单拿到卡密，
   卡密格式 ``邮箱|密码``（也兼容 vid2api 的 ``账号----密码----...`` 格式）。
2. 用该账号在**专属持久 profile**（data/google_profiles/<hash>/）里登录
   Google；登录后 profile 保留在项目数据目录，后续保活/授权都复用同一
   profile，不重新输密码。
3. 登录中出现的「开通两步验证 / 添加恢复邮箱 / 添加恢复电话」等提示一律
   点跳过（Not now / Skip）；真正的两步验证挑战（输码/手机确认）不硬闯，
   以 ``two_factor_required`` 状态上报，后续再接。
4. 保活：后台周期性用同一 profile 打开 myaccount 刷新会话；会话失效且
   配置允许时用保存的密码自动重登。
5. 站点授权：用已登录 profile 打开目标站（如 freebeat.ai），点
   Sign in -> Continue with Google -> 选账号 -> 同意，回到站点后提取
   cookie/token。遇到 Cloudflare 验证时先等待自愈，再尝试配置的
   ``google_cf_hook``（module:function，用户已有过 CF 代码的挂载点），
   仍不过则以 ``challenge_required`` 上报并留截图，不假装成功。

密码/API Key 只进数据库与请求头，绝不写日志、不进 profile 目录的元数据。
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import random
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import requests

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

DEFAULT_TKVIP_BASE_URL = "https://www.tkhao.vip"
DEFAULT_TKVIP_GOODS_ID = 3283
DEFAULT_TKVIP_SUB_ID = 4765

GOOGLE_SIGNIN_URL = (
    "https://accounts.google.com/signin/v2/identifier"
    "?continue=https%3A%2F%2Fmyaccount.google.com%2F&flowName=GlifWebSignIn&flowEntry=ServiceLogin"
)
GOOGLE_MYACCOUNT_URL = "https://myaccount.google.com/"
GOOGLE_MAIL_URL = "https://mail.google.com/mail/u/0/#inbox"


def _config_get(key: str, default: str = "") -> str:
    env = os.environ.get(key.upper(), "")
    if env:
        return env
    try:
        from core.config_store import config_store

        return str(config_store.get(key, default) or default)
    except Exception:
        return default


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _as_int(value: Any, default: int, *, lo: int, hi: int) -> int:
    try:
        number = int(float(str(value).strip()))
    except (TypeError, ValueError):
        number = default
    return min(max(number, lo), hi)


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _positive_id(value: Any) -> int | None:
    try:
        number = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None
    return number if 1 <= number <= 10**9 else None


def parse_tkvip_goods_list(
    raw: Any,
    *,
    legacy_goods_id: int = DEFAULT_TKVIP_GOODS_ID,
    legacy_sub_id: int = DEFAULT_TKVIP_SUB_ID,
) -> list[dict[str, int]]:
    """解析多组商品/规格配置 -> [{goods_id, sub_id}, ...]（保序去重）。

    ``google_tkvip_goods_list`` 为 JSON 数组 ``[{goods_id, sub_id}]``
    （也兼容 list 对象、[goods, sub] 二元组、goodsId/subId 别名）。
    未配置/全部无效时回退旧单组 ``google_tkvip_goods_id/sub_id``
    （旧值即第一组），再不行用默认 3283/4765，保证至少一组可用。
    """
    items: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            items = []
        else:
            try:
                items = json.loads(text)
            except ValueError:
                items = []
    result: list[dict[str, int]] = []
    seen: set[tuple[int, int]] = set()
    if isinstance(items, list):
        for item in items:
            goods_id = sub_id = None
            if isinstance(item, dict):
                goods_id = _positive_id(item.get("goods_id", item.get("goodsId", item.get("goods"))))
                sub_id = _positive_id(item.get("sub_id", item.get("subId", item.get("sub"))))
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                goods_id = _positive_id(item[0])
                sub_id = _positive_id(item[1])
            if goods_id and sub_id and (goods_id, sub_id) not in seen:
                seen.add((goods_id, sub_id))
                result.append({"goods_id": goods_id, "sub_id": sub_id})
    if not result:
        goods_id = _positive_id(legacy_goods_id) or DEFAULT_TKVIP_GOODS_ID
        sub_id = _positive_id(legacy_sub_id) or DEFAULT_TKVIP_SUB_ID
        result = [{"goods_id": goods_id, "sub_id": sub_id}]
    return result


@dataclass
class GoogleProfileConfig:
    tkvip_base_url: str = DEFAULT_TKVIP_BASE_URL
    tkvip_api_key: str = ""
    tkvip_goods_id: int = DEFAULT_TKVIP_GOODS_ID
    tkvip_sub_id: int = DEFAULT_TKVIP_SUB_ID
    # 多组商品/规格（按序尝试，业务拒绝自动切下一组）；第一组与上面两字段一致。
    tkvip_goods_list: list[dict[str, int]] = field(
        default_factory=lambda: [{"goods_id": DEFAULT_TKVIP_GOODS_ID, "sub_id": DEFAULT_TKVIP_SUB_ID}]
    )
    profile_root: str = ""
    headless: bool = True
    proxy: str = ""
    use_proxy_pool: bool = True
    browser_executable_path: str = ""
    browser_channel: str = ""
    login_timeout_seconds: int = 180
    keepalive_enabled: bool = True
    keepalive_interval_seconds: int = 6 * 3600
    keepalive_relogin: bool = True
    cf_hook: str = ""
    cf_wait_seconds: int = 25
    cf_rotate_retries: int = 2
    ignore_https_errors: bool = False

    @classmethod
    def from_store(cls, overrides: dict[str, Any] | None = None) -> "GoogleProfileConfig":
        data = dict(overrides or {})

        def pick(key: str, default: str = "") -> str:
            value = data.get(key)
            if value not in (None, ""):
                return str(value)
            return _config_get(key, default)

        api_key = (
            str(data.get("google_tkvip_api_key") or "")
            or os.environ.get("TKVIP_API_KEY", "")
            or os.environ.get("TKHAO_API_KEY", "")
            or _config_get("google_tkvip_api_key", "")
            or _config_get("tkhao_api_key", "")
        )
        legacy_goods_id = _as_int(pick("google_tkvip_goods_id", str(DEFAULT_TKVIP_GOODS_ID)), DEFAULT_TKVIP_GOODS_ID, lo=1, hi=10**9)
        legacy_sub_id = _as_int(pick("google_tkvip_sub_id", str(DEFAULT_TKVIP_SUB_ID)), DEFAULT_TKVIP_SUB_ID, lo=1, hi=10**9)
        # 多组配置优先；overrides 可直接传 list，配置存储里是 JSON 字符串。
        goods_list_raw = data.get("google_tkvip_goods_list")
        if goods_list_raw in (None, ""):
            goods_list_raw = _config_get("google_tkvip_goods_list", "")
        goods_list = parse_tkvip_goods_list(
            goods_list_raw, legacy_goods_id=legacy_goods_id, legacy_sub_id=legacy_sub_id
        )
        return cls(
            tkvip_base_url=pick("google_tkvip_base_url", DEFAULT_TKVIP_BASE_URL).rstrip("/"),
            tkvip_api_key=api_key,
            tkvip_goods_id=goods_list[0]["goods_id"],
            tkvip_sub_id=goods_list[0]["sub_id"],
            tkvip_goods_list=goods_list,
            profile_root=pick("google_profile_root", ""),
            headless=_as_bool(pick("google_browser_headless", "true"), True),
            proxy=pick("google_proxy_url", "") or pick("proxy_url", ""),
            use_proxy_pool=_as_bool(pick("google_use_proxy_pool", "true"), True),
            browser_executable_path=pick("google_browser_executable_path", ""),
            browser_channel=pick("google_browser_channel", ""),
            login_timeout_seconds=_as_int(pick("google_login_timeout_seconds", "180"), 180, lo=30, hi=900),
            keepalive_enabled=_as_bool(pick("google_keepalive_enabled", "true"), True),
            keepalive_interval_seconds=_as_int(pick("google_keepalive_interval_seconds", str(6 * 3600)), 6 * 3600, lo=300, hi=7 * 86400),
            keepalive_relogin=_as_bool(pick("google_keepalive_relogin", "true"), True),
            cf_hook=pick("google_cf_hook", ""),
            cf_wait_seconds=_as_int(pick("google_cf_wait_seconds", "25"), 25, lo=0, hi=300),
            cf_rotate_retries=_as_int(pick("google_cf_rotate_retries", "2"), 2, lo=0, hi=10),
            ignore_https_errors=_as_bool(pick("google_ignore_https_errors", "false"), False),
        )

    def resolved_profile_root(self) -> Path:
        if self.profile_root:
            return Path(self.profile_root).expanduser()
        return Path(__file__).resolve().parent.parent / "data" / "google_profiles"


# ---------------------------------------------------------------------------
# tkvip 取号（与 vid2api app/tkhao.py 同一供应商契约）
# ---------------------------------------------------------------------------


class TkvipError(RuntimeError):
    pass


class TkvipRejected(TkvipError):
    """供应商明确拒绝（success=false）：没有下单/扣费，可安全重试。"""


_ACCOUNT_PREFIXES = ("账号:", "账号：", "邮箱:", "邮箱：")
_PASSWORD_PREFIXES = ("密码:", "密码：")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_DASH_SEP_RE = re.compile(r"-{2,}")


def _strip_prefix(text: str, prefixes: tuple[str, ...]) -> str:
    value = str(text or "").strip()
    for prefix in prefixes:
        if value.startswith(prefix):
            return value[len(prefix):].strip()
    return value


def _password_and_extra(rest: str) -> tuple[str, str]:
    """邮箱之后的字符串 -> (password, extra)，只认四类分隔符。

    支持 ``|``、``----``/``---``/``--`` 系列、分号 ``;；``、冒号
    ``:：``（分隔符两侧空格可有可无）。``|`` 分隔时密码原样保留到
    行尾（密码本身含 ``|`` 不截断，3283/4765 严格两段格式）；
    ``----`` 系列下余下部分记 extra（如恢复链接）；分号/冒号下密码
    取到下一分号/空白为止，余下记 extra。其他形态（空格、逗号、
    单 ``-`` 等）不识别，返回空密码由上层报错。
    """
    text = rest.strip()
    # 邮箱后直接跟「密码:xxx」标签：标签后即密码
    for prefix in _PASSWORD_PREFIXES:
        if text.startswith(prefix):
            tokens = text[len(prefix):].strip().split()
            if not tokens:
                return "", ""
            return tokens[0], "|".join(tokens[1:])
    if not text:
        return "", ""
    # ---- 系列（可带两侧空格）
    match = _DASH_SEP_RE.match(text)
    if match:
        parts = [part.strip() for part in _DASH_SEP_RE.split(text[match.end():]) if part.strip()]
        if not parts:
            return "", ""
        return _strip_prefix(parts[0], _PASSWORD_PREFIXES), "|".join(parts[1:])
    # | 管道线：密码原样到行尾，不截断含 | 的密码
    if text.startswith("|"):
        return _strip_prefix(text[1:].strip(), _PASSWORD_PREFIXES), ""
    # 分号（含全角）
    if text[0] in ";；":
        parts = [part.strip() for part in re.split(r"[;；]", text[1:]) if part.strip()]
        if not parts:
            return "", ""
        password = _strip_prefix(parts[0].split()[0], _PASSWORD_PREFIXES)
        extra_parts = parts[0].split()[1:] + parts[1:]
        return password, "|".join(extra_parts)
    # 冒号（含全角）：密码取到空白为止（密码内冒号保留）
    if text[0] in ":：":
        remainder = _strip_prefix(text[1:].strip(), _PASSWORD_PREFIXES)
        tokens = remainder.split()
        if not tokens:
            return "", ""
        return tokens[0], "|".join(tokens[1:])
    return "", ""


def parse_google_card(text: str) -> dict[str, str]:
    """解析一张卡密 -> {email, password, extra}（tkvip 取号与手动导入共用）。

    只兼容四类分隔符：``|``、``----``/``---``/``--`` 系列、分号
    ``;；``、冒号 ``:：``，如 ``账号|密码``、``账号----密码----链接``、
    ``账号;密码``、``账号:密码``。以邮箱为锚点正则定位，其后第一个
    分隔符序列后的 token 为密码；``|`` 分隔时密码原样保留不截断。
    无邮箱形态的账号走同样的分隔符切分兜底。
    """
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("卡密为空")
    match = _EMAIL_RE.search(raw)
    if match:
        email = match.group(0)
        password, extra = _password_and_extra(raw[match.end():])
    else:
        # 非邮箱账号兜底：按分隔符优先级切第一段为账号、余下同规则取密码
        head = _strip_prefix(raw, _ACCOUNT_PREFIXES)
        dash = _DASH_SEP_RE.search(head)
        if dash:
            email = head[:dash.start()].strip()
            password, extra = _password_and_extra(head[dash.start():])
        elif "|" in head:
            email, _, tail = head.partition("|")
            email = email.strip()
            password, extra = _password_and_extra("|" + tail)
        else:
            sep = re.search(r"[;；:：]", head)
            if not sep:
                raise ValueError("卡密格式无法识别（应为 账号|密码）")
            email = head[:sep.start()].strip()
            password, extra = _password_and_extra(head[sep.start():])
    if not email or " " in email or "\t" in email:
        raise ValueError("卡密第一项不是账号")
    if not password:
        raise ValueError("卡密第二项不是密码")
    return {"email": email, "password": password, "extra": extra}


def parse_google_cards(cards: Any) -> list[dict[str, str]]:
    """订单 items[].cards -> 卡密列表（一行一张；list 形态也兼容）。"""
    if isinstance(cards, list):
        lines = [str(item) for item in cards if str(item or "").strip()]
    else:
        lines = [line for line in str(cards or "").splitlines() if line.strip()]
    if not lines:
        raise ValueError("订单已完成但没有交付卡密")
    return [parse_google_card(line) for line in lines]


def parse_account_lines(text: str) -> list[dict[str, str]]:
    """手动导入文本（account.txt 同款，每行 邮箱|密码）。"""
    return [parse_google_card(line) for line in str(text or "").splitlines() if line.strip()]


_TKVIP_RATE_LIMIT_RE = re.compile(
    r"过于频繁|太频繁|请求频繁|rate[\s_-]?limit|too many requests", re.IGNORECASE
)
_TKVIP_RATE_LIMIT_SECONDS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*秒")
TKVIP_RATE_LIMIT_MAX_RETRIES = 3


def tkvip_rate_limit_wait(message: str) -> float | None:
    """供应商限流拒绝 -> 建议等待秒数；非限流返回 None。

    「购买请求过于频繁，请 1 秒后再试」类不是商品不可用：按提示秒数
    加 0.5~1.0s 随机抖动等待（提示 1 秒即等 1.5~2s），无提示秒数
    默认等 1.5~2s；上限 31s 防异常提示把任务挂太久。
    """
    text = str(message or "")
    if not _TKVIP_RATE_LIMIT_RE.search(text):
        return None
    match = _TKVIP_RATE_LIMIT_SECONDS_RE.search(text)
    if match:
        return min(float(match.group(1)), 30.0) + random.uniform(0.5, 1.0)
    return random.uniform(1.5, 2.0)


class TkvipClient:
    """tkhao.vip 供应商客户端：下单 -> 轮询订单 -> 卡密。"""

    def __init__(self, base_url: str, api_key: str, *, session: Any = None, timeout: int = 30):
        base = str(base_url or "").strip().rstrip("/")
        if not base.startswith("https://"):
            raise TkvipError("tkvip 接口地址必须是 HTTPS")
        if not api_key:
            raise TkvipError("尚未配置 tkvip API Key（设置页 Google 邮箱 / google_tkvip_api_key）")
        self.base_url = base
        self.api_key = str(api_key)
        self.session = session or requests.Session()
        # 与 vid2api 一致：不继承环境代理，避免容器内 127.0.0.1 代理不可达。
        try:
            self.session.trust_env = False
        except Exception:
            pass
        self.timeout = timeout

    def _call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = self.session.request(
                method,
                self.base_url + path,
                headers={"X-API-Key": self.api_key},
                timeout=self.timeout,
                **kwargs,
            )
        except requests.RequestException as exc:
            detail = str(exc)
            if len(detail) > 220:
                detail = detail[:90] + " … " + detail[-130:]
            raise TkvipError(f"tkvip 接口请求失败（{type(exc).__name__}: {detail}），结果待核查") from exc
        try:
            payload = response.json()
        except ValueError:
            snippet = str(getattr(response, "text", "") or "")[:120].replace("\n", " ")
            raise TkvipError(
                f"tkvip 接口返回非 JSON（HTTP {getattr(response, 'status_code', '?')}）：{snippet}，结果待核查"
            ) from None
        if not isinstance(payload, dict):
            raise TkvipError("tkvip 接口返回异常：未知")
        if payload.get("success") is not True:
            raise TkvipRejected(f"tkvip 接口拒绝：{str(payload.get('message') or '供应商拒绝了请求')[:120]}")
        if not isinstance(payload.get("data"), dict):
            raise TkvipError("tkvip 接口返回异常：数据格式不对，结果待核查")
        return payload["data"]

    def purchase(self, goods_id: int, sub_id: int, quantity: int) -> dict[str, Any]:
        data = self._call(
            "POST",
            "/api/v2/purchase",
            json={"goods_id": int(goods_id), "sub_id": int(sub_id), "quantity": int(quantity)},
        )
        if not data.get("order_sn"):
            raise TkvipError("下单成功但未返回订单号，结果待核查")
        return data

    def order(self, order_sn: str) -> dict[str, Any]:
        return self._call("GET", f"/api/v2/order/{order_sn}")

    def acquire(
        self,
        *,
        goods_id: int = DEFAULT_TKVIP_GOODS_ID,
        sub_id: int = DEFAULT_TKVIP_SUB_ID,
        quantity: int = 1,
        poll_timeout_seconds: int = 300,
        poll_interval_seconds: float = 3.0,
        log_fn: Callable[[str], None] = print,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> dict[str, Any]:
        """下单并等交付，返回 {order_sn, cards:[{email,password,extra}], raw_status}。

        只有 purchase 阶段的供应商明确拒绝抛 ``TkvipRejected``（没下单、
        没扣费，可安全切下一组商品）；一旦拿到 order_sn，后续任何失败
        （查单被拒/超时/卡密异常）都转 ``TkvipError``——订单已存在，
        绝不能切组重复购买。
        """
        placed = self.purchase(goods_id, sub_id, quantity)
        order_sn = str(placed["order_sn"])
        log_fn(f"tkvip 已下单 order_sn={order_sn} goods={goods_id} sub={sub_id} qty={quantity}，等待交付…")
        deadline = time.time() + max(10, int(poll_timeout_seconds))
        last_status: Any = placed.get("status")
        while True:
            try:
                data = self.order(order_sn)
            except TkvipRejected as exc:
                raise TkvipError(
                    f"tkvip 订单 {order_sn} 已下单，查单被拒（{exc}）；不要重复下单，稍后按订单号同步"
                ) from exc
            last_status = data.get("status")
            items = data.get("items") or []
            cards: list[dict[str, str]] = []
            for item in items:
                if isinstance(item, dict) and item.get("cards"):
                    try:
                        cards.extend(parse_google_cards(item["cards"]))
                    except ValueError as exc:
                        raise TkvipError(
                            f"tkvip 订单 {order_sn} 已交付但卡密解析失败（{exc}）；不要重复下单"
                        ) from exc
            if cards:
                log_fn(f"tkvip 订单 {order_sn} 已交付 {len(cards)} 个账号")
                return {"order_sn": order_sn, "cards": cards, "status": last_status}
            if int(last_status or 0) == 4:
                raise TkvipError(f"tkvip 订单 {order_sn} 已完成但没有卡密")
            if time.time() >= deadline:
                raise TkvipError(
                    f"tkvip 订单 {order_sn} 等待交付超时（status={last_status}）；"
                    "订单号已保留，可稍后按订单号同步，不要重复下单"
                )
            sleep_fn(max(0.5, float(poll_interval_seconds)))

    def acquire_from_goods_list(
        self,
        goods_list: list[dict[str, int]],
        *,
        quantity: int = 1,
        start_index: int = 0,
        poll_timeout_seconds: int = 300,
        poll_interval_seconds: float = 3.0,
        log_fn: Callable[[str], None] = print,
        sleep_fn: Callable[[float], None] = time.sleep,
        on_success: Callable[[dict[str, int]], None] | None = None,
    ) -> dict[str, Any]:
        """按序逐组取号：业务拒绝（无库存/下架/规格无效等）切下一组。

        从 ``start_index``（上次成功组）开始、整圈轮完所有组，减少无效
        尝试。限流拒绝（「购买请求过于频繁，请 N 秒后再试」）不是商品
        不可用：同组按提示等待后重试，最多重试
        ``TKVIP_RATE_LIMIT_MAX_RETRIES`` 次仍限流才切下一组；组间切换
        也等 1~2s，避免连打触发限流。传输不确定/已下单后失败
        （``TkvipError`` 非拒绝类）立即上抛，绝不切组重复购买。全部
        被拒时抛聚合 ``TkvipRejected``，列出每组原因。成功结果带
        goods_id/sub_id/goods_index。
        """
        entries = parse_tkvip_goods_list(goods_list)
        total = len(entries)
        start = int(start_index or 0) % total
        if total > 1:
            first = entries[start]
            log_fn(
                f"tkvip 共 {total} 组商品/规格，从第 {start + 1} 组"
                f"（goods={first['goods_id']} sub={first['sub_id']}"
                f"{'，上次成功组' if start else ''}）开始尝试，业务拒绝自动切下一组"
            )
        failures: list[str] = []
        for offset in range(total):
            index = (start + offset) % total
            entry = entries[index]
            result = None
            rate_limit_retries = 0
            while result is None:
                try:
                    result = self.acquire(
                        goods_id=entry["goods_id"],
                        sub_id=entry["sub_id"],
                        quantity=quantity,
                        poll_timeout_seconds=poll_timeout_seconds,
                        poll_interval_seconds=poll_interval_seconds,
                        log_fn=log_fn,
                        sleep_fn=sleep_fn,
                    )
                except TkvipRejected as exc:
                    # purchase 阶段明确拒绝：没下单没扣费，可安全重试/切组。
                    wait = tkvip_rate_limit_wait(str(exc))
                    if wait is not None and rate_limit_retries < TKVIP_RATE_LIMIT_MAX_RETRIES:
                        rate_limit_retries += 1
                        log_fn(
                            f"tkvip 第 {index + 1} 组限流（{exc}），等待 {wait:.1f}s 后"
                            f"同组重试（第 {rate_limit_retries}/{TKVIP_RATE_LIMIT_MAX_RETRIES} 次）"
                        )
                        sleep_fn(wait)
                        continue
                    failures.append(f"第{index + 1}组 goods={entry['goods_id']} sub={entry['sub_id']}: {exc}")
                    if offset + 1 < total:
                        nxt = entries[(index + 1) % total]
                        switch_wait = random.uniform(1.0, 2.0)
                        log_fn(
                            f"tkvip 第 {index + 1} 组不可用（{exc}），等待 {switch_wait:.1f}s 后"
                            f"切换下一组 goods={nxt['goods_id']} sub={nxt['sub_id']}"
                        )
                        sleep_fn(switch_wait)
                    break
                except TkvipError as exc:
                    log_fn(
                        f"tkvip 第 {index + 1} 组结果不确定（{exc}），"
                        "可能已下单/扣款，不切换其他组重复购买"
                    )
                    raise
            if result is None:
                continue
            result = {**result, "goods_id": entry["goods_id"], "sub_id": entry["sub_id"], "goods_index": index}
            log_fn(f"tkvip 取号成功组：第 {index + 1} 组 goods={entry['goods_id']} sub={entry['sub_id']}（下次从该组开始）")
            if on_success is not None:
                try:
                    on_success(entry)
                except Exception:
                    pass
            return result
        raise TkvipRejected(
            f"tkvip 全部 {total} 组商品/规格均不可用：" + "；".join(failures)
        )


# ---------------------------------------------------------------------------
# 持久 profile
# ---------------------------------------------------------------------------

_profile_locks: dict[str, threading.Lock] = {}
_profile_locks_guard = threading.Lock()


def profile_key(email: str) -> str:
    return hashlib.sha256(str(email or "").strip().lower().encode("utf-8")).hexdigest()[:24]


def profile_dir_for(email: str, config: GoogleProfileConfig) -> Path:
    return config.resolved_profile_root() / profile_key(email)


def _profile_lock(path: Path) -> threading.Lock:
    key = str(path)
    with _profile_locks_guard:
        lock = _profile_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _profile_locks[key] = lock
        return lock


def _write_profile_meta(profile_dir: Path, updates: dict[str, Any]) -> dict[str, Any]:
    """profile 旁的 meta.json（不含密码）：邮箱、状态、最近保活/授权记录。"""
    meta_path = profile_dir.parent / f"{profile_dir.name}.meta.json"
    meta: dict[str, Any] = {}
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    meta.update(updates)
    meta["updated_at"] = utcnow_iso()
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


def read_profile_meta(email: str, config: GoogleProfileConfig) -> dict[str, Any]:
    meta_path = config.resolved_profile_root() / f"{profile_key(email)}.meta.json"
    if not meta_path.is_file():
        return {}
    try:
        return json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


class GoogleProfileBrowser:
    """一个 Google 账号的持久 profile 浏览器（CDP 直连，不用 Playwright）。

    Chromium 子进程 + --user-data-dir=profile + CDP 驱动（vid2api 同款，
    见 core/google_cdp.py）。同一 profile 同时只允许一个实例
    （进程内锁 + Chromium 自身的 profile 锁）。
    """

    def __init__(
        self,
        email: str,
        config: GoogleProfileConfig,
        *,
        log_fn: Callable[[str], None] = print,
    ):
        self.email = str(email or "").strip()
        self.config = config
        self.log = log_fn
        self.profile_dir = profile_dir_for(self.email, config)
        self._lock = _profile_lock(self.profile_dir)
        self._locked = False
        self.context = None  # CdpBrowser（context 兼容层：pages/cookies/close）
        self.page = None
        self.desktop = None  # GoogleDesktop | None（VNC 桌面，见 core/google_desktop.py）

    def __enter__(self) -> "GoogleProfileBrowser":
        if not self._lock.acquire(blocking=False):
            raise RuntimeError(f"Google profile 正被占用（{self.email}），稍后再试")
        self._locked = True
        try:
            from core.google_cdp import launch_cdp_browser

            self.profile_dir.mkdir(parents=True, exist_ok=True)
            # vid2api 同款 VNC：组件齐全时浏览器 headed 跑在该 profile
            # 独立 Xvfb 桌面上，账号页「查看浏览器」经 noVNC 实时看/操作；
            # 组件缺失（本地开发）回退 headless。
            from core.google_desktop import GoogleDesktop, desktop_available, register_session
            display = ""
            if desktop_available():
                try:
                    self.desktop = GoogleDesktop()
                    display = self.desktop.start()
                    register_session(profile_key(self.email), self.email, self.desktop)
                    self.log(f"VNC 桌面已启动（{display}），可在账号页「查看浏览器」实时查看/操作")
                except Exception as exc:
                    self.log(f"VNC 桌面启动失败，回退 headless: {exc}")
                    self.desktop = None
                    display = ""
            self.context = launch_cdp_browser(
                self.profile_dir,
                proxy=self.config.proxy,
                headless=self.config.headless,
                display=display,
                executable=self.config.browser_executable_path,
                channel=self.config.browser_channel,
                ignore_https_errors=self.config.ignore_https_errors,
            )
            pages = self.pages()
            self.page = pages[0] if pages else self.context.new_page()
            return self
        except Exception:
            self._release()
            raise

    def _release(self) -> None:
        try:
            if self.context:
                self.context.close()
        except Exception:
            pass
        self.context = None
        self.page = None
        if self.desktop is not None:
            from core.google_desktop import unregister_session
            unregister_session(profile_key(self.email), self.desktop)
            self.desktop.close()
            self.desktop = None
        if self._locked:
            self._locked = False
            self._lock.release()

    def __exit__(self, exc_type, exc, tb) -> None:
        self._release()

    # -- 页面工具 -----------------------------------------------------------
    def pages(self) -> list:
        if not self.context:
            return []
        return [p for p in self.context.pages if not p.is_closed()]

    def active_page(self):
        pages = self.pages()
        return pages[-1] if pages else self.page

    def goto(self, url: str, *, timeout_ms: int = 60000) -> None:
        page = self.active_page()
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                page.wait_for_timeout(1200)
                return
            except Exception as exc:
                last_exc = exc
                if not any(marker in str(exc) for marker in ("ERR_EMPTY_RESPONSE", "ERR_CONNECTION_CLOSED", "ERR_CONNECTION_RESET")):
                    raise
                page.wait_for_timeout(2000 * (attempt + 1))
        raise last_exc  # type: ignore[misc]

    def screenshot(self, label: str) -> str:
        try:
            shots = self.config.resolved_profile_root() / "_screenshots"
            shots.mkdir(parents=True, exist_ok=True)
            path = shots / f"{profile_key(self.email)}-{label}-{int(time.time())}.png"
            self.active_page().screenshot(path=str(path))
            return str(path)
        except Exception:
            return ""

    def cookies(self, domain_substrings: tuple[str, ...] = ()) -> list[dict[str, Any]]:
        if not self.context:
            return []
        result = []
        for cookie in self.context.cookies():
            domain = str(cookie.get("domain") or "")
            if domain_substrings and not any(part in domain for part in domain_substrings):
                continue
            result.append(dict(cookie))
        return result

    def clear_site_cookies(self, domain_substrings: tuple[str, ...] = ()) -> int:
        if not self.context or not hasattr(self.context, "clear_cookies"):
            return 0
        try:
            return int(self.context.clear_cookies(domain_substrings) or 0)
        except Exception:
            return 0

    def cookie_header(self, domain_substrings: tuple[str, ...] = ()) -> str:
        pairs = {}
        for cookie in self.cookies(domain_substrings):
            name = str(cookie.get("name") or "")
            if name:
                pairs[name] = str(cookie.get("value") or "")
        return "; ".join(f"{name}={value}" for name, value in pairs.items())


# ---------------------------------------------------------------------------
# Google 登录状态机
# ---------------------------------------------------------------------------

# 登录后/登录中可直接跳过的提示（开通 2FA、恢复邮箱/电话、个性化等）
_SKIP_TEXTS = (
    "Not now", "Skip", "No thanks", "Remind me later", "Maybe later", "Do this later",
    "以后再说", "跳过", "暂不", "不是现在", "稍后再说", "不用了",
)
_AGREE_TEXTS = ("I agree", "Agree", "同意", "接受")
_STAY_SIGNED_IN_TEXTS = ("Yes", "是")
_USE_ANOTHER_ACCOUNT_TEXTS = (
    "Use another account", "Add another account", "Use a different account",
    "使用其他账号", "使用其他帐号", "使用其他账户", "添加其他账号", "改用其他账号",
)

_BLOCKER_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("wrong_password", ("wrong password", "密码错误", "incorrect password")),
    ("account_not_found", ("couldn't find your google account", "找不到您的 google 帐号", "找不到您的 google 账号")),
    ("account_disabled", ("account has been disabled", "帐号已被停用", "账号已被停用", "account is disabled")),
    ("browser_not_secure", ("this browser or app may not be secure", "此浏览器或应用可能不安全", "couldn't sign you in")),
    ("captcha_required", ("type the text you hear", "enter the characters", "unusual traffic", "异常流量", "请输入您听到的文字")),
    ("phone_verification_required", ("verify it's you", "验证您的身份", "confirm your recovery phone", "enter a phone number")),
    ("two_factor_required", (
        "2-step verification", "两步验证", "enter a code", "输入验证码",
        "tap yes", "点按“是”", "authenticator", "get a verification code",
    )),
)


def is_account_chooser(url: str, text: str) -> bool:
    """是否真在 Google 账号选择器页（而非同意/继续页顶部的账号 chip）。

    同意页顶部也显示账号邮箱且可点击（点它会回到选择器）；若无条件优先
    点邮箱，会在选择器与同意页之间死循环，永远点不到 Continue。
    """
    lowered_url = str(url or "").lower()
    if "accountchooser" in lowered_url or "selectaccount" in lowered_url:
        return True
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in (
        "choose an account", "choose account", "选择账号", "选择帐号", "选择账户",
    ))


def classify_google_page(url: str, text: str, email: str = "") -> str:
    """纯函数分类（可单测）：logged_in / account_chooser / identifier / password /
    skip_prompt / consent / 各种 blocker / unknown。"""
    lowered_url = str(url or "").lower()
    lowered = str(text or "").lower()
    if "/interstitials/" in lowered_url or "enroll into 2-step" in lowered or "will soon enforce" in lowered:
        return "skip_prompt"
    # profile 已有会话时 myaccount 校验会先跳账号选择器（continue=myaccount）：
    # 必须识别为可点选状态，否则登录状态机 stall 后误报未完成。
    if is_account_chooser(url, text):
        return "account_chooser"
    if "myaccount.google.com" in lowered_url or "mail.google.com" in lowered_url:
        if "/signin" not in lowered_url and "servicelogin" not in lowered_url:
            return "logged_in"
    # 开通 2FA 的推销页优先于 two_factor blocker：有跳过按钮就是提示页。
    has_skip = any(t.lower() in lowered for t in _SKIP_TEXTS)
    if has_skip and any(
        marker in lowered
        for marker in (
            "2-step verification", "两步验证", "recovery email", "recovery phone",
            "辅助邮箱", "辅助电话", "protect your account", "保护您的帐号", "保护您的账号",
            "add a phone number", "personalize", "个性化",
        )
    ):
        return "skip_prompt"
    for state, markers in _BLOCKER_PATTERNS:
        if any(marker in lowered for marker in markers):
            # 密码页上也可能出现 "2-Step Verification" 字样脚注；有密码框时不算 blocker，
            # 由调用方结合 DOM 判断，这里只按文本走。
            return state
    if "accounts.google.com" in lowered_url:
        if "signin/identifier" in lowered_url or "signin/v2/identifier" in lowered_url:
            return "identifier"
        if "challenge/pwd" in lowered_url or "signin/challenge" in lowered_url:
            return "password"
        if "oauth" in lowered_url or "consent" in lowered_url:
            return "consent"
        if has_skip:
            return "skip_prompt"
    return "unknown"


def _page_text(page) -> str:
    try:
        return page.evaluate("() => document.body ? document.body.innerText : ''") or ""
    except Exception:
        return ""


def _click_text(page, texts: tuple[str, ...], *, timeout_ms: int = 2500) -> str:
    """按可见文本点击按钮/链接，返回命中的文本。"""
    for text in texts:
        for selector in (
            f'button:has-text("{text}")',
            f'[role="button"]:has-text("{text}")',
            f'a:has-text("{text}")',
        ):
            try:
                matches = page.locator(selector)
                for index in range(min(matches.count(), 6)):
                    locator = matches.nth(index)
                    if not locator.is_visible():
                        continue
                    label = (locator.inner_text(timeout=800) or "").strip()
                    if len(label) > 40 or "skip to content" in label.lower():
                        continue
                    locator.click(timeout=timeout_ms)
                    page.wait_for_timeout(900)
                    return text
            except Exception:
                continue
    return ""


def _click_button_text(page, texts: tuple[str, ...]) -> str:
    """只点真正的按钮（button / role=button），文本精确或短文本包含匹配。

    站点页脚常有 "Get it on Google Play" 之类外链，宽松 has-text 会误点。
    """
    for text in texts:
        try:
            locator = page.get_by_role("button", name=text, exact=True).first
            if locator.count() and locator.is_visible():
                locator.click(timeout=3000)
                page.wait_for_timeout(1200)
                return text
        except Exception:
            pass
    for text in texts:
        try:
            matches = page.locator(f'button:has-text("{text}"), [role="button"]:has-text("{text}")')
            for index in range(min(matches.count(), 6)):
                locator = matches.nth(index)
                if not locator.is_visible():
                    continue
                label = (locator.inner_text(timeout=1000) or "").strip()
                if "skip to content" in label.lower():
                    continue
                if len(label) <= 40 and text.lower() in label.lower():
                    locator.click(timeout=3000)
                    page.wait_for_timeout(1200)
                    return text
        except Exception:
            continue
    return ""


def _click_exact_text(page, texts: tuple[str, ...]) -> str:
    """按精确可见文本点击（很多站点 Login 是 div/span，不是 button/a）。"""
    for text in texts:
        try:
            matches = page.get_by_text(text, exact=True)
            for index in range(min(matches.count(), 6)):
                locator = matches.nth(index)
                if locator.is_visible():
                    locator.click(timeout=3000)
                    page.wait_for_timeout(1200)
                    return text
        except Exception:
            continue
    return ""


def _type_into(page, selector: str, value: str) -> bool:
    try:
        locator = page.locator(selector).first
        if not locator.count() or not locator.is_visible():
            return False
        locator.click(timeout=3000)
        locator.fill("")
        locator.press_sequentially(value, delay=45)
        page.wait_for_timeout(350)
        return True
    except Exception:
        return False


@dataclass
class GoogleLoginResult:
    ok: bool
    state: str
    email: str
    profile_dir: str
    message: str = ""
    screenshot: str = ""
    trace: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "state": self.state,
            "email": self.email,
            "profile_dir": self.profile_dir,
            "message": self.message,
            "screenshot": self.screenshot,
            "trace": self.trace,
        }


def _verify_logged_in(browser: GoogleProfileBrowser, email: str, log_fn=None) -> bool:
    """打开 myaccount 确认会话真的建立（而不是停在半路页面）。

    profile 已有会话时 myaccount 常先跳账号选择器
    （/v3/signin/accountchooser?continue=myaccount）：点选本账号后
    再验证，而不是把选择器当未登录。选择器里没有本账号则返回 False，
    交登录状态机走 Use another account -> identifier。
    """
    log = log_fn or (lambda _msg: None)
    try:
        browser.goto(GOOGLE_MYACCOUNT_URL, timeout_ms=45000)
    except Exception:
        return False
    page = browser.active_page()
    url = page.url or ""
    for _ in range(3):
        text = _page_text(page)
        state = classify_google_page(url, text, email)
        if state == "account_chooser":
            if not _select_google_account(browser, email, log):
                return False
            page.wait_for_timeout(1800)
            url = page.url or ""
            continue
        if state == "skip_prompt" and _click_text(page, _SKIP_TEXTS):
            page.wait_for_timeout(1800)
            url = page.url or ""
            continue
        break
    if "accounts.google.com" in url:
        # 还停在登录域（identifier/password/consent 等）即会话未建立；
        # 页面文本含邮箱（如选择器/同意页 chip）不能算已登录。
        return False
    text = _page_text(page)
    if email and email.lower() in text.lower():
        return True
    return "myaccount.google.com" in url and "google account" in text.lower()


def login_google(
    email: str,
    password: str,
    config: GoogleProfileConfig,
    *,
    log_fn: Callable[[str], None] = print,
    browser: GoogleProfileBrowser | None = None,
) -> GoogleLoginResult:
    """在持久 profile 里登录 Google。已登录则直接复用会话。

    ``browser`` 传入时在该已打开的 profile 上操作（保活/授权复用），
    否则自开自关。
    """
    if browser is not None:
        return _login_google_in_browser(browser, email, password, config, log_fn=log_fn)
    with GoogleProfileBrowser(email, config, log_fn=log_fn) as opened:
        return _login_google_in_browser(opened, email, password, config, log_fn=log_fn)


def _login_google_in_browser(
    browser: GoogleProfileBrowser,
    email: str,
    password: str,
    config: GoogleProfileConfig,
    *,
    log_fn: Callable[[str], None],
) -> GoogleLoginResult:
    trace: list[str] = []

    def finish(ok: bool, state: str, message: str) -> GoogleLoginResult:
        shot = "" if ok else browser.screenshot(state)
        _write_profile_meta(
            browser.profile_dir,
            {
                "email": email,
                "google_state": state,
                "google_last_login_at": utcnow_iso() if ok else read_profile_meta(email, config).get("google_last_login_at", ""),
                "google_last_checked_at": utcnow_iso(),
                "google_last_message": message,
            },
        )
        log_fn(f"Google 登录 {email}: {state} {message}".strip())
        return GoogleLoginResult(
            ok=ok, state=state, email=email,
            profile_dir=str(browser.profile_dir), message=message,
            screenshot=shot, trace=trace,
        )

    # 1) 先看 profile 里是否已有有效会话
    if _verify_logged_in(browser, email, log_fn):
        trace.append("already_logged_in")
        return finish(True, "logged_in", "profile 已有 Google 会话，直接复用")

    if not password:
        return finish(False, "password_missing", "profile 无会话且未提供密码")

    # 2) 走登录页状态机
    try:
        browser.goto(GOOGLE_SIGNIN_URL)
    except Exception as exc:
        return finish(False, "navigation_failed", f"打开 Google 登录页失败: {exc}")

    deadline = time.time() + config.login_timeout_seconds
    entered_email = False
    entered_password = False
    last_state = ""
    stall_rounds = 0
    while time.time() < deadline:
        page = browser.active_page()
        url = page.url or ""
        text = _page_text(page)
        state = classify_google_page(url, text, email)
        if state != last_state:
            trace.append(state)
            log_fn(f"Google 登录页状态: {state} ({url[:90]})")
            last_state = state
            stall_rounds = 0
        else:
            stall_rounds += 1

        if state == "logged_in":
            if _verify_logged_in(browser, email):
                return finish(True, "logged_in", "Google 登录成功，profile 会话已保存")
            browser.goto(GOOGLE_SIGNIN_URL)
            continue

        if state == "account_chooser":
            if _select_google_account(browser, email, log_fn):
                trace.append("account_selected")
                entered_email = True
                page.wait_for_timeout(1800)
                continue
            # 选择器里没有本账号：走 Use another account 进 identifier 输入
            clicked = (
                _click_button_text(page, _USE_ANOTHER_ACCOUNT_TEXTS)
                or _click_exact_text(page, _USE_ANOTHER_ACCOUNT_TEXTS)
                or _click_text(page, _USE_ANOTHER_ACCOUNT_TEXTS)
            )
            if clicked:
                trace.append(f"use_another_account:{clicked}")
                page.wait_for_timeout(1800)
                continue

        if state == "identifier" or (not entered_email and page.locator('#identifierId').count()):
            # Google 标识符框是 type=text name=identifier（不是 type=email）
            if _type_into(page, '#identifierId, input[name="identifier"], input[type="email"]', email):
                entered_email = True
                if not _click_text(page, ("Next", "下一步")):
                    page.keyboard.press("Enter")
                page.wait_for_timeout(1800)
                continue

        if state == "password" or page.locator('input[type="password"]:visible').count():
            # 密码框存在时，文本里的 2FA 字样多半是脚注，不当 blocker
            if entered_password and state in {"wrong_password"}:
                return finish(False, "wrong_password", "Google 提示密码错误")
            if _type_into(page, 'input[type="password"]:visible', password):
                entered_password = True
                if not _click_text(page, ("Next", "下一步")):
                    page.keyboard.press("Enter")
                page.wait_for_timeout(2200)
                continue

        if state == "skip_prompt":
            clicked = _click_text(page, _SKIP_TEXTS)
            if clicked:
                trace.append(f"skip:{clicked}")
                page.wait_for_timeout(1500)
                continue

        if state in {
            "wrong_password", "account_not_found", "account_disabled",
            "browser_not_secure", "captcha_required",
            "phone_verification_required", "two_factor_required",
        }:
            messages = {
                "wrong_password": "Google 提示密码错误",
                "account_not_found": "Google 找不到该账号",
                "account_disabled": "Google 账号已被停用",
                "browser_not_secure": "Google 拒绝此浏览器登录（自动化特征），需换浏览器通道/代理后重试",
                "captcha_required": "Google 要求输入验证码字符，需人工或验证码服务接手",
                "phone_verification_required": "Google 要求电话验证，后续再接",
                "two_factor_required": "Google 要求两步验证（输码/手机确认），后续再接",
            }
            return finish(False, state, messages[state])

        # 通用推进：同意条款 / 保持登录 / 跳过提示 / 继续
        clicked = (
            _click_text(page, _AGREE_TEXTS)
            or _click_text(page, _SKIP_TEXTS)
            or _click_text(page, ("Continue", "继续", "Done", "完成", "Confirm", "确认"))
        )
        if clicked:
            trace.append(f"click:{clicked}")
            page.wait_for_timeout(1500)
            continue
        if "stay signed in" in text.lower() or "保持登录" in text:
            if _click_text(page, _STAY_SIGNED_IN_TEXTS):
                trace.append("stay_signed_in:yes")
                page.wait_for_timeout(1500)
                continue

        if stall_rounds >= 8:
            break
        page.wait_for_timeout(1200)

    # 超时前最后验一次（可能已登录但停在未知页）
    if _verify_logged_in(browser, email):
        return finish(True, "logged_in", "Google 登录成功，profile 会话已保存")
    return finish(False, last_state or "timeout", "Google 登录流程未完成（见截图与 trace）")


def keepalive_google(
    email: str,
    password: str,
    config: GoogleProfileConfig,
    *,
    log_fn: Callable[[str], None] = print,
) -> dict[str, Any]:
    """保活一次：用 profile 打开 myaccount + Gmail 刷新会话；失效则按配置重登。"""
    with GoogleProfileBrowser(email, config, log_fn=log_fn) as browser:
        alive = _verify_logged_in(browser, email, log_fn)
        relogged = False
        state = "logged_in" if alive else "session_expired"
        message = "会话有效，已刷新" if alive else "会话已失效"
        if alive:
            try:
                browser.goto(GOOGLE_MAIL_URL, timeout_ms=45000)
                browser.active_page().wait_for_timeout(2500)
            except Exception as exc:
                message = f"myaccount 有效，但 Gmail 刷新失败: {exc}"
        elif config.keepalive_relogin and password:
            result = _login_google_in_browser(browser, email, password, config, log_fn=log_fn)
            alive = result.ok
            relogged = result.ok
            state = result.state
            message = f"会话失效后自动重登: {result.message}"
        _write_profile_meta(
            browser.profile_dir,
            {
                "email": email,
                "google_state": state,
                "google_last_keepalive_at": utcnow_iso(),
                "google_last_checked_at": utcnow_iso(),
                "google_last_message": message,
            },
        )
        log_fn(f"Google 保活 {email}: {state} {message}")
        return {
            "ok": alive,
            "state": state,
            "email": email,
            "profile_dir": str(browser.profile_dir),
            "relogged": relogged,
            "message": message,
            "last_keepalive_at": utcnow_iso(),
        }


# ---------------------------------------------------------------------------
# 用 profile 授权登录站点（如 freebeat.ai）
# ---------------------------------------------------------------------------


@dataclass
class SitePreset:
    name: str
    url: str
    signin_texts: tuple[str, ...] = ("Sign in", "Log in", "Login", "登录")
    google_texts: tuple[str, ...] = (
        "Continue with Google", "Sign in with Google", "Log in with Google",
        "Google", "使用 Google", "通过 Google",
    )
    success_host: str = ""
    cookie_domains: tuple[str, ...] = ()
    token_cookie_names: tuple[str, ...] = ("authToken", "accessToken", "access_token", "token", "session_token")


SITE_PRESETS: dict[str, SitePreset] = {
    "freebeat": SitePreset(
        name="freebeat",
        url="https://freebeat.ai/",
        success_host="freebeat.ai",
        cookie_domains=("freebeat.ai", "freebeatfit.com"),
    ),
    "elevenlabs": SitePreset(
        name="elevenlabs",
        url="https://elevenlabs.io/app/sign-in",
        signin_texts=("Sign in", "Log in", "Login", "Get started", "Sign up", "登录", "注册"),
        success_host="elevenlabs.io",
        cookie_domains=("elevenlabs.io",),
        token_cookie_names=("authToken", "accessToken", "access_token", "token", "session_token", "__session", "session"),
    ),
    "higgsfield": SitePreset(
        name="higgsfield",
        url="https://higgsfield.ai/",
        signin_texts=("Sign in", "Log in", "Login", "Get started", "Sign up", "登录", "注册"),
        success_host="higgsfield.ai",
        cookie_domains=("higgsfield.ai",),
        token_cookie_names=("authToken", "accessToken", "access_token", "token", "session_token", "__session", "session"),
    ),
}


def is_cloudflare_challenge(url: str, title: str, text: str) -> bool:
    lowered = f"{title}\n{text}".lower()
    return (
        "__cf_chl" in str(url or "")
        or "just a moment" in lowered
        or "请稍候" in lowered
        or "verify you are human" in lowered
        or "正在进行安全验证" in lowered
        or "checking your browser" in lowered
    )


# Vercel Security Checkpoint（Freebeat /callback 实测 2026-12-25）：
# 「Failed to verify your browser / Code 11 / Vercel Security Checkpoint」。
# 与 CF 不同它没有可点的 widget，靠 JS 自动验证后跳转；callback 是一次性
# 的，等待期间绝不刷新/乱点。等满仍不过按 challenge_required 返回，
# 触发既有代理轮换后整轮重跑授权（重新 Continue with Google 拿新
# callback），不要刷新旧 callback。
VERCEL_CHECKPOINT_WAIT_SECONDS = 60

_VERCEL_CHECKPOINT_MARKERS = (
    "vercel security checkpoint",
    "failed to verify your browser",
    "verifying your browser",
)


def is_vercel_checkpoint(url: str, title: str, text: str) -> bool:
    """页面是否 Vercel Security Checkpoint（纯函数，任何站点通用）。

    「Code 11」单独出现太泛（普通错误页也有），必须伴随 checkpoint
    文案或 .well-known/vercel/security URL 才算命中。"""
    lowered_url = str(url or "").lower()
    if ".well-known/vercel/security" in lowered_url:
        return True
    lowered = f"{title}\n{text}".lower()
    return any(marker in lowered for marker in _VERCEL_CHECKPOINT_MARKERS)


def vercel_checkpoint_code(text: str) -> str:
    """从 checkpoint 页文本提取 Code 编号（纯函数），没有返回空。"""
    match = re.search(r"\bcode\s*[:#]?\s*(\d+)\b", str(text or ""), re.I)
    return match.group(1) if match else ""


def vercel_checkpoint_action(
    seen_since: float, now: float,
    wait_seconds: float = VERCEL_CHECKPOINT_WAIT_SECONDS,
) -> str:
    """checkpoint 等待判定（纯函数）：未等满耐心等（不刷新不点），
    等满放弃并按 challenge_required 返回触发代理轮换。"""
    if seen_since and now - seen_since >= max(0.0, float(wait_seconds)):
        return "give_up"
    return "wait"


def _load_cf_hook(spec: str) -> Callable[..., bool] | None:
    """google_cf_hook = 'module:function'，用户已有过 CF 代码的挂载点。

    约定：hook(page, context, log_fn) -> bool（True 表示已通过验证）。
    """
    if not spec or ":" not in spec:
        return None
    module_name, _, func_name = spec.partition(":")
    module = importlib.import_module(module_name.strip())
    hook = getattr(module, func_name.strip())
    if not callable(hook):
        raise ValueError(f"google_cf_hook 不是可调用对象: {spec}")
    return hook


def _turnstile_checkbox_point(rect: dict) -> tuple[float, float]:
    """复选框点位（vid2api _click_cf_widget 同款）：帧左 +28，
    纵向 min(28, max(10, height//2))——不是几何中心。"""
    height = float(rect.get("height") or 0)
    return (float(rect["x"]) + 28, float(rect["y"]) + min(28, max(10, height // 2)))


# ---- Cloudflare 识别与点击：移植 vid2api refill_login 的成熟做法 ----
# snapshot 扫描 shadow roots + 同源 cdn-cgi wrapper 内嵌帧的绝对坐标；
# human_click 曲线接近（瞬移点击会被挑战遥测拒绝）；cf_gate 节奏
# （widget 未出现才刷新、已出现只点不刷、点击冷却、新帧立即点）。

_CF_BLOCKED_RE = re.compile(
    r"(incompatible browser extension or network configuration"
    r"|blocked the security verification process"
    r"|安全验证过程.*被阻止|扩展程序或网络设置.*阻止)",
    re.I,
)

CF_BLOCKED_MESSAGE = (
    "CF 验证组件被网络/浏览器配置拦截：页面显示验证过程已被阻止"
    "（challenges.cloudflare.com 不可达或验证请求被拦截），自动点击无法通过；"
    "请检查该账号代理出口能否访问 challenges.cloudflare.com、防火墙/分流规则"
    "是否放行验证请求，处理后重试授权"
)

_CHALLENGE_SNAPSHOT_JS = r"""
(() => {
  const iframes = [];
  // Challenge widgets hide inside shadow roots (the CF interstitial
  // keeps its Turnstile in one): collect every open shadow root.
  const roots = [document];
  const collectRoots = (root) => {
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot) { roots.push(el.shadowRoot); collectRoots(el.shadowRoot); }
    }
  };
  collectRoots(document);
  for (const root of roots) {
    for (const el of root.querySelectorAll('iframe')) {
      const r = el.getBoundingClientRect();
      iframes.push({src: el.src || '', x: Math.round(r.left), y: Math.round(r.top),
                    width: Math.round(r.width), height: Math.round(r.height)});
    }
  }
  // Same-origin iframe documents (the CF /cdn-cgi/challenge-platform/
  // wrapper) are readable: surface nested frames with absolute
  // coordinates, otherwise clicks land on the outer frame's corner.
  const scanInner = (doc, ox, oy) => {
    for (const sub of doc.querySelectorAll('iframe')) {
      const sr = sub.getBoundingClientRect();
      if (sr.width <= 0 || sr.height <= 0) continue;
      const ax = ox + Math.round(sr.left), ay = oy + Math.round(sr.top);
      iframes.push({src: sub.src || '', x: ax, y: ay,
                    width: Math.round(sr.width), height: Math.round(sr.height), nested: true});
      try { if (sub.contentDocument) scanInner(sub.contentDocument, ax, ay); } catch (e) {}
    }
  };
  for (const frame of [...iframes]) {
    try {
      const el = [...document.querySelectorAll('iframe')].find(e => (e.src || '') === frame.src);
      if (el && el.contentDocument) scanInner(el.contentDocument, frame.x, frame.y);
    } catch (e) { /* cross-origin: keep the outer rect */ }
  }
  return {iframes,
          turnstileKey: document.querySelector('[data-sitekey]')?.getAttribute('data-sitekey') || ''};
})()
"""


def identify_challenge_frames(iframes: list[dict], turnstile_key: str = "") -> dict | None:
    """从 snapshot iframe 列表识别验证帧（vid2api _captcha_frame 同款，
    另加 hCaptcha checkbox）。返回 {kind, sitekey, frame} 或 None；
    cdn-cgi wrapper 只作无内嵌帧时的兜底。"""
    from urllib.parse import parse_qs, urlsplit

    wrapper = None
    for frame in iframes or []:
        src = str(frame.get("src") or "")
        if "challenges.cloudflare.com" in src:
            key = (parse_qs(urlsplit(src).query).get("sitekey") or [""])[0]
            return {"kind": "turnstile", "sitekey": key or turnstile_key, "frame": frame}
        if "cdn-cgi/challenge-platform" in src:
            # 同源 wrapper 的 src 也含 turnstile 字样，必须先于泛 turnstile 匹配，
            # 否则会拿 wrapper 的大框坐标点错位置（内嵌帧才是精确坐标）
            wrapper = wrapper or frame
            continue
        if "turnstile" in src:
            key = (parse_qs(urlsplit(src).query).get("sitekey") or [""])[0]
            return {"kind": "turnstile", "sitekey": key or turnstile_key, "frame": frame}
        if "hcaptcha.com" in src and "frame=checkbox" in src:
            return {"kind": "hcaptcha", "sitekey": "", "frame": frame}
        if "recaptcha" in src and "anchor" in src:
            key = (parse_qs(urlsplit(src).query).get("k") or [""])[0]
            return {"kind": "recaptcha", "sitekey": key, "frame": frame}
    if wrapper is not None:
        return {"kind": "turnstile", "sitekey": turnstile_key, "frame": wrapper}
    if turnstile_key:
        return {"kind": "turnstile", "sitekey": turnstile_key, "frame": None}
    return None


def is_cf_blocked(text: str) -> bool:
    return bool(_CF_BLOCKED_RE.search(str(text or "")))


def human_click_path(sx: float, sy: float, x: float, y: float, *,
                     steps: int, bend: float, jitters: list[tuple[float, float]]) -> list[tuple[int, int]]:
    """human_click 的接近轨迹（纯函数）：smoothstep ease + 中段弯曲 + 抖动。"""
    points = []
    for i in range(1, steps + 1):
        t = i / steps
        ease = t * t * (3 - 2 * t)
        px = sx + (x - sx) * ease + bend * (1 - abs(2 * t - 1))
        py = sy + (y - sy) * ease
        jx, jy = jitters[i - 1] if i - 1 < len(jitters) else (0.0, 0.0)
        points.append((round(px + jx), round(py + jy)))
    return points


def human_click(page, x: float, y: float) -> None:
    """像人一样点击（vid2api Page.human_click 移植）：曲线接近 +
    微调 + hover dwell + press/release 间隔。挑战遥测看移动历史与
    hover 时长，瞬移点击会被拒绝。"""
    x, y = int(x), int(y)
    sx, sy = getattr(page, "_human_mouse", None) or (max(0, x - 220), max(0, y - 130))
    steps = random.randint(10, 14)
    bend = random.uniform(-26, 26)
    jitters = [(random.uniform(-1.5, 1.5), random.uniform(-1.5, 1.5)) for _ in range(steps)]
    for px, py in human_click_path(sx, sy, x, y, steps=steps, bend=bend, jitters=jitters):
        page.mouse.move(px, py)
        page.wait_for_timeout(int(random.uniform(30, 80)))
    for _ in range(2):
        page.mouse.move(x + random.randint(-2, 2), y + random.randint(-2, 2))
        page.wait_for_timeout(int(random.uniform(50, 110)))
    page.mouse.move(x, y)
    page.wait_for_timeout(int(random.uniform(250, 500)))  # hover dwell
    page.mouse.down()
    page.wait_for_timeout(int(random.uniform(80, 150)))
    page.mouse.up()
    try:
        page._human_mouse = (x, y)
    except Exception:
        pass
    page.wait_for_timeout(300)


def _challenge_snapshot(page) -> dict:
    try:
        snap = page.evaluate(_CHALLENGE_SNAPSHOT_JS)
        return snap if isinstance(snap, dict) else {}
    except Exception:
        return {}


def _click_cf_widget(page, log_fn, frame: dict | None = None) -> bool:
    """点击 CF 复选框（vid2api _click_cf_widget 兜底链）：
    snapshot 帧坐标 → frames 帧元素 bounding_box（DOM pierce）命中 →
    帧内 checkbox/label locator。点到返回 True。"""
    if frame:
        x, y = _turnstile_checkbox_point(frame)
        human_click(page, x, y)
        log_fn(f"已模拟人工点击验证复选框 ({int(x)},{int(y)})")
        return True
    # frames：挑战帧元素在顶层页的命中盒（DOM pierce + 浏览器 hit-testing）
    for part in ("challenges.cloudflare.com", "challenge-platform", "hcaptcha.com"):
        try:
            for fr in page.frames:
                if part not in (fr.url or ""):
                    continue
                box = fr.frame_element().bounding_box()
                if not box:
                    continue
                rect = {"x": box["x"], "y": box["y"], "width": box["width"], "height": box["height"]}
                x, y = _turnstile_checkbox_point(rect)
                human_click(page, x, y)
                log_fn(f"已模拟人工点击验证复选框（帧命中盒 {part}）({int(x)},{int(y)})")
                return True
        except Exception:
            continue
    # 帧内找 checkbox/label 直接点
    try:
        for fr in page.frames:
            url = fr.url or ""
            if not any(part in url for part in ("challenges.cloudflare.com", "challenge-platform", "hcaptcha.com")):
                continue
            for selector in ('input[type="checkbox"]', '[role="checkbox"]', "label"):
                try:
                    locator = fr.locator(selector).first
                    if locator.count() and locator.is_visible():
                        box = locator.bounding_box()
                        if box:
                            human_click(page, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                        else:
                            locator.click(timeout=3000)
                        log_fn(f"已点击验证帧内 {selector}")
                        return True
                except Exception:
                    continue
    except Exception:
        pass
    return False


def _turnstile_token_present(page) -> bool:
    """页面隐藏字段里是否已有 Turnstile/reCAPTCHA 响应 token。"""
    try:
        value = page.evaluate(
            """() => {
              for (const name of ['cf-turnstile-response', 'g-recaptcha-response']) {
                const el = document.querySelector(`[name="${name}"]`);
                if (el && String(el.value || '').length > 20) return true;
              }
              return false;
            }"""
        )
        return bool(value)
    except Exception:
        return False


def _google_signin_button_present(page) -> bool:
    """登录弹窗里 Google 按钮是否已出现（Turnstile 通过后才渲染时用）。"""
    try:
        return bool(page.evaluate(
            """() => {
              const texts = ['continue with google', 'sign in with google',
                             '使用 google', '通过 google'];
              for (const el of document.querySelectorAll(
                  'button,[role="button"],a')) {
                const r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) continue;
                const label = (el.innerText || el.getAttribute('aria-label') || '')
                  .trim().toLowerCase();
                if (texts.some(t => label.includes(t))) return true;
              }
              return false;
            }"""
        ))
    except Exception:
        return False


def _click_turnstile_checkbox(page, log_fn) -> bool:
    """识别验证帧并模拟人工点击（内嵌小组件场景用）。"""
    snap = _challenge_snapshot(page)
    found = identify_challenge_frames(snap.get("iframes") or [], snap.get("turnstileKey") or "")
    if found and found.get("frame"):
        frame = found["frame"]
        log_fn(
            f"识别到 {found['kind']} 验证帧: {str(frame.get('src') or '')[:90]} "
            f"@({frame.get('x')},{frame.get('y')}) {frame.get('width')}x{frame.get('height')}"
        )
        return _click_cf_widget(page, log_fn, frame=frame)
    return _click_cf_widget(page, log_fn)


def _yescaptcha_client_key() -> str:
    """YesCaptcha Client Key：优先读验证服务 provider 设置（设置页填的那份），
    再回退旧 configs 表。provider 设置不写入 configs 表，只读后者会永远读不到。"""
    try:
        from infrastructure.provider_settings_repository import ProviderSettingsRepository

        merged = ProviderSettingsRepository().resolve_runtime_settings(
            "captcha", "yescaptcha_api"
        )
        key = str(merged.get("yescaptcha_key", "") or "").strip()
        if key:
            return key
    except Exception:
        pass
    try:
        from core.config_store import config_store

        return str(config_store.get("yescaptcha_key", "") or "").strip()
    except Exception:
        return ""


def _solve_turnstile_with_yescaptcha(page, log_fn) -> bool:
    """CF 点击/自愈失败时用项目 YesCaptcha 求解 Turnstile 并注入 token。"""
    key = _yescaptcha_client_key()
    if not key:
        return False  # 最后兜底而已：无 key 静默跳过，不刷屏
    try:
        site_key = page.evaluate(
            """() => {
              const el = document.querySelector('[data-sitekey]');
              if (el) return el.getAttribute('data-sitekey') || '';
              for (const f of document.querySelectorAll('iframe')) {
                const m = (f.src || '').match(/sitekey=([0-9A-Za-z_-]+)/) || (f.src || '').match(/\/([0-9]x[0-9A-Za-z_-]{10,})\//);
                if (m) return m[1];
              }
              const html = document.documentElement.innerHTML;
              const m = html.match(/sitekey["']?\s*[:=]\s*["']([0-9A-Za-z_-]{10,})["']/);
              return m ? m[1] : '';
            }"""
        )
    except Exception:
        site_key = ""
    if not site_key:
        log_fn("CF 页未提取到 Turnstile sitekey，无法求解")
        return False
    try:
        from providers.captcha.yescaptcha import YesCaptcha
        log_fn("调用 YesCaptcha 求解 Turnstile…")
        token = YesCaptcha(key).solve_turnstile(page.url or "", str(site_key))
        page.evaluate(
            """(token) => {
              for (const name of ['cf-turnstile-response', 'g-recaptcha-response']) {
                let el = document.querySelector(`[name="${name}"]`);
                if (!el) { el = document.createElement('input'); el.type = 'hidden'; el.name = name; document.body.appendChild(el); }
                el.value = token;
              }
              const form = document.querySelector('form');
              if (form) form.submit();
            }""",
            token,
        )
        return True
    except Exception as exc:
        log_fn(f"YesCaptcha 求解失败: {exc}")
        return False



def _handle_cloudflare(browser: GoogleProfileBrowser, config: GoogleProfileConfig, log_fn, *, embedded: bool = False) -> bool:
    """CF 处理（vid2api cf_gate 节奏移植）：预算 300s；
    widget 未出现时每 12s 刷新等待出现；已出现只点击不刷新；
    点击冷却 15s、新帧出现立即点；blocked 页刷新重试 60s 后
    报网络诊断。YesCaptcha/hook 仅最后兜底。"""
    page = browser.active_page()
    budget = max(300, config.cf_wait_seconds)
    started = time.time()
    deadline = started + budget
    last_refresh = started
    last_click = 0.0
    last_click_attempt = 0.0
    last_frame_key = None
    blocked_since = None
    blocked_last_refresh = 0.0
    log_fn(f"命中 Cloudflare 验证，按 vid2api 节奏处理（预算 {budget}s，可在账号页「查看浏览器」实时看）…")
    while time.time() < deadline:
        if page.is_closed():
            page = browser.active_page()
        text = _page_text(page)
        title = ""
        try:
            title = page.title()
        except Exception:
            pass
        text_cf = is_cloudflare_challenge(page.url or "", title, text)
        if not text_cf and not embedded:
            return True
        if embedded and not text_cf:
            # 内嵌验证（sso-callback 页）：widget 消失即通过
            snap0 = _challenge_snapshot(page)
            if not identify_challenge_frames(snap0.get("iframes") or [], snap0.get("turnstileKey") or ""):
                return True
        now = time.time()
        if is_cf_blocked(f"{title}\n{text}"):
            if blocked_since is None:
                blocked_since = now
                log_fn("CF 验证组件被拦截（blocked 页），刷新重试约 60s…")
            if now - blocked_since >= 60:
                log_fn(CF_BLOCKED_MESSAGE)
                return False
            if now - started >= 60 and now - blocked_last_refresh >= 30 and not embedded:
                blocked_last_refresh = now
                try:
                    page.reload(wait_until="domcontentloaded", timeout=30000)
                except Exception:
                    pass
            page.wait_for_timeout(1500)
            continue
        blocked_since = None
        snap = _challenge_snapshot(page)
        found = identify_challenge_frames(snap.get("iframes") or [], snap.get("turnstileKey") or "")
        frame = found.get("frame") if found else None
        frame_key = None
        if frame:
            frame_key = (frame.get("x"), frame.get("y"), frame.get("width"), frame.get("height"))
            if frame_key != last_frame_key:
                log_fn(
                    f"识别到 {found['kind']} 验证帧: {str(frame.get('src') or '')[:90]} "
                    f"@({frame.get('x')},{frame.get('y')}) {frame.get('width')}x{frame.get('height')}"
                    f"{'（内嵌帧）' if frame.get('nested') else ''}"
                )
        widget_present = bool(found and (frame or found.get("sitekey")))
        # 点击尝试本身也是出现探针：新帧立即点，否则 15s 冷却
        if now - last_click_attempt >= 15 or (frame_key is not None and frame_key != last_frame_key):
            last_click_attempt = now
            if _click_cf_widget(page, log_fn, frame=frame):
                last_click = now
                if frame_key is not None:
                    last_frame_key = frame_key
                page.wait_for_timeout(4000)
                continue
        # widget 未出现才刷新等待出现；已出现只点不刷；刚点过有沉降窗。
        # embedded（sso-callback）绝不刷新：auth_attempt_id 一次性，
        # 页面先 Wait 再出验证器，刷新会让 security check 直接失败。
        # Wait 阶段先耐心等验证器渲染：首次至少等 60s 才刷新，之后每 30s，
        # 急着刷新会打断 CF 挑战加载（用户实测）。
        if not embedded and now - started >= 60 and now - last_refresh >= 30 and now - last_click >= 20 and not widget_present:
            try:
                page.reload(wait_until="domcontentloaded", timeout=30000)
            except Exception:
                pass
            last_refresh = now
            log_fn("验证框未出现，刷新页面等待验证框出现…")
            page.wait_for_timeout(3000)
            continue
        page.wait_for_timeout(1500)
    if not is_cloudflare_challenge(page.url or "", page.title(), _page_text(page)) and not embedded:
        return True
    if _solve_turnstile_with_yescaptcha(page, log_fn):
        page.wait_for_timeout(5000)
        if not is_cloudflare_challenge(page.url or "", page.title(), _page_text(page)):
            return True
    hook = _load_cf_hook(config.cf_hook)
    if hook is not None:
        log_fn("命中 Cloudflare 验证，调用 google_cf_hook…")
        try:
            if hook(page, browser.context, log_fn):
                page.wait_for_timeout(2000)
                return not is_cloudflare_challenge(page.url or "", page.title(), _page_text(page))
        except Exception as exc:
            log_fn(f"google_cf_hook 执行失败: {exc}")
    return False


def _token_from_web_storage(page, names: tuple[str, ...]) -> str:
    """从 localStorage/sessionStorage 里找 token（部分站点不写 cookie）。"""
    try:
        value = page.evaluate(
            """(names) => {
              for (const store of [window.localStorage, window.sessionStorage]) {
                for (const name of names) {
                  const v = store.getItem(name);
                  if (v) return v;
                }
                for (let i = 0; i < store.length; i++) {
                  const k = store.key(i) || '';
                  if (/token/i.test(k)) {
                    const v = store.getItem(k);
                    if (v && v.length >= 16) return v;
                  }
                }
              }
              return '';
            }""",
            list(names),
        )
        return str(value or "").strip()
    except Exception:
        return ""


def _freebeat_stored_token_status(page, token: str) -> int:
    """用页面内 fetch 验证已存 Freebeat token 是否仍有效，返回 HTTP 状态码。

    profile 里残留的 authToken 可能已被踢（findCredits 401 logged out on
    another device），只看 token 存在就报授权成功会把失效 token 同步下游。
    网络异常返回 0（未知），不据此判定失效。
    """
    try:
        status = page.evaluate(
            """async (token) => {
              try {
                const r = await fetch('/api/proxy/v1/user/credits/findCredits', {
                  headers: {Authorization: token},
                  credentials: 'include',
                });
                return r.status;
              } catch (e) { return 0; }
            }""",
            token,
        )
        return int(status or 0)
    except Exception:
        return 0


def _clear_site_web_storage(page) -> None:
    """清站点 local/session storage 与 JS 可见 cookie，迫使重新走登录。"""
    try:
        page.evaluate(
            """() => {
              try { window.localStorage.clear(); } catch (e) {}
              try { window.sessionStorage.clear(); } catch (e) {}
              for (const part of document.cookie.split(';')) {
                const name = part.split('=')[0].trim();
                if (name) {
                  document.cookie = name + '=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/';
                }
              }
            }"""
        )
    except Exception:
        pass


def parse_firebase_auth_entry(key: str, raw: str) -> dict[str, Any]:
    """解析 localStorage 的 firebase:authUser:<apiKey>:[DEFAULT] 条目。

    返回 {access_token, refresh_token, token_expires_at(Unix 秒), firebase_api_key}；
    解析不出 access_token 时返回 {}。
    """
    match = re.match(r"^firebase:authUser:([^:]+):", str(key or ""))
    if not match:
        return {}
    try:
        data = json.loads(raw or "")
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    manager = data.get("stsTokenManager") if isinstance(data.get("stsTokenManager"), dict) else {}
    access_token = str(manager.get("accessToken") or "").strip()
    if not access_token:
        return {}
    expires_ms = manager.get("expirationTime")
    try:
        token_expires_at = int(float(expires_ms) / 1000) if expires_ms else 0
    except (TypeError, ValueError):
        token_expires_at = 0
    return {
        "access_token": access_token,
        "refresh_token": str(manager.get("refreshToken") or "").strip(),
        "token_expires_at": token_expires_at,
        "firebase_api_key": match.group(1),
    }


def _firebase_session_from_page(page) -> dict[str, Any]:
    """从 localStorage 提取 Firebase Auth 会话（ElevenLabs 等站点）。"""
    try:
        entries = page.evaluate(
            """() => {
              const out = {};
              for (let i = 0; i < window.localStorage.length; i++) {
                const k = window.localStorage.key(i) || '';
                if (k.startsWith('firebase:authUser:')) out[k] = window.localStorage.getItem(k) || '';
              }
              return out;
            }"""
        ) or {}
    except Exception:
        return {}
    for key, raw in entries.items():
        parsed = parse_firebase_auth_entry(str(key), str(raw))
        if parsed:
            return parsed
    return {}


# 注册引导：优先选个人/个人创作者类选项，再继续/跳过，直到功能页
_ONBOARDING_MARKERS = (
    "onboarding", "welcome to", "tell us", "how will you use", "what best describes",
    "which best describes", "answer 3 quick questions", "quick questions", "tailor freebeat",
    "what brings you", "get to know you", "set up your", "complete your profile",
    "欢迎", "告诉我们", "你将如何使用", "完善资料",
)
_ONBOARDING_PERSONAL_CHOICES = (
    # ElevenLabs 引导正确选择（ele2api 实测）：ElevenCreative、creator/video、Image & Video
    "ElevenCreative", "Image & Video", "Image and Video", "Video", "Creator",
    "Personal", "For personal use", "Personal use", "Individual", "Just me", "Myself",
    "AI Hobbyist", "Content creator", "Hobby", "Hobbyist", "Just exploring", "Exploring",
    "Freelancer", "Student", "个人", "个人使用", "创作者", "爱好", "随便看看",
)
# 付费计划/营销类选项绝不选（跳过付费、不勾营销）
_ONBOARDING_AVOID_MARKERS = (
    "upgrade", "upgrade now", "subscribe", "subscribe now", "select plan",
    "choose plan", "choose your plan", "explore all plans", "checkout",
    "start trial", "free trial", "paid", "premium", "pro plan", "business",
    "enterprise", "billing", "marketing", "newsletter", "promotional",
    "付费", "订阅", "营销", "选择计划", "立即升级",
)
# 订阅计划页只点跳过/免费入口，绝不点 Select plan / Subscribe 进结账
_PLAN_SKIP_TEXTS = (
    "Skip", "Skip for now", "Continue with free", "Continue for free",
    "Free plan", "Stay on free", "Explore later", "Maybe later", "Not now",
    "跳过", "稍后再说", "继续免费使用",
)
_PLAN_PAGE_MARKERS = (
    "select plan", "explore all plans", "choose your plan", "choose a plan",
    "subscription plan", "upgrade now", "start trial", "选择计划", "订阅计划",
)
# 18+/同意类复选框（营销勾选绝不勾）
_CHECKBOX_CONFIRM_MARKERS = (
    "18 years", "18 or older", "age of 18", "legal majority", "i confirm",
    "confirm you", "i agree", "agree to", "terms", "consent", "确认", "同意", "已满18",
)
_CHECKBOX_EXCLUDE_MARKERS = (
    "marketing", "newsletter", "promotional", "offers", "updates by email",
    "营销", "推广", "订阅资讯",
)
_ONBOARDING_NEXT_TEXTS = (
    "Continue", "Next", "Submit", "Get started", "Start creating", "Finish", "Done",
    "Skip", "Skip for now", "Maybe later", "继续", "下一步", "开始", "完成", "跳过",
)


def is_onboarding_url(url: str) -> bool:
    path = urlparse(str(url or "")).path.lower()
    return any(part in path for part in ("/onboarding", "/welcome", "/setup", "/get-started"))


def is_functional_app_page(url: str, text: str = "") -> bool:
    """功能页（如 ElevenLabs /app/home）：会话确立即可报成功，不当引导处理。"""
    path = urlparse(str(url or "")).path.lower().rstrip("/") or "/"
    if is_onboarding_url(url) or is_auth_callback_url(url):
        return False
    if any(part in path for part in ("/sign-in", "/signin", "/login", "/pricing", "/plans", "/checkout")):
        return False
    return path == "/app" or path.startswith("/app/")


def is_plan_page_text(text: str) -> bool:
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in _PLAN_PAGE_MARKERS)


# 促销/offer 弹窗（Freebeat 引导 Submit 后 /callback 的 40% OFF 弹窗实测）：
# 只点右上角关闭 X，绝不点 Claim/Make my free video 等付费/转化按钮。
_PROMO_OFFER_MARKERS = (
    "% off", "welcome offer", "special offer", "limited-time offer",
    "limited time offer", "discount auto-applied", "claim your discount",
    "your first music video is free", "make my free video", "claim 40% off",
    "no card needed", "first month", "优惠", "限时优惠", "折扣",
)
_PROMO_CLOSE_EXCLUDE = (
    "claim", "make my", "buy", "subscribe", "upgrade", "get started",
    "start", "领取", "购买", "订阅", "升级",
)


def is_promo_offer_text(text: str) -> bool:
    """页面是否出现促销/offer 弹窗文案（纯函数）。"""
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in _PROMO_OFFER_MARKERS)


def is_callback_error_text(text: str) -> bool:
    """SSO 回调页报错文案（纯函数）：Freebeat /callback 实测
    "Please refresh and try again / Unable to complete the request.
    Please try again later." + [Sign in with Google] 按钮，后端已拒绝
    本次 code 换 token，干等不会自愈，必须点按钮重试授权。"""
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in (
        "unable to complete the request",
        "please refresh and try again",
    ))


def pick_promo_close_candidate(
    candidates: list[dict], viewport: tuple[float, float] | None = None
) -> dict | None:
    """从可见按钮候选里挑弹窗关闭 X（纯函数）：aria-label Close/Dismiss、
    ×/✕ 文本，或无文本小图标按钮；排除 Claim/购买类，优先右上。
    视口外候选一律排除：Freebeat 首页页脚图标 y=11966 曾被当关闭 X
    连点 5 次（2026-12-31 pre35 实测），弹窗根本没关还烧授权轮次。"""
    best = None
    best_score = None
    for cand in candidates or []:
        label = " ".join(str(cand.get("label") or "").split()).strip()
        lowered = label.lower()
        if any(m in lowered for m in _PROMO_CLOSE_EXCLUDE):
            continue
        try:
            x, y = float(cand.get("x") or 0), float(cand.get("y") or 0)
            w, h = float(cand.get("w") or 0), float(cand.get("h") or 0)
        except (TypeError, ValueError):
            continue
        if w <= 0 or h <= 0 or w > 80 or h > 80:
            continue
        if x < 0 or y < 0 or y > 3000:
            continue
        if viewport is not None and (x > viewport[0] or y > viewport[1]):
            continue
        is_close_label = (
            lowered in {"×", "✕", "x", "close", "dismiss", "关闭"}
            or lowered.startswith(("close ", "dismiss "))
            or "close" == lowered.strip(" ×✕")
        )
        is_icon = not label and w <= 64 and h <= 64
        if not (is_close_label or is_icon):
            continue
        # 右上优先：x 越大、y 越小越好；明确 Close 标签再加权
        score = x - y * 2 + (10000 if is_close_label else 0)
        if best_score is None or score > best_score:
            best, best_score = cand, score
    return best


def _dismiss_promo_popup(page, log_fn) -> bool:
    """识别到促销弹窗时点右上角关闭 X（通用，任何站点）。点到返回 True。"""
    try:
        candidates = page.evaluate(
            """() => {
              const out = [];
              for (const el of document.querySelectorAll(
                  'button,[role="button"],a,[aria-label]')) {
                const r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0 || r.width > 80 || r.height > 80) continue;
                if (r.bottom <= 0 || r.top >= window.innerHeight
                    || r.right <= 0 || r.left >= window.innerWidth) continue;
                const label = ((el.getAttribute('aria-label') || el.innerText || '')
                  .trim().replace(/\\s+/g, ' '));
                if (label.length > 40) continue;
                out.push({label, x: r.left + r.width / 2, y: r.top + r.height / 2,
                          w: r.width, h: r.height});
              }
              return out;
            }"""
        ) or []
    except Exception:
        candidates = []
    cand = pick_promo_close_candidate(candidates)
    if not cand:
        log_fn("促销弹窗未找到关闭 X 候选")
        return False
    log_fn(f"促销弹窗点关闭 X: label={cand.get('label')!r} @({cand.get('x'):.0f},{cand.get('y'):.0f})")
    human_click(page, cand["x"], cand["y"])
    _safe_wait(page, 1200)
    return True


def is_avoid_onboarding_option(text: str) -> bool:
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in _ONBOARDING_AVOID_MARKERS)


def choose_plan_skip(options: list[str]) -> str:
    """计划页从可见选项里挑跳过/免费入口（纯函数）；没有返回空，绝不选付费。"""
    normalized = {" ".join(str(o or "").split()).lower(): str(o or "").strip() for o in options or []}
    for text in _PLAN_SKIP_TEXTS:
        if text.lower() in normalized:
            return normalized[text.lower()]
    return ""


def should_check_onboarding_checkbox(label: str, checked: bool = False) -> bool:
    """18+/同意类未勾复选框才勾（纯函数）；营销类绝不勾。"""
    if checked:
        return False
    lowered = " ".join(str(label or "").split()).lower()
    if not lowered or any(m in lowered for m in _CHECKBOX_EXCLUDE_MARKERS):
        return False
    return any(m in lowered for m in _CHECKBOX_CONFIRM_MARKERS)


def is_onboarding_page(url: str, text: str) -> bool:
    if is_onboarding_url(url):
        return True
    if is_functional_app_page(url, text):
        return False
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in _ONBOARDING_MARKERS)


def is_auth_callback_url(url: str) -> bool:
    """站点 SSO/OAuth 回调页（如 higgsfield /auth/sso-callback?code=）：
    登录尚未完成（常还要过 CF 再跳转功能页），绝不能误判授权成功。"""
    path = urlparse(str(url or "")).path.lower()
    return any(part in path for part in (
        "sso-callback", "/oauth/callback", "/auth/callback", "/callback",
    ))


def onboarding_next_matches(label: str, texts: tuple[str, ...] = _ONBOARDING_NEXT_TEXTS) -> str:
    """引导下一步按钮文本匹配（纯函数）：归一化空白后精确/前缀匹配，
    容忍图标与多行（"Continue\n→"、"Continue "）。返回命中的标准文本。"""
    normalized = " ".join(str(label or "").split()).strip(" →›»·|")
    if not normalized or len(normalized) > 40:
        return ""
    if normalized.lower().startswith(("skip to content", "skip navigation", "skip to main")):
        return ""
    for text in sorted(texts, key=len, reverse=True):
        if normalized.lower() == text.lower() or normalized.lower().startswith(text.lower() + " "):
            return text
    return ""


def _onboarding_next_state(page) -> dict:
    """扫描引导页下一步按钮：{found, disabled, text, label, x, y}。"""
    try:
        candidates = page.evaluate(
            """() => {
              const out = [];
              for (const el of document.querySelectorAll('button,[role="button"],a,input[type="submit"]')) {
                const r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) continue;
                const label = ((el.innerText || el.value || el.getAttribute('aria-label') || '')
                  .trim().replace(/\s+/g, ' '));
                if (!label || label.length > 60) continue;
                out.push({label, disabled: !!(el.disabled || el.getAttribute('aria-disabled') === 'true'),
                          x: r.left + r.width / 2, y: r.top + r.height / 2});
              }
              return out;
            }"""
        ) or []
    except Exception:
        candidates = []
    for cand in candidates:
        matched = onboarding_next_matches(str(cand.get("label") or ""))
        if matched:
            return {"found": True, "disabled": bool(cand.get("disabled")),
                    "text": matched, "label": cand.get("label"),
                    "x": cand.get("x"), "y": cand.get("y")}
    return {"found": False, "disabled": False, "text": "", "label": "", "x": None, "y": None}


def _click_onboarding_next(page, log_fn) -> str:
    """选完选项后点 Continue：滚动到底、等按钮启用、多定位 + 坐标兜底。"""
    try:
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    except Exception:
        pass
    state = _onboarding_next_state(page)
    waited = 0
    while state["found"] and state["disabled"] and waited < 5000:
        page.wait_for_timeout(500)
        waited += 500
        state = _onboarding_next_state(page)
    log_fn(
        f"注册引导 Continue 状态: found={state['found']} disabled={state['disabled']} "
        f"label={state['label']!r}"
    )
    if not state["found"] or state["disabled"]:
        return ""
    text = state["text"]
    clicked = (
        _click_button_text(page, (text,))
        or _click_text(page, (text,))
        or _click_exact_text(page, (text,))
    )
    if clicked:
        return clicked
    if state.get("x") is not None and state.get("y") is not None:
        human_click(page, float(state["x"]), float(state["y"]))
        page.wait_for_timeout(1200)
        return text
    return ""


def _onboarding_options(page) -> list[str]:
    """引导页可见可点项文本（选项卡片常是 div/label，不是 button）。"""
    try:
        return page.evaluate(
            """() => {
              const out = [];
              const seen = new Set();
              for (const el of document.querySelectorAll('button,[role="button"],[role="radio"],label,[class*="option" i],[class*="card" i]')) {
                const r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) continue;
                const text = (el.innerText || '').trim().replace(/\s+/g, ' ');
                if (!text || text.length > 80 || seen.has(text)) continue;
                seen.add(text);
                out.push(text);
                if (out.length >= 30) break;
              }
              return out;
            }"""
        ) or []
    except Exception:
        return []


def _check_onboarding_checkboxes(page, log_fn) -> list[str]:
    """勾选 18+/同意类未勾复选框（如 ElevenLabs 资料页年龄确认）。

    不勾 Continue 会被红字拦截反复失败；营销类由纯函数排除。
    """
    try:
        candidates = page.evaluate(
            """() => {
              const els = [...document.querySelectorAll('input[type="checkbox"],[role="checkbox"]')];
              window.__aarCheckboxes = els;
              return els.map((el, index) => {
                const r = el.getBoundingClientRect();
                let label = el.getAttribute('aria-label') || '';
                if (!label && el.id) {
                  const lab = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                  if (lab) label = lab.innerText || '';
                }
                if (!label) {
                  const wrap = el.closest('label');
                  if (wrap) label = wrap.innerText || '';
                }
                if (!label && el.nextElementSibling) label = el.nextElementSibling.innerText || '';
                if (!label && el.parentElement) label = el.parentElement.innerText || '';
                const checked = !!(el.checked || el.getAttribute('aria-checked') === 'true'
                  || el.getAttribute('data-state') === 'checked');
                return {index, label: (label || '').trim().replace(/\s+/g, ' ').slice(0, 200),
                        checked, visible: r.width > 0 && r.height > 0,
                        x: r.left + r.width / 2, y: r.top + r.height / 2};
              });
            }"""
        ) or []
    except Exception:
        return []
    clicked_labels: list[str] = []
    for cand in candidates:
        label = str(cand.get("label") or "")
        if not should_check_onboarding_checkbox(label, bool(cand.get("checked"))):
            continue
        done = False
        if cand.get("visible") and cand.get("x") is not None:
            try:
                human_click(page, float(cand["x"]), float(cand["y"]))
                done = True
            except Exception:
                done = False
        if not done:
            try:
                done = bool(page.evaluate(
                    "(i) => { const el = (window.__aarCheckboxes || [])[i];"
                    " if (!el) return false; el.click(); return true; }",
                    int(cand.get("index") or 0),
                ))
            except Exception:
                done = False
        if done:
            clicked_labels.append(label)
            log_fn(f"注册引导已勾选确认框: {label[:80]}")
            page.wait_for_timeout(600)
    return clicked_labels


def _handle_onboarding(page, log_fn) -> str:
    """引导页：先勾 18+/同意框，计划页只跳过，其余选个人选项再继续。"""
    _check_onboarding_checkboxes(page, log_fn)
    options = _onboarding_options(page)
    nav = {t.lower() for t in _ONBOARDING_NEXT_TEXTS} | {"back", "返回", "sign in", "log in"}
    choices = [
        o for o in options
        if o.lower() not in nav
        and not is_avoid_onboarding_option(o)
        and "skip to content" not in o.lower()
    ]
    log_fn(f"注册引导选项: {' | '.join(choices[:10]) if choices else '(无)'}")
    # 订阅计划页：只点 Skip/免费入口，绝不点 Select plan/Subscribe 进 Stripe 结账
    if is_plan_page_text(" ".join(options)):
        skip = (
            _click_button_text(page, _PLAN_SKIP_TEXTS)
            or _click_exact_text(page, _PLAN_SKIP_TEXTS)
            or _click_text(page, _PLAN_SKIP_TEXTS)
        )
        if skip:
            log_fn(f"注册引导计划页已跳过: {skip}")
            page.wait_for_timeout(1500)
            return skip
        log_fn("注册引导计划页未找到 Skip/免费入口，不点付费选项")
        return ""
    clicked = _click_exact_text(page, _ONBOARDING_PERSONAL_CHOICES) or _click_text(page, _ONBOARDING_PERSONAL_CHOICES)
    if not clicked and choices:
        # 个人关键词没命中：点第一个选项卡片（多为单选必选，不选 Continue 不推进）
        for option in choices:
            clicked = _click_exact_text(page, (option,))
            if clicked:
                break
    if clicked:
        log_fn(f"注册引导已选: {clicked}")
        page.wait_for_timeout(800)
    # 页面含付费/营销选项时先 Skip/Not now，避免 Continue 进入付费流程
    has_avoid = any(is_avoid_onboarding_option(o) for o in options)
    nxt = ""
    if has_avoid:
        nxt = _click_button_text(page, _PLAN_SKIP_TEXTS) \
            or _click_exact_text(page, _PLAN_SKIP_TEXTS)
    if not nxt:
        nxt = _click_onboarding_next(page, log_fn)
    if nxt:
        log_fn(f"注册引导已点: {nxt}")
        page.wait_for_timeout(1500)
        return nxt
    return clicked


def pick_account_row_candidate(candidates: list[dict], email: str) -> dict | None:
    """从含邮箱文本的元素候选里挑账号整行（纯函数）：宽>=200、高 30-160
    的最小面积行；没有整行时退到含邮箱的最小元素。"""
    rows = []
    for cand in candidates or []:
        if str(email or "").lower() not in str(cand.get("text") or "").lower():
            continue
        try:
            w, h = float(cand.get("w") or 0), float(cand.get("h") or 0)
            x, y = float(cand.get("x") or 0), float(cand.get("y") or 0)
        except (TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        rows.append({**cand, "x": x, "y": y, "w": w, "h": h})
    if not rows:
        return None
    whole = [r for r in rows if r["w"] >= 200 and 30 <= r["h"] <= 160]
    pool = whole or rows
    return min(pool, key=lambda r: r["w"] * r["h"])


def account_row_click_point(row: dict, attempt: int) -> tuple[float, float]:
    """账号行点击点轮换（纯函数）：中心 -> 右侧 -> 左侧头像区 -> 中心偏上。"""
    x, y, w, h = row["x"], row["y"], row["w"], row["h"]
    left = x - w / 2
    points = [
        (x, y),
        (left + w * 0.82, y),
        (left + min(36.0, w * 0.12), y),
        (x, y - h * 0.22),
    ]
    return points[attempt % len(points)]


def _select_google_account(browser: GoogleProfileBrowser, email: str, log_fn) -> bool:
    """Google 账号选择器里点目标邮箱整行；没有选择器返回 False。

    CDP 下点邮箱文本子元素常不触发整行（ElevenLabs 选择器卡住实测）：
    先 evaluate 扫描含邮箱的可点击祖先/整行取坐标 human_click，
    重试时轮换点击点（中心/右侧/头像区）；仍失败打印可点击元素摘要。
    """
    page = browser.active_page()
    if "accounts.google.com" not in (page.url or ""):
        return False
    attempt = int(getattr(page, "_chooser_attempts", 0) or 0)
    try:
        page._chooser_attempts = attempt + 1
    except Exception:
        pass
    scan = {}
    try:
        scan = page.evaluate(
            """(email) => {
              const rows = [], clickables = [];
              const seen = new Set();
              const push = (el) => {
                const r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) return;
                const key = [Math.round(r.left), Math.round(r.top),
                             Math.round(r.width), Math.round(r.height)].join(',');
                if (seen.has(key)) return;
                seen.add(key);
                rows.push({text: (el.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 160),
                           x: r.left + r.width / 2, y: r.top + r.height / 2,
                           w: r.width, h: r.height});
              };
              for (const el of document.querySelectorAll(
                  '[data-email],[data-identifier]')) {
                if ((el.getAttribute('data-email') || el.getAttribute('data-identifier') || '')
                    .toLowerCase() === email.toLowerCase()) push(el);
              }
              for (const el of document.querySelectorAll('div,span,li,a,button')) {
                if (!(el.innerText || '').toLowerCase().includes(email.toLowerCase())) continue;
                let node = el;
                for (let i = 0; i < 6 && node; i++) {
                  push(node);
                  node = node.parentElement;
                }
              }
              for (const el of document.querySelectorAll(
                  'a,button,[role="button"],[role="link"],[role="listitem"],li,[tabindex]')) {
                const r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) continue;
                const label = (el.innerText || el.getAttribute('aria-label') || '')
                  .trim().replace(/\\s+/g, ' ').slice(0, 60);
                if (label) clickables.push(
                  `${label} @(${Math.round(r.left + r.width / 2)},${Math.round(r.top + r.height / 2)}) ${Math.round(r.width)}x${Math.round(r.height)}`);
                if (clickables.length >= 12) break;
              }
              return {rows, clickables};
            }""",
            email,
        ) or {}
    except Exception as exc:
        log_fn(f"Google 账号选择器扫描失败（第 {attempt + 1} 次）: {exc}")
    row = pick_account_row_candidate(scan.get("rows") or [], email)
    if row:
        px, py = account_row_click_point(row, attempt)
        log_fn(
            f"Google 账号选择器点账号行（第 {attempt + 1} 次）: {email} "
            f"行 {row['w']:.0f}x{row['h']:.0f} 点 ({px:.0f},{py:.0f})"
        )
        human_click(page, px, py)
        page.wait_for_timeout(1800)
        if "accountchooser" not in (page.url or "").lower():
            log_fn(f"Google 账号选择器已选 {email}")
            try:
                page._chooser_attempts = 0
            except Exception:
                pass
        else:
            log_fn("Google 账号选择器点击未生效，仍停选择器页，将换点击点重试")
        return True
    # 兜底：旧 locator 点击
    for selector in (f'[data-email="{email}"]', f'[data-identifier="{email}"]'):
        try:
            locator = page.locator(selector).first
            if locator.count() and locator.is_visible():
                locator.click(timeout=3000)
                page.wait_for_timeout(1800)
                log_fn(f"Google 账号选择器已选 {email}（locator 兜底）")
                return True
        except Exception:
            continue
    try:
        locator = page.get_by_text(email, exact=False).first
        if locator.count() and locator.is_visible():
            locator.click(timeout=3000)
            page.wait_for_timeout(1800)
            log_fn(f"Google 账号选择器已选 {email}（文本兜底）")
            return True
    except Exception:
        pass
    log_fn(
        f"Google 账号选择器未找到 {email} 账号行（第 {attempt + 1} 次），"
        f"可点击元素: {' | '.join(scan.get('clickables') or []) or '(无)'}"
    )
    return False


def _safe_wait(page, ms: int) -> bool:
    """页面可能已被站点关闭（弹窗流程）：等待失败不抛错，返回 False 让主循环换页。"""
    try:
        if page.is_closed():
            return False
        page.wait_for_timeout(ms)
        return True
    except Exception:
        return False


def authorize_site(
    email: str,
    password: str,
    config: GoogleProfileConfig,
    *,
    site: str = "freebeat",
    url: str = "",
    log_fn: Callable[[str], None] = print,
) -> dict[str, Any]:
    """用已登录 Google 的 profile 授权登录目标站，提取站点 cookie/token。"""
    preset = SITE_PRESETS.get(str(site or "").strip().lower())
    if preset is None:
        if not url:
            raise ValueError(f"未知站点预置: {site}（可传 url 走通用流程）")
        host = urlparse(url).hostname or ""
        preset = SitePreset(name=str(site or host), url=url, success_host=host, cookie_domains=(host,) if host else ())
    elif url:
        preset = SitePreset(
            name=preset.name, url=url, signin_texts=preset.signin_texts,
            google_texts=preset.google_texts, success_host=preset.success_host,
            cookie_domains=preset.cookie_domains, token_cookie_names=preset.token_cookie_names,
        )

    trace: list[str] = []
    with GoogleProfileBrowser(email, config, log_fn=log_fn) as browser:
        # 1) 确保 Google 会话在 profile 里（没有就先登录）
        login = _login_google_in_browser(browser, email, password, config, log_fn=log_fn)
        trace.extend(login.trace)
        if not login.ok:
            return {
                "ok": False, "state": login.state, "site": preset.name, "email": email,
                "message": f"Google 登录未完成，无法授权 {preset.name}: {login.message}",
                "screenshot": login.screenshot, "trace": trace,
            }

        # 2) 打开站点，走 Sign in -> Google -> 选账号 -> 同意
        try:
            browser.goto(preset.url)
        except Exception as exc:
            # ERR_EMPTY_RESPONSE 多为站点 Cloudflare Bot Fight 直接断连接
            blocked = any(m in str(exc) for m in ("ERR_EMPTY_RESPONSE", "ERR_CONNECTION_CLOSED"))
            return {
                "ok": False,
                "state": "challenge_required" if blocked else "navigation_failed",
                "site": preset.name, "email": email,
                "message": (
                    f"打开 {preset.url} 被站点断开连接（疑似 Cloudflare 风控）；"
                    "换账号代理或配置 google_cf_hook 挂载已有过验证代码后重试"
                    if blocked else f"打开 {preset.url} 失败: {exc}"
                ),
                "screenshot": browser.screenshot("site-nav-failed"), "trace": trace,
            }

        deadline = time.time() + config.login_timeout_seconds
        clicked_signin = False
        clicked_google = False
        went_through_google = False
        signin_attempts = 0
        signin_clicked_at = 0.0
        google_clicked_at = 0.0
        last_progress = time.time()
        last_state = ""
        last_host = ""
        token_wait_since = 0.0
        onboarding_rounds = 0
        turnstile_clicks = 0
        callback_since = 0.0
        callback_error_retries = 0
        onboarding_stall = 0
        returned_from_checkout = False
        stored_token_checked = ""
        stale_session = False
        stale_relogin_attempts = 0
        promo_dismissals = 0
        chooser_attempts = 0
        last_chooser_attempt = 0.0
        vercel_since = 0.0
        vercel_last_log = 0.0
        while time.time() < deadline:
            page = browser.active_page()
            if page.is_closed():
                time.sleep(1)
                continue
            current_url = page.url or ""
            text = _page_text(page)
            title = ""
            try:
                title = page.title()
            except Exception:
                pass

            # Vercel Security Checkpoint（任何站点，Freebeat /callback 实测）：
            # 无可点 widget，耐心等自动验证跳转；callback 一次性，等待期间
            # 绝不刷新/乱点。等满仍失败按 challenge_required 返回，触发
            # 代理轮换后整轮重跑授权拿新 callback，不刷新旧 callback。
            if is_vercel_checkpoint(current_url, title, text):
                now = time.time()
                code = vercel_checkpoint_code(text)
                if not vercel_since:
                    vercel_since = now
                    vercel_last_log = now
                    trace.append("vercel_checkpoint")
                    # 等待预算不被授权总超时吃掉
                    deadline = max(deadline, now + VERCEL_CHECKPOINT_WAIT_SECONDS + 10)
                    log_fn(
                        f"{preset.name} 命中 Vercel Security Checkpoint"
                        f"{f'（Code {code}）' if code else ''}，"
                        f"耐心等待自动验证最多 {VERCEL_CHECKPOINT_WAIT_SECONDS}s"
                        "（不刷新、不点击，callback 一次性）"
                    )
                if vercel_checkpoint_action(
                    vercel_since, now, VERCEL_CHECKPOINT_WAIT_SECONDS
                ) == "give_up":
                    shot = browser.screenshot("vercel-checkpoint")
                    _write_profile_meta(browser.profile_dir, {
                        "email": email,
                        f"site_{preset.name}_state": "challenge_required",
                        f"site_{preset.name}_checked_at": utcnow_iso(),
                    })
                    log_fn(
                        f"{preset.name} vercel_checkpoint 等待 "
                        f"{VERCEL_CHECKPOINT_WAIT_SECONDS}s 仍未通过"
                        f"{f'（Code {code}）' if code else ''}，"
                        "按 challenge_required 返回，换代理后整轮重试授权"
                    )
                    return {
                        "ok": False, "state": "challenge_required",
                        "site": preset.name, "email": email,
                        "message": (
                            f"{preset.name} 命中 Vercel Security Checkpoint"
                            f"{f'（Code {code}）' if code else ''}，等待自动验证未通过；"
                            "换代理 IP 后整轮重试授权（重新 Continue with Google "
                            "拿新 callback，不刷新旧 callback，profile 会话已保留）"
                        ),
                        "screenshot": shot, "trace": trace,
                        "cookies": browser.cookies(preset.cookie_domains),
                        "cookie_header": browser.cookie_header(preset.cookie_domains),
                        "final_url": current_url,
                    }
                if now - vercel_last_log >= 15:
                    vercel_last_log = now
                    log_fn(
                        f"{preset.name} vercel_checkpoint 等待中 "
                        f"({int(now - vercel_since)}/{VERCEL_CHECKPOINT_WAIT_SECONDS}s)"
                    )
                last_progress = now
                _safe_wait(page, 2000)
                continue
            if vercel_since:
                log_fn(f"{preset.name} Vercel Security Checkpoint 已通过，继续授权")
                trace.append("vercel_checkpoint_passed")
                vercel_since = 0.0
                last_progress = time.time()

            if is_cloudflare_challenge(current_url, title, text):
                trace.append("cloudflare_challenge")
                if not _handle_cloudflare(browser, config, log_fn):
                    shot = browser.screenshot("cloudflare")
                    _write_profile_meta(browser.profile_dir, {
                        "email": email,
                        f"site_{preset.name}_state": "challenge_required",
                        f"site_{preset.name}_checked_at": utcnow_iso(),
                    })
                    return {
                        "ok": False, "state": "challenge_required", "site": preset.name,
                        "email": email,
                        "message": (
                            f"{preset.name} 命中 Cloudflare 验证且未自愈；"
                            "可配置 google_cf_hook 挂载已有过验证代码后重试"
                        ),
                        "screenshot": shot, "trace": trace,
                        "cookies": browser.cookies(preset.cookie_domains),
                        "cookie_header": browser.cookie_header(preset.cookie_domains),
                        "final_url": current_url,
                    }
                continue

            host = urlparse(current_url).hostname or ""
            # 误入 Stripe 结账（计划页误点）：立即回站点，会话已确立按已授权收尾
            if host == "checkout.stripe.com":
                trace.append("stripe_checkout_return")
                log_fn(f"{preset.name} 误入 Stripe 结账页，立即返回站点")
                returned_from_checkout = True
                try:
                    browser.goto(preset.url)
                except Exception:
                    try:
                        page.evaluate("history.back()")
                    except Exception:
                        pass
                last_progress = time.time()
                _safe_wait(page, 2000)
                continue
            if host and host != last_host:
                trace.append(f"host:{host}")
                log_fn(f"{preset.name} 授权跳转: {host}")
                last_host = host
                last_progress = time.time()
            on_google = host.startswith("accounts.google.")
            if on_google:
                went_through_google = True
            on_site = bool(preset.success_host) and (
                host == preset.success_host or host.endswith("." + preset.success_host)
            )

            if on_google:
                # 只在真选择器页点账号；同意/继续页优先点 Continue/Allow，
                # 否则点顶部账号 chip 会在选择器与同意页之间死循环。
                # 仍停选择器页说明没选上：间隔重试整行点击（换点击点），
                # 不因 trace 已有 google_account_selected 就跳过。
                if is_account_chooser(current_url, text):
                    if chooser_attempts < 10 and time.time() - last_chooser_attempt >= 3:
                        chooser_attempts += 1
                        last_chooser_attempt = time.time()
                        if _select_google_account(browser, email, log_fn):
                            trace.append("google_account_selected")
                            last_progress = time.time()
                            continue
                    elif chooser_attempts >= 10 and "google_chooser_gave_up" not in trace:
                        trace.append("google_chooser_gave_up")
                        log_fn("Google 账号选择器多次点击未生效，转其他推进方式")
                    else:
                        _safe_wait(page, 1200)
                        continue
                state = classify_google_page(current_url, text, email)
                if state != last_state:
                    trace.append(f"google:{state}")
                    last_state = state
                if state in {"two_factor_required", "phone_verification_required", "captcha_required"}:
                    return {
                        "ok": False, "state": state, "site": preset.name, "email": email,
                        "message": f"授权 {preset.name} 时 Google 要求额外验证（{state}），后续再接",
                        "screenshot": browser.screenshot(state), "trace": trace,
                    }
                # 账号在选择器里是 Signed out：选完会要求输密码，授权流程内直接补登
                if state == "password" or page.locator('input[type="password"]:visible').count():
                    if not password:
                        log_fn("Google 要求输密码但账号未保存密码，无法补登")
                    elif _type_into(page, 'input[type="password"]:visible', password):
                        trace.append("google_password_entered")
                        log_fn("Google 要求输密码（账号已登出），已填入并继续")
                        if not _click_text(page, ("Next", "下一步")):
                            page.keyboard.press("Enter")
                        last_progress = time.time()
                        _safe_wait(page, 2200)
                        continue
                    elif password and "google_password_fill_failed" not in trace:
                        trace.append("google_password_fill_failed")
                        log_fn("Google 密码框填入失败，继续重试")
                if state == "identifier" or page.locator('#identifierId').count():
                    if _type_into(page, '#identifierId, input[name="identifier"], input[type="email"]', email):
                        trace.append("google_identifier_entered")
                        if not _click_text(page, ("Next", "下一步")):
                            page.keyboard.press("Enter")
                        last_progress = time.time()
                        _safe_wait(page, 1800)
                        continue
                clicked = (
                    _click_button_text(page, ("Continue", "继续", "Allow", "允许"))
                    or _click_exact_text(page, ("Continue", "继续", "Allow", "允许"))
                    or _click_text(page, ("Continue", "继续", "Allow", "允许"))
                    or _click_text(page, _SKIP_TEXTS)
                    or _click_text(page, _AGREE_TEXTS)
                )
                if not clicked and "google_consent_stall_logged" not in trace:
                    trace.append("google_consent_stall_logged")
                    try:
                        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    except Exception:
                        pass
                    log_fn(f"Google 页无可点按钮，页面文本: {text[:300]!r}")
                if clicked:
                    trace.append(f"google_click:{clicked}")
                    log_fn(f"Google 页已点: {clicked}")
                    last_progress = time.time()
                    continue
                # 非选择器页又没有可点按钮时，兜底点一次账号（某些变体页）
                if "google_account_selected" not in trace and _select_google_account(browser, email, log_fn):
                    trace.append("google_account_selected")
                    last_progress = time.time()
                    continue
                _safe_wait(page, 1200)
                continue

            # 促销/offer 弹窗（Freebeat Submit 后 /callback 40% OFF 实测）：
            # 通用关右上角 X，绝不点 Claim；关闭后下一轮按会话确立收尾。
            if is_promo_offer_text(text) and promo_dismissals < 5:
                promo_dismissals += 1
                trace.append("promo_popup_dismiss")
                log_fn(f"{preset.name} 出现促销弹窗，关闭之（第 {promo_dismissals} 次）")
                if not _dismiss_promo_popup(page, log_fn):
                    # 找不到关闭 X 时促销文案多半是页面横幅/价格区而非弹窗，
                    # 继续循环关闭只会烧掉授权轮次：直接转入站点会话判定。
                    promo_dismissals = 5
                    trace.append("promo_popup_no_close")
                    log_fn(
                        f"{preset.name} 促销文案无关闭入口，按页面内容处理，"
                        f"文本: {text[:200]!r}"
                    )
                last_progress = time.time()
                continue

            if on_site:
                if "on_site" not in trace:
                    trace.append("on_site")
                    log_fn(f"{preset.name} 页面已打开: {current_url[:80]}")
                # 已回到站点：有 token cookie 或页面不再有 Sign in 入口即视为登录
                cookies = browser.cookies(preset.cookie_domains)
                token = ""
                for cookie in cookies:
                    if str(cookie.get("name") or "") in preset.token_cookie_names and cookie.get("value"):
                        token = str(cookie["value"])
                        break
                if not token:
                    token = _token_from_web_storage(page, preset.token_cookie_names)
                firebase = _firebase_session_from_page(page)
                if firebase.get("access_token"):
                    token = str(firebase["access_token"])
                session_established = bool(token or firebase.get("access_token"))
                # 已存 token 先验证再采信：401（被踢/失效）时清站点存储，
                # 重新走 Sign in -> Google 授权拿新 token，而不是把失效
                # token 当授权成功同步下游（2027-01-02 实测 findCredits 401
                # 仍报 succeeded）。
                if (
                    preset.name == "freebeat" and token
                    and token != stored_token_checked
                ):
                    stored_token_checked = token
                    status = _freebeat_stored_token_status(page, token)
                    if status == 401 and stale_relogin_attempts >= 1 and went_through_google:
                        trace.append("token_401_after_relogin")
                        log_fn(f"{preset.name} 重新授权后 token 仍 401，判定授权失败")
                        return {
                            "ok": False, "state": "token_invalid",
                            "site": preset.name, "email": email,
                            "message": f"{preset.name} 重新授权登录后 token 仍返回 401（已失效/被踢）",
                            "screenshot": browser.screenshot("token-401"),
                            "cookies": cookies,
                            "cookie_header": browser.cookie_header(preset.cookie_domains),
                            "final_url": current_url, "trace": trace,
                        }
                    if status == 401:
                        stale_session = True
                        stale_relogin_attempts += 1
                        went_through_google = False
                        trace.append("stored_token_401_relogin")
                        log_fn(
                            f"{preset.name} 已存 token 验证 401（已失效/被踢），"
                            "清站点存储后重新执行授权登录"
                        )
                        _clear_site_web_storage(page)
                        cleared = browser.clear_site_cookies(preset.cookie_domains)
                        log_fn(f"{preset.name} 已清除站点 cookie {cleared} 个（含 httpOnly authToken）")
                        clicked_signin = False
                        clicked_google = False
                        signin_attempts = 0
                        turnstile_clicks = 0
                        deadline = max(deadline, time.time() + 180)
                        last_progress = time.time()
                        browser.goto(preset.url)
                        continue
                    if status:
                        trace.append(f"stored_token_status_{status}")
                if stale_session and not went_through_google:
                    token = ""
                    firebase = {}
                    session_established = False
                has_signin = any(t.lower() in text.lower() for t in ("sign in", "log in", "登录"))
                # 会话已确立且已在功能页/计划页/非引导页：立即成功收尾关闭，
                # 不把导航当引导选项点到超时（ElevenLabs /app/home 实测）。
                if session_established and (
                    promo_dismissals >= 5
                    or promo_dismissals > 0 and not is_promo_offer_text(text)
                    or not is_auth_callback_url(current_url) and (
                        is_functional_app_page(current_url, text)
                        or (is_plan_page_text(text) and not is_onboarding_url(current_url))
                        or (onboarding_rounds > 0 and not is_onboarding_url(current_url))
                        or returned_from_checkout
                    )
                ):
                    state_name = "onboarding_incomplete" if is_plan_page_text(text) else "authorized"
                    try:
                        user_agent = str(page.evaluate("() => navigator.userAgent") or "")
                    except Exception:
                        user_agent = ""
                    _write_profile_meta(browser.profile_dir, {
                        "email": email,
                        f"site_{preset.name}_state": state_name,
                        f"site_{preset.name}_authorized_at": utcnow_iso(),
                    })
                    log_fn(f"{preset.name} 授权登录成功（会话已确立，立即收尾）: {current_url[:80]}")
                    return {
                        "ok": True, "state": state_name, "site": preset.name, "email": email,
                        "message": f"{preset.name} 已通过 Google 授权登录",
                        "token": token, "firebase": firebase, "user_agent": user_agent,
                        "cookies": cookies,
                        "cookie_header": browser.cookie_header(preset.cookie_domains),
                        "final_url": current_url, "trace": trace,
                    }
                # 内嵌 Turnstile（登录页小组件，非整页 CF）：点复选框通过
                if turnstile_clicks < 3 and _click_turnstile_checkbox(page, log_fn):
                    turnstile_clicks += 1
                    trace.append("turnstile_click")
                    last_progress = time.time()
                    # 点击后轮询等待验证 token 写入/页面跳转，而不是固定
                    # 等 3 秒就重走 Sign in 把已通过的验证状态冲掉。
                    for _ in range(5):
                        _safe_wait(page, 2000)
                        if _turnstile_token_present(page):
                            trace.append("turnstile_solved")
                            log_fn(f"{preset.name} Turnstile 验证已通过（token 已写入）")
                            break
                        if _google_signin_button_present(page):
                            trace.append("turnstile_google_ready")
                            log_fn(f"{preset.name} Turnstile 后 Google 按钮已出现")
                            break
                        if (page.url or "") != current_url:
                            break
                    continue
                # 注册引导：选个人选项后点 Continue，直到功能页。已有会话
                # 直接落 /app/onboarding（未走 Google 跳转）同样要处理。
                if is_onboarding_page(current_url, text) and (went_through_google or token or not has_signin):
                    if onboarding_rounds < 20 and onboarding_stall < 3:
                        onboarding_rounds += 1
                        trace.append(f"onboarding:{onboarding_rounds}")
                        if _handle_onboarding(page, log_fn):
                            onboarding_stall = 0
                            last_progress = time.time()
                        else:
                            onboarding_stall += 1
                            _safe_wait(page, 1500)
                        continue
                    # 轮次用完仍在引导页：会话已建立，保留 profile 与账号，
                    # 明确报 onboarding_incomplete，不假装全部完成。
                    _write_profile_meta(browser.profile_dir, {
                        "email": email,
                        f"site_{preset.name}_state": "onboarding_incomplete",
                        f"site_{preset.name}_authorized_at": utcnow_iso(),
                    })
                    log_fn(f"{preset.name} 已授权但引导未完成，profile 会话已保留: {current_url}")
                    return {
                        "ok": True, "state": "onboarding_incomplete", "site": preset.name,
                        "email": email,
                        "message": f"{preset.name} 已授权登录，注册引导未完成（profile 会话已保留，可重试授权继续引导）",
                        "token": token, "firebase": firebase,
                        "cookies": cookies,
                        "cookie_header": browser.cookie_header(preset.cookie_domains),
                        "final_url": current_url, "trace": trace,
                    }
                # SSO 回调页（higgsfield /auth/sso-callback）：登录未完成，
                # 先持续处理内嵌 CF，跳转功能页后才算成功；久滞回调页
                # 按 challenge_required 返回，触发自动换代理重试。
                if is_auth_callback_url(current_url):
                    # 回调页若已写入站点 token/Firebase 会话，授权实际已
                    # 完成：直接收尾，不要再等验证/跳转到 90 秒判失败
                    # （2026-12-31 pre35 多个任务卡在 SSO 回调页超时）。
                    if session_established:
                        _write_profile_meta(browser.profile_dir, {
                            "email": email,
                            f"site_{preset.name}_state": "authorized",
                            f"site_{preset.name}_authorized_at": utcnow_iso(),
                        })
                        trace.append("auth_callback_session")
                        log_fn(f"{preset.name} 回调页已确立会话，授权登录成功")
                        return {
                            "ok": True, "state": "authorized", "site": preset.name,
                            "email": email,
                            "message": f"{preset.name} 已通过 Google 授权登录",
                            "token": token, "firebase": firebase,
                            "cookies": cookies,
                            "cookie_header": browser.cookie_header(preset.cookie_domains),
                            "final_url": current_url, "trace": trace,
                        }
                    # 回调页明确报错（Unable to complete the request +
                    # Sign in with Google 按钮）：后端已拒绝换 token，
                    # 干等 90 秒只会超时，点按钮重新走授权（最多 2 次），
                    # 并给重试留足时间预算。
                    if is_callback_error_text(text) and callback_error_retries < 2:
                        clicked = (
                            _click_button_text(page, ("Sign in with Google", "Continue with Google"))
                            or _click_text(page, ("Sign in with Google", "Continue with Google"))
                        )
                        if clicked:
                            callback_error_retries += 1
                            callback_since = 0.0
                            # 点完落回站点登录弹窗（Continue with Google），
                            # 必须重置状态让主循环再点 Google 入口；否则
                            # clicked_google/went_through_google 残留会让
                            # 弹窗干等到超时（2026-12-31 新 IP 实测）。
                            clicked_google = False
                            went_through_google = False
                            clicked_signin = True
                            signin_clicked_at = time.time()
                            turnstile_clicks = 0
                            token_wait_since = 0.0
                            deadline = max(deadline, time.time() + 150)
                            trace.append("callback_error_retry")
                            log_fn(
                                f"{preset.name} 回调页报错（Unable to complete the request），"
                                f"已点 {clicked} 重试授权（第 {callback_error_retries} 次）"
                            )
                            last_progress = time.time()
                            _safe_wait(page, 2500)
                            continue
                    if not callback_since:
                        callback_since = time.time()
                        trace.append("auth_callback")
                        log_fn(f"{preset.name} 已回 SSO 回调页，等待 CF 验证/跳转: {current_url[:90]}")
                    snap = _challenge_snapshot(page)
                    found = identify_challenge_frames(
                        snap.get("iframes") or [], snap.get("turnstileKey") or "")
                    if found:
                        if not _handle_cloudflare(browser, config, log_fn, embedded=True):
                            _write_profile_meta(browser.profile_dir, {
                                "email": email,
                                f"site_{preset.name}_state": "challenge_required",
                                f"site_{preset.name}_checked_at": utcnow_iso(),
                            })
                            return {
                                "ok": False, "state": "challenge_required",
                                "site": preset.name, "email": email,
                                "message": f"{preset.name} SSO 回调页 CF 验证未通过（profile 会话已保留）",
                                "screenshot": browser.screenshot("callback-cloudflare"),
                                "cookies": cookies,
                                "cookie_header": browser.cookie_header(preset.cookie_domains),
                                "final_url": current_url, "trace": trace,
                            }
                        last_progress = time.time()
                        continue
                    if time.time() - callback_since > 90:
                        _write_profile_meta(browser.profile_dir, {
                            "email": email,
                            f"site_{preset.name}_state": "challenge_required",
                            f"site_{preset.name}_checked_at": utcnow_iso(),
                        })
                        return {
                            "ok": False, "state": "challenge_required",
                            "site": preset.name, "email": email,
                            "message": f"{preset.name} 停在 SSO 回调页未完成验证/跳转（profile 会话已保留）",
                            "screenshot": browser.screenshot("callback-stall"),
                            "cookies": cookies,
                            "cookie_header": browser.cookie_header(preset.cookie_domains),
                            "final_url": current_url, "trace": trace,
                        }
                    _safe_wait(page, 1500)
                    continue
                callback_since = 0.0
                # 站点报 Unable to sign in（多为 Google 账号 Signed out 需补登
                # 或弹窗流程中断）：重置状态重新走 Google 登录，不等 token。
                if "unable to sign in" in text.lower() and "unable_signin_retry" not in trace:
                    trace.append("unable_signin_retry")
                    log_fn(f"{preset.name} 提示 Unable to sign in，重新走 Google 登录（补登密码）")
                    went_through_google = False
                    clicked_google = False
                    clicked_signin = True
                    signin_clicked_at = time.time()
                    token_wait_since = 0.0
                    last_progress = time.time()
                    continue
                # 回到站点但 token cookie 可能异步写入：先等最多 30 秒拿 token，
                # 避免无 token 就报成功（下游同步 Freebeat2API 需要 access_token）。
                if not token and went_through_google and not has_signin:
                    if not token_wait_since:
                        token_wait_since = time.time()
                        trace.append("wait_token")
                        log_fn(f"{preset.name} 已回站点，等待 token 写入…")
                    if time.time() - token_wait_since < 30:
                        _safe_wait(page, 1500)
                        continue
                if token or (went_through_google and not has_signin) or (
                    returned_from_checkout and not has_signin
                ) or (is_functional_app_page(current_url, text) and not has_signin and onboarding_rounds > 0):
                    try:
                        user_agent = str(page.evaluate("() => navigator.userAgent") or "")
                    except Exception:
                        user_agent = ""
                    cookie_header = browser.cookie_header(preset.cookie_domains)
                    _write_profile_meta(browser.profile_dir, {
                        "email": email,
                        f"site_{preset.name}_state": "authorized",
                        f"site_{preset.name}_authorized_at": utcnow_iso(),
                    })
                    still_onboarding = is_onboarding_page(current_url, text) and not is_auth_callback_url(current_url)
                    if still_onboarding:
                        log_fn(f"{preset.name} 已授权但仍停在注册引导页: {current_url}")
                    log_fn(f"{preset.name} 授权登录成功: {email}（token {'有' if token else '无，靠 cookie 会话'}）")
                    return {
                        "ok": True, "state": "authorized", "site": preset.name, "email": email,
                        "message": f"{preset.name} 已通过 Google 授权登录" + ("（仍停在注册引导页）" if still_onboarding else ""),
                        "token": token,
                        "firebase": firebase,
                        "user_agent": user_agent,
                        "cookies": cookies,
                        "cookie_header": cookie_header,
                        "final_url": current_url,
                        "trace": trace,
                    }
                if not clicked_signin and signin_attempts < 4:
                    clicked = (
                        _click_button_text(page, preset.signin_texts)
                        or _click_exact_text(page, preset.signin_texts)
                        or _click_text(page, preset.signin_texts)
                    )
                    if clicked:
                        clicked_signin = True
                        signin_attempts += 1
                        signin_clicked_at = time.time()
                        last_progress = time.time()
                        trace.append(f"signin:{clicked}")
                        log_fn(f"{preset.name} 已点登录入口: {clicked}")
                        continue
                if not clicked_google:
                    clicked = (
                        _click_button_text(page, preset.google_texts)
                        or _click_exact_text(page, preset.google_texts)
                        # 登录弹窗里的 Google 入口可能是 div/a 而非 button，
                        # 精确文本也可能带图标空白：用短文本包含再兜底一次
                        # （排除裸 "Google"，避免误点页脚外链）。
                        or _click_text(page, tuple(
                            t for t in preset.google_texts if t.lower() != "google"
                        ))
                    )
                    if clicked:
                        clicked_google = True
                        google_clicked_at = time.time()
                        last_progress = time.time()
                        trace.append(f"google_button:{clicked}")
                        log_fn(f"{preset.name} 已点 Google 登录: {clicked}")
                        _safe_wait(page, 2000)
                        continue
                    # 点了 Sign in 却没出现 Google 按钮（误点/弹窗未开）：重置重试
                    if clicked_signin and time.time() - signin_clicked_at > 12:
                        clicked_signin = False
                        trace.append("signin_retry")
                        log_fn(f"{preset.name} 未找到 Google 按钮，页面 {current_url[:80]} 文本: {text[:240]!r}")
                # 点了 Google 却仍停在站点登录页（弹窗被拦/点击未生效）：重置重试
                if clicked_google and not went_through_google and time.time() - google_clicked_at > 15:
                    clicked_google = False
                    clicked_signin = True
                    signin_clicked_at = time.time()
                    trace.append("google_retry")
                    log_fn(f"{preset.name} 点 Google 后仍在登录页，重试")
                # cookie 同意弹窗可能挡住登录按钮
                _click_button_text(page, ("Accept all cookies", "Accept all", "Accept", "同意全部", "接受全部"))
                if time.time() - last_progress > 30 and "site_stall_reloaded" not in trace and not is_auth_callback_url(current_url) and not is_functional_app_page(current_url, text):
                    trace.append("site_stall_reloaded")
                    log_fn(f"{preset.name} 页面无进展，刷新重试。文本: {text[:240]!r}")
                    try:
                        page.reload(wait_until="domcontentloaded", timeout=30000)
                    except Exception:
                        pass
                    last_progress = time.time()
                    continue
                if time.time() - last_progress > 75:
                    break
                _safe_wait(page, 1500)
                continue

            # 未知域名（站点 auth 中转域等）：也尝试继续/同意/选账号，并受无进展超时约束
            clicked = (
                _click_text(page, ("Continue", "继续", "Allow", "允许"))
                or _click_text(page, _AGREE_TEXTS)
            )
            if clicked:
                trace.append(f"unknown_host_click:{clicked}")
                log_fn(f"中转页 {host} 已点: {clicked}")
                last_progress = time.time()
                continue
            if is_account_chooser(current_url, text) and _select_google_account(browser, email, log_fn):
                trace.append("google_account_selected")
                last_progress = time.time()
                continue
            if time.time() - last_progress > 75:
                break
            _safe_wait(page, 1200)

        shot = browser.screenshot("authorize-timeout")
        log_fn(f"{preset.name} 授权超时，最终页面: {last_host}，trace: {' > '.join(trace)}，截图: {shot}")
        return {
            "ok": False, "state": "timeout", "site": preset.name, "email": email,
            "message": f"{preset.name} 授权流程超时（最终域名 {last_host or '未知'}，trace: {' > '.join(trace)}）",
            "screenshot": shot, "trace": trace,
        }

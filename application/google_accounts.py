"""Google 授权邮箱应用服务：取号/导入入库、登录、保活、站点授权。

账号以 platform="google" 存入现有 accounts 表（邮箱+密码），profile 目录
与状态记在 overview 的 google_* 字段；授权 freebeat 成功后把站点账号以
platform="freebeat" 入库并走现有保活/同步链路。
"""
from __future__ import annotations

from typing import Any, Callable

from sqlmodel import Session, select

from application.accounts import AccountsService
from core.db import AccountModel, engine
from core.google_profile import (
    GoogleProfileConfig,
    TkvipClient,
    authorize_site,
    keepalive_google,
    login_google,
    parse_account_lines,
    profile_dir_for,
    profile_key,
    read_profile_meta,
    utcnow_iso,
)
from core.ele2api_sync import sync_account_to_ele2api
from core.proxy_display import proxy_display_from_overview
from domain.accounts import AccountCreateCommand, AccountUpdateCommand

GOOGLE_PLATFORM = "google"

# Google 注册/取号登录成功后自动授权的站点（串行顺序）与开关默认值：
# 三站自动授权默认开；自动同步下游 Freebeat/ElevenLabs 默认开，
# Higgsfield 暂未接下游同步，默认关。
AUTO_AUTHORIZE_SITES = (
    # (site, 展示名, 自动授权默认, 自动同步默认, 下游名)
    ("freebeat", "Freebeat", True, True, "freebeat2api"),
    ("elevenlabs", "ElevenLabs", True, True, "ele2api"),
    ("higgsfield", "Higgsfield", True, False, "higg2api"),
)


class GoogleAccountsService:
    def __init__(self, accounts: AccountsService | None = None):
        self.accounts = accounts or AccountsService()

    # -- 基础 ---------------------------------------------------------------
    def _config(self, overrides: dict[str, Any] | None = None) -> GoogleProfileConfig:
        return GoogleProfileConfig.from_store(overrides)

    @staticmethod
    def _switch_enabled(key: str, default: bool, overrides: dict[str, Any] | None = None) -> bool:
        """自动授权/自动同步开关：overrides > config_store > 默认值。"""
        value: Any = (overrides or {}).get(key)
        if value in (None, ""):
            try:
                from core.config_store import config_store

                value = config_store.get(key, "")
            except Exception:
                value = ""
        if value in (None, ""):
            return default
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}

    def _find(self, email: str, platform: str = GOOGLE_PLATFORM) -> AccountModel | None:
        with Session(engine) as session:
            return session.exec(
                select(AccountModel)
                .where(AccountModel.platform == platform)
                .where(AccountModel.email == email)
                .order_by(AccountModel.updated_at.desc(), AccountModel.id.desc())
            ).first()

    def _get_model(self, account_id: int) -> AccountModel:
        with Session(engine) as session:
            model = session.get(AccountModel, int(account_id))
            if not model or model.platform != GOOGLE_PLATFORM:
                raise ValueError("Google 账号不存在")
            session.expunge(model)
            return model

    def upsert_google_account(
        self,
        email: str,
        password: str,
        *,
        source: str,
        order_sn: str = "",
        extra: str = "",
        config: GoogleProfileConfig | None = None,
    ) -> dict[str, Any]:
        config = config or self._config()
        overview = {
            "google_source": source,
            "google_order_sn": order_sn,
            "google_card_extra": extra,
            "google_profile_dir": str(profile_dir_for(email, config)),
            "google_state": "acquired",
            "google_acquired_at": utcnow_iso(),
        }
        existing = self._find(email)
        if existing and existing.id:
            account = self.accounts.update_account(
                int(existing.id),
                AccountUpdateCommand(password=password, overview=overview),
            )
        else:
            account = self.accounts.create_account(
                AccountCreateCommand(
                    platform=GOOGLE_PLATFORM,
                    email=email,
                    password=password,
                    lifecycle_status="registered",
                    overview=overview,
                )
            )
        return self._public(account)

    @staticmethod
    def _public(account: dict[str, Any] | None) -> dict[str, Any]:
        data = dict(account or {})
        data.pop("password", None)
        data.pop("primary_token", None)
        data.pop("credentials", None)
        overview = dict(data.get("overview") or {})
        overview["proxy_display"] = proxy_display_from_overview(overview)
        if overview.pop("google_proxy_url", ""):
            overview["google_proxy_set"] = True
        overview.pop("proxy_url", None)
        data["overview"] = overview
        return data

    def _config_for_account(
        self, model: AccountModel, overrides: dict[str, Any] | None = None,
        *, log_fn: Callable[[str], None] = print,
    ) -> GoogleProfileConfig:
        """浏览器代理解析（默认走代理）：显式配置 > 账号已绑定的粘性代理 >
        项目代理池新分配并绑定到账号（登录/保活/授权同 IP，避免 Google
        因 IP 漂移触发验证）；代理池为空才直连。tkvip 取号接口本身直连，
        与 vid2api 口径一致，不走代理。"""
        config = self._config(overrides)
        overview: dict[str, Any] = {}
        if model.id:
            try:
                overview = dict(self.accounts.get_account(int(model.id)).get("overview") or {})
            except Exception:
                overview = {}
        sticky = str(overview.get("google_proxy_url") or "").strip()
        if config.proxy:
            # 首次使用的显式代理（如注册任务代理池分配的）也绑定为粘性代理，
            # 保证后续保活/授权与首次登录同 IP。
            if not sticky and model.id:
                self._save_overview(int(model.id), {"google_proxy_url": config.proxy})
            return config
        if not config.use_proxy_pool:
            return config
        if sticky:
            config.proxy = sticky
            return config
        try:
            from core.proxy_pool import proxy_pool

            pooled = str(proxy_pool.get_next() or "").strip()
        except Exception as exc:
            log_fn(f"Google 代理池取代理失败，本次直连: {exc}")
            pooled = ""
        if pooled:
            config.proxy = pooled
            if model.id:
                self._save_overview(int(model.id), {"google_proxy_url": pooled})
            log_fn(f"Google 账号 {model.email} 已绑定代理池代理（粘性复用）")
        return config

    @staticmethod
    def _report_proxy(config: GoogleProfileConfig, ok: bool) -> None:
        if not config.proxy:
            return
        try:
            from core.proxy_pool import proxy_pool

            (proxy_pool.report_success if ok else proxy_pool.report_fail)(config.proxy)
        except Exception:
            pass

    # -- 代理轮换 -------------------------------------------------------------
    def _current_proxy(self, account_id: int) -> str:
        try:
            overview = dict(self.accounts.get_account(int(account_id)).get("overview") or {})
        except Exception:
            overview = {}
        return str(overview.get("google_proxy_url") or "").strip()

    def _rotate_proxy(self, account_id: int, *, log_fn: Callable[[str], None] = print) -> tuple[str, str]:
        """换一个新出口 IP 并绑定为粘性代理，返回 (新代理, 来源)。

        CF 验证器反复失败（含人工点击）通常是出口 IP 被限制，换 IP 是
        正解。优先动态 provider，其次静态代理池抽取并排除当前代理；
        池里只有一个/抽到的都是当前代理时明确报错，不假装已切换。
        """
        model = self._get_model(account_id)
        current = self._current_proxy(account_id)
        new_proxy, source = "", ""
        try:
            from core.proxy_providers import get_dynamic_proxy

            dynamic = str(get_dynamic_proxy() or "").strip()
        except Exception as exc:
            log_fn(f"动态代理 provider 取代理失败，改走静态代理池: {exc}")
            dynamic = ""
        if dynamic and dynamic != current:
            new_proxy, source = dynamic, "动态代理 provider"
        else:
            from core.proxy_pool import proxy_pool

            # 排除当前代理后按负载均衡选最少使用的一个
            candidate = str(proxy_pool.get_next(exclude={current}) or "").strip()
            if candidate and candidate != current:
                new_proxy, source = candidate, "静态代理池"
        if not new_proxy:
            raise ValueError(
                "无可用新代理：动态 provider 未配置/返回当前代理，静态代理池为空或只有一个当前代理，"
                "请先在代理池添加更多代理或配置动态代理 provider"
            )
        if current:
            try:
                from core.proxy_pool import proxy_pool

                proxy_pool.report_fail(current)
            except Exception:
                pass
        self._save_overview(account_id, {"google_proxy_url": new_proxy})
        # 下游站点账号同步换 IP，保持与 Google 账号同出口
        synced = []
        for platform in ("freebeat", "elevenlabs", "higg"):
            downstream = self._find(model.email, platform=platform)
            if downstream and downstream.id:
                self._save_overview(int(downstream.id), {
                    "proxy_url": new_proxy, "google_proxy_url": new_proxy,
                })
                synced.append(platform)
        log_fn(
            f"Google 账号 {model.email} 已切换代理 IP（来源: {source}）"
            + (f"，已同步下游账号: {', '.join(synced)}" if synced else "")
        )
        return new_proxy, source

    def rotate_proxy(
        self, account_id: int, *, log_fn: Callable[[str], None] = print
    ) -> dict[str, Any]:
        """手动切换代理 IP。返回脱敏结果，不回显代理凭证。"""
        _new_proxy, source = self._rotate_proxy(account_id, log_fn=log_fn)
        return {
            "ok": True,
            "rotated": True,
            "source": source,
            "message": f"已切换代理 IP（来源: {source}），下次登录/授权将使用新出口；Google 可能因 IP 变化要求重新验证",
        }

    def browser_viewer_session(self, account_id: int):
        """该账号当前运行中的 VNC 桌面会话（无则 None）。"""
        from core.google_desktop import session_for_key
        model = self._get_model(account_id)
        return session_for_key(profile_key(model.email))

    def list_google_accounts(self) -> list[dict[str, Any]]:
        config = self._config()
        with Session(engine) as session:
            models = session.exec(
                select(AccountModel)
                .where(AccountModel.platform == GOOGLE_PLATFORM)
                .order_by(AccountModel.updated_at.desc(), AccountModel.id.desc())
            ).all()
            ids = [int(m.id or 0) for m in models if m.id]
        result = []
        for account_id in ids:
            account = self._public(self.accounts.get_account(account_id))
            email = str(account.get("email") or "")
            account["profile_meta"] = read_profile_meta(email, config)
            account["profile_dir"] = str(profile_dir_for(email, config))
            account["profile_exists"] = profile_dir_for(email, config).is_dir()
            result.append(account)
        return result

    def _save_overview(self, account_id: int, updates: dict[str, Any]) -> None:
        self.accounts.update_account(account_id, AccountUpdateCommand(overview=updates))

    # -- 取号 / 导入 ----------------------------------------------------------
    def acquire(
        self,
        *,
        quantity: int = 1,
        login_after: bool = True,
        overrides: dict[str, Any] | None = None,
        log_fn: Callable[[str], None] = print,
    ) -> dict[str, Any]:
        """tkvip 下单取号（多组商品/规格按序切换）-> 入库 -> 逐个登录建 profile。"""
        config = self._config(overrides)
        client = TkvipClient(config.tkvip_base_url, config.tkvip_api_key)
        # 从上次成功组开始（内部键，不进设置页），整圈轮完；业务拒绝才切组，
        # 传输不确定不切（见 TkvipClient.acquire_from_goods_list）。
        start_index = 0
        try:
            import json as _json

            from core.config_store import config_store

            last = _json.loads(config_store.get("google_tkvip_last_goods", "") or "{}")
            for idx, entry in enumerate(config.tkvip_goods_list):
                if entry["goods_id"] == last.get("goods_id") and entry["sub_id"] == last.get("sub_id"):
                    start_index = idx
                    break
        except Exception:
            start_index = 0

        def _remember(entry: dict[str, int]) -> None:
            import json as _json

            from core.config_store import config_store

            config_store.set("google_tkvip_last_goods", _json.dumps(entry))

        acquired = client.acquire_from_goods_list(
            config.tkvip_goods_list,
            quantity=max(1, min(int(quantity or 1), 50)),
            start_index=start_index,
            log_fn=log_fn,
            on_success=_remember,
        )
        accounts = []
        for card in acquired["cards"]:
            account = self.upsert_google_account(
                card["email"], card["password"],
                source="tkvip", order_sn=acquired["order_sn"],
                extra=card.get("extra", ""), config=config,
            )
            if login_after:
                account["login"] = self.login_account(int(account["id"]), overrides=overrides, log_fn=log_fn, auto_authorize=True)
            accounts.append(account)
        return {
            "ok": True,
            "order_sn": acquired["order_sn"],
            "goods_id": acquired.get("goods_id"),
            "sub_id": acquired.get("sub_id"),
            "accounts": accounts,
        }

    def import_accounts(
        self,
        text: str,
        *,
        login_after: bool = True,
        overrides: dict[str, Any] | None = None,
        log_fn: Callable[[str], None] = print,
    ) -> dict[str, Any]:
        """手动导入 邮箱|密码（account.txt 同款），可立即登录建 profile。"""
        config = self._config(overrides)
        cards = parse_account_lines(text)
        accounts = []
        for card in cards:
            account = self.upsert_google_account(
                card["email"], card["password"], source="import",
                extra=card.get("extra", ""), config=config,
            )
            if login_after:
                account["login"] = self.login_account(int(account["id"]), overrides=overrides, log_fn=log_fn, auto_authorize=True)
            accounts.append(account)
        return {"ok": True, "accounts": accounts}

    # -- 登录 / 保活 ----------------------------------------------------------
    def login_account(
        self,
        account_id: int,
        *,
        overrides: dict[str, Any] | None = None,
        log_fn: Callable[[str], None] = print,
        auto_authorize: bool = False,
    ) -> dict[str, Any]:
        model = self._get_model(account_id)
        config = self._config_for_account(model, overrides, log_fn=log_fn)
        result = login_google(model.email, model.password or "", config, log_fn=log_fn)
        self._report_proxy(config, result.ok)
        data = result.to_dict()
        self._save_overview(account_id, {
            "google_state": result.state,
            "google_profile_dir": result.profile_dir,
            "google_last_login_at": utcnow_iso() if result.ok else "",
            "google_last_checked_at": utcnow_iso(),
            "google_last_message": result.message,
            "valid": result.ok,
        })
        if result.ok and auto_authorize:
            # 注册/取号登录成功后按各站开关自动授权+同步；单站失败不
            # 影响 Google 登录成功结论，结果汇总进 login.auto_authorize。
            data["auto_authorize"] = self.auto_authorize_sites(
                account_id, overrides=overrides, log_fn=log_fn
            )
        return data

    def auto_authorize_sites(
        self,
        account_id: int,
        *,
        overrides: dict[str, Any] | None = None,
        log_fn: Callable[[str], None] = print,
    ) -> dict[str, Any]:
        """Google 登录成功后串行自动授权 Freebeat→ElevenLabs→Higgsfield。

        每站由各自设置开关控制（{site}_auto_authorize，默认开）；
        自动同步下游由 {site}_auto_sync 控制（在 authorize_account 内
        执行）。单站失败/异常不阻断其他站；authorize 本身可重跑，
        重复触发幂等。"""
        results: dict[str, Any] = {}
        for site, label, auth_default, _sync_default, _downstream in AUTO_AUTHORIZE_SITES:
            if not self._switch_enabled(f"{site}_auto_authorize", auth_default, overrides):
                log_fn(f"[自动授权] {label} 自动授权登录已关闭（{site}_auto_authorize），跳过")
                results[site] = {"ok": False, "skipped": True, "state": "auto_authorize_disabled",
                                 "message": "自动授权登录开关已关闭"}
                continue
            log_fn(f"[自动授权] 开始授权登录 {label} …")
            try:
                result = self.authorize_account(
                    account_id, site=site, overrides=overrides, log_fn=log_fn
                )
            except Exception as exc:
                log_fn(f"[自动授权] {label} 授权异常（不影响其他站）: {exc}")
                results[site] = {"ok": False, "state": "error", "message": str(exc)}
                continue
            entry = {
                "ok": bool(result.get("ok")),
                "state": result.get("state", ""),
                "message": result.get("message", ""),
            }
            for sub_key in ("freebeat_account", "elevenlabs_account", "higgsfield_account"):
                if isinstance(result.get(sub_key), dict):
                    entry[sub_key] = result[sub_key]
            results[site] = entry
            log_fn(f"[自动授权] {label} {'成功' if entry['ok'] else '未成功'}（{entry['state']}）: {entry['message']}")
        summary = "，".join(
            f"{label}={'跳过' if results[site].get('skipped') else ('成功' if results[site]['ok'] else '失败')}"
            for site, label, *_ in AUTO_AUTHORIZE_SITES
        )
        log_fn(f"[自动授权] 汇总: {summary}")
        return results

    def keepalive_account(
        self,
        account_id: int,
        *,
        overrides: dict[str, Any] | None = None,
        log_fn: Callable[[str], None] = print,
    ) -> dict[str, Any]:
        model = self._get_model(account_id)
        config = self._config_for_account(model, overrides, log_fn=log_fn)
        try:
            result = keepalive_google(model.email, model.password or "", config, log_fn=log_fn)
        except Exception as exc:
            # 失败也必须记录尝试时间/连续失败次数：否则 due 扫描每 5 分钟
            # 都判定该账号到期，CDP 起不来时无限刷屏重试（pre35 账号
            # 8972 在 96 小时内失败 1019 次）。记录后按退避间隔再试。
            overview: dict[str, Any] = {}
            try:
                overview = dict(self.accounts.get_account(account_id).get("overview") or {})
            except Exception:
                overview = {}
            try:
                failures = int(overview.get("google_keepalive_failures") or 0) + 1
            except (TypeError, ValueError):
                failures = 1
            self._save_overview(account_id, {
                "google_last_keepalive_attempt_at": utcnow_iso(),
                "google_last_checked_at": utcnow_iso(),
                "google_last_message": f"保活失败: {exc}",
                "google_keepalive_failures": failures,
                "valid": False,
            })
            raise
        self._report_proxy(config, bool(result["ok"]))
        self._save_overview(account_id, {
            "google_state": result["state"],
            "google_profile_dir": result["profile_dir"],
            "google_last_keepalive_at": result["last_keepalive_at"],
            "google_last_keepalive_attempt_at": utcnow_iso(),
            "google_keepalive_failures": 0 if result["ok"] else 1,
            "google_last_checked_at": utcnow_iso(),
            "google_last_message": result["message"],
            "valid": bool(result["ok"]),
        })
        return result

    @staticmethod
    def _keepalive_due(overview: dict[str, Any], now, interval_seconds: int) -> bool:
        """保活到期判定（纯函数）：成功间隔到期才跑；失败后按尝试时间
        退避，连续失败 >=3 次退避 24 小时，避免坏 profile 每轮扫描刷屏。"""
        from datetime import datetime

        def _parse(value: Any):
            text = str(value or "").strip()
            if not text:
                return None
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None:
                from datetime import timezone

                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed

        try:
            failures = int(overview.get("google_keepalive_failures") or 0)
        except (TypeError, ValueError):
            failures = 0
        last_attempt = _parse(overview.get("google_last_keepalive_attempt_at"))
        if failures > 0 and last_attempt is not None:
            backoff = 24 * 3600 if failures >= 3 else max(3600, int(interval_seconds or 0))
            return (now - last_attempt).total_seconds() >= backoff
        last = _parse(overview.get("google_last_keepalive_at"))
        if last is None:
            # 从未成功保活且无失败记录（或时间不可解析）：到期
            return last_attempt is None or (
                (now - last_attempt).total_seconds() >= max(3600, int(interval_seconds or 0))
            )
        return (now - last).total_seconds() >= int(interval_seconds or 0)

    def due_keepalive_account_ids(self, config: GoogleProfileConfig | None = None) -> list[int]:
        """后台保活扫描：profile 已存在且距上次保活超过间隔（或从未保活）的账号。"""
        config = config or self._config()
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        due: list[int] = []
        for account in self.list_google_accounts():
            overview = dict(account.get("overview") or {})
            if overview.get("google_keepalive_disabled"):
                continue
            if not account.get("profile_exists"):
                continue
            if self._keepalive_due(overview, now, config.keepalive_interval_seconds):
                due.append(int(account["id"]))
        return due

    # -- 站点授权 -------------------------------------------------------------
    def authorize_account(
        self,
        account_id: int,
        *,
        site: str = "freebeat",
        url: str = "",
        overrides: dict[str, Any] | None = None,
        log_fn: Callable[[str], None] = print,
    ) -> dict[str, Any]:
        model = self._get_model(account_id)
        config = self._config_for_account(model, overrides, log_fn=log_fn)
        if site == "elevenlabs" and not url:
            from core.config_store import config_store
            url = str(config_store.get("elevenlabs_site_url", "") or "").strip()
        # CF/Vercel checkpoint 未通过多为出口 IP 被限制（人工点击同样失败）：自动轮换
        # 代理 IP 后重跑授权（profile 保留，只换出口），最多重试配置次数。
        retries = max(0, int(getattr(config, "cf_rotate_retries", 2) or 0))
        result: dict[str, Any] = {}
        for attempt in range(retries + 1):
            result = authorize_site(
                model.email, model.password or "", config,
                site=site, url=url, log_fn=log_fn,
            )
            self._report_proxy(config, bool(result.get("ok")))
            if result.get("ok") or result.get("state") != "challenge_required" or attempt >= retries:
                break
            log_fn(f"验证未通过（CF/Vercel checkpoint），切换代理 IP 后整轮重试授权 ({attempt + 1}/{retries})")
            try:
                new_proxy, _source = self._rotate_proxy(account_id, log_fn=log_fn)
            except Exception as exc:
                result["message"] = (
                    f"{result.get('message') or '验证未通过'}；自动切换代理失败: {exc}"
                )
                break
            config.proxy = new_proxy
        self._save_overview(account_id, {
            f"google_site_{result['site']}_state": result["state"],
            f"google_site_{result['site']}_checked_at": utcnow_iso(),
            "google_last_message": result.get("message", ""),
        })
        sync_defaults = {site: sync_default for site, _l, _a, sync_default, _d in AUTO_AUTHORIZE_SITES}
        sync_downstream = self._switch_enabled(
            f"{result['site']}_auto_sync", sync_defaults.get(result["site"], False), overrides
        )
        if result.get("ok") and result["site"] == "freebeat":
            result["freebeat_account"] = self._upsert_freebeat_account(
                model.email, result, proxy_url=config.proxy, log_fn=log_fn,
                sync_downstream=sync_downstream,
            )
        if result.get("ok") and result["site"] == "elevenlabs":
            result["elevenlabs_account"] = self._upsert_elevenlabs_account(
                model.email, result, proxy_url=config.proxy, log_fn=log_fn,
                sync_downstream=sync_downstream,
            )
        if result.get("ok") and result["site"] == "higgsfield":
            if sync_downstream:
                log_fn("[自动同步] Higgsfield 下游同步暂未接（higg2api），开关已开但跳过执行")
            else:
                log_fn("[自动同步] Higgsfield 自动同步已关闭（higgsfield_auto_sync），跳过")
        # Higgsfield：成功、引导未完成或 CF 待处理但已拿到 cookie 时都入库
        # 并保留 profile 会话，后续换 IP/重试可续上，不丢已登录状态。
        if result["site"] == "higgsfield" and (
            result.get("ok") or result.get("cookie_header") or result.get("cookies")
        ):
            try:
                result["higgsfield_account"] = self._upsert_higgsfield_account(
                    model.email, result, proxy_url=config.proxy, log_fn=log_fn)
            except Exception as exc:
                log_fn(f"Higgsfield 账号入库失败（profile 会话已保留）: {exc}")
        # cookie/token 已入库，不回传明文到 API 响应
        result.pop("cookies", None)
        result.pop("cookie_header", None)
        firebase = result.pop("firebase", None) or {}
        if firebase.get("access_token"):
            result["firebase_token_present"] = True
        if result.get("token"):
            result["token_present"] = True
            result.pop("token", None)
        return result

    def _upsert_freebeat_account(
        self, email: str, auth_result: dict[str, Any], *, proxy_url: str = "",
        log_fn: Callable[[str], None], sync_downstream: bool = True,
    ) -> dict[str, Any]:
        token = str(auth_result.get("token") or "")
        overview: dict[str, Any] = {
            "source": "google_oauth",
            "google_email": email,
            "cookies": str(auth_result.get("cookie_header") or ""),
            "cookie_header": str(auth_result.get("cookie_header") or ""),
            "freebeat_cookies": auth_result.get("cookies") or [],
            "authorized_at": utcnow_iso(),
            # Google 账号的粘性代理随账号带到 freebeat，同步 Freebeat2API 时一并下发
            **({"proxy_url": proxy_url, "google_proxy_url": proxy_url} if proxy_url else {}),
            # 授权成功即视为有效，覆盖此前检测的失效状态与时间
            "valid": True,
            "checked_at": utcnow_iso(),
        }
        if token:
            overview.update({"access_token": token, "accessToken": token})
        existing = self._find(email, platform="freebeat")
        if existing and existing.id:
            account = self.accounts.update_account(
                int(existing.id),
                AccountUpdateCommand(overview=overview, primary_token=token or None),
            )
            account_id = int(existing.id)
        else:
            account = self.accounts.create_account(
                AccountCreateCommand(
                    platform="freebeat", email=email, password="",
                    lifecycle_status="registered", overview=overview,
                    primary_token=token,
                )
            )
            account_id = int(account["id"])
        # 有 token 且自动同步开：立刻走现有 Freebeat 保活/同步 freebeat2api 链路
        synced = False
        if token and not sync_downstream:
            log_fn("[自动同步] Freebeat 自动同步已关闭（freebeat_auto_sync），跳过同步 freebeat2api")
        if token and sync_downstream:
            try:
                from infrastructure.platform_runtime import PlatformRuntime
                from domain.actions import ActionExecutionCommand

                outcome = PlatformRuntime().execute_action(
                    ActionExecutionCommand(
                        platform="freebeat", account_id=account_id,
                        action_id="keepalive_sync", params={},
                    ),
                    log_fn=log_fn,
                )
                synced = bool(getattr(outcome, "ok", False))
            except Exception as exc:
                log_fn(f"Freebeat 授权后保活同步失败（账号已入库）: {exc}")
        return {"id": account_id, "email": email, "keepalive_synced": synced}


    def _upsert_elevenlabs_account(
        self, email: str, auth_result: dict[str, Any], *, proxy_url: str = "",
        log_fn: Callable[[str], None], sync_downstream: bool = True,
    ) -> dict[str, Any]:
        """ElevenLabs 授权成功后入库 platform="elevenlabs"，账号列表可见、可同步 ele2api。"""
        firebase = dict(auth_result.get("firebase") or {})
        token = str(firebase.get("access_token") or auth_result.get("token") or "").strip()
        overview: dict[str, Any] = {
            "source": "google_oauth",
            "google_email": email,
            "cookies": str(auth_result.get("cookie_header") or ""),
            "cookie_header": str(auth_result.get("cookie_header") or ""),
            "elevenlabs_cookies": auth_result.get("cookies") or [],
            "user_agent": str(auth_result.get("user_agent") or ""),
            "authorized_at": utcnow_iso(),
            # Google 账号的粘性代理随账号保存；ele2api 同步由下游自动分配代理，不下发 proxy_url
            **({"proxy_url": proxy_url, "google_proxy_url": proxy_url} if proxy_url else {}),
            "valid": True,
            "checked_at": utcnow_iso(),
        }
        if token:
            overview.update({"access_token": token, "accessToken": token})
        if firebase.get("refresh_token"):
            overview["refresh_token"] = str(firebase["refresh_token"])
        if firebase.get("token_expires_at"):
            overview["token_expires_at"] = int(firebase["token_expires_at"])
        if firebase.get("firebase_api_key"):
            overview["firebase_api_key"] = str(firebase["firebase_api_key"])
        existing = self._find(email, platform="elevenlabs")
        if existing and existing.id:
            self.accounts.update_account(
                int(existing.id),
                AccountUpdateCommand(overview=overview, primary_token=token or None),
            )
            account_id = int(existing.id)
        else:
            account = self.accounts.create_account(
                AccountCreateCommand(
                    platform="elevenlabs", email=email, password="",
                    lifecycle_status="registered", overview=overview,
                    primary_token=token or None,
                )
            )
            account_id = int(account["id"])
        log_fn(f"ElevenLabs 账号已入库: {email}（Firebase token {'有' if token else '无'}）")
        ele2api_synced = False
        if sync_downstream:
            # 未配置 ele2api_url 时 sync 函数日志提示跳过并返回 False，不报错
            from types import SimpleNamespace

            ele2api_synced = bool(sync_account_to_ele2api(
                SimpleNamespace(email=email, token=token, extra=dict(overview)),
                log_fn=log_fn,
            ))
        else:
            log_fn("[自动同步] ElevenLabs 自动同步已关闭（elevenlabs_auto_sync），跳过同步 ele2api")
        return {"id": account_id, "email": email,
                "firebase_token_present": bool(token), "ele2api_synced": ele2api_synced}


    def _upsert_higgsfield_account(
        self, email: str, auth_result: dict[str, Any], *, proxy_url: str = "", log_fn: Callable[[str], None]
    ) -> dict[str, Any]:
        """Higgsfield 授权后入库 platform="higg"（项目已有 Higgsfield 平台，避免菜单重复）（含 CF 待处理但已有
        cookie 的情况），profile 会话保留在 Google profile 目录。"""
        state = str(auth_result.get("state") or "")
        overview: dict[str, Any] = {
            "source": "google_oauth",
            "google_email": email,
            "cookies": str(auth_result.get("cookie_header") or ""),
            "cookie_header": str(auth_result.get("cookie_header") or ""),
            "higgsfield_cookies": auth_result.get("cookies") or [],
            "user_agent": str(auth_result.get("user_agent") or ""),
            "authorized_at": utcnow_iso(),
            "site_state": state,
            **({"proxy_url": proxy_url, "google_proxy_url": proxy_url} if proxy_url else {}),
            "valid": bool(auth_result.get("ok")),
            "checked_at": utcnow_iso(),
        }
        existing = self._find(email, platform="higg")
        if existing and existing.id:
            self.accounts.update_account(
                int(existing.id), AccountUpdateCommand(overview=overview))
            account_id = int(existing.id)
        else:
            account = self.accounts.create_account(
                AccountCreateCommand(
                    platform="higg", email=email, password="",
                    lifecycle_status="registered", overview=overview,
                )
            )
            account_id = int(account["id"])
        log_fn(f"Higgsfield 账号已入库: {email}（状态 {state}，profile 会话已保留）")
        return {"id": account_id, "email": email, "state": state}

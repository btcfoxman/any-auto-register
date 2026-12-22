"""Google 授权邮箱平台插件。

注册任务语义：从 tkvip 取一个已授权 Gmail 账号（商品 3283 / 规格 4765，
卡密 邮箱|密码），在专属持久 profile 里登录 Google 后入库；之后 profile
由后台保活，并可授权登录 freebeat.ai 等站点（动作里触发）。
"""
from __future__ import annotations

from typing import Any

from core.base_platform import Account, AccountStatus, BasePlatform, RegisterConfig
from core.registry import register


def _truthy(value: Any, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


@register
class GooglePlatform(BasePlatform):
    name = "google"
    display_name = "Google 授权邮箱"
    version = "1.0.0"
    supported_executors = ["protocol", "headless", "headed"]
    supported_identity_modes = ["mailbox", "oauth_browser"]
    # 注册身份就是 tkvip 交付的账号本身，不需要系统邮箱 provider 收验证码；
    # 任务层据此跳过 mailbox 初始化（否则没配邮箱 provider 时任务直接失败）。
    needs_mailbox = False

    def __init__(self, config: RegisterConfig = None, mailbox=None):
        super().__init__(config)
        self.mailbox = mailbox

    def _service(self):
        from application.google_accounts import GoogleAccountsService

        return GoogleAccountsService()

    def _overrides(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        extra = dict(getattr(self.config, "extra", {}) or {})
        merged = {**extra, **dict(params or {})}
        overrides: dict[str, Any] = {}
        proxy = str(merged.get("google_proxy_url") or merged.get("proxy_url") or getattr(self.config, "proxy", "") or "").strip()
        if proxy:
            overrides["google_proxy_url"] = proxy
        if merged.get("google_browser_headless") not in (None, ""):
            overrides["google_browser_headless"] = merged["google_browser_headless"]
        elif getattr(self.config, "executor_type", "") == "headed":
            overrides["google_browser_headless"] = "false"
        return overrides

    def _account_id_for(self, account: Account) -> int:
        from sqlmodel import Session, select

        from core.db import AccountModel, engine

        with Session(engine) as session:
            model = session.exec(
                select(AccountModel)
                .where(AccountModel.platform == "google")
                .where(AccountModel.email == account.email)
                .order_by(AccountModel.updated_at.desc(), AccountModel.id.desc())
            ).first()
            if not model or not model.id:
                raise RuntimeError("Google 账号尚未入库，请先取号/导入")
            return int(model.id)

    def register(self, email: str = None, password: str = None) -> Account:
        service = self._service()
        overrides = self._overrides()
        if email and password:
            result = service.import_accounts(
                f"{email}|{password}", login_after=True,
                overrides=overrides, log_fn=self.log,
            )
            acquired = result["accounts"][0]
            login = acquired.get("login") or {}
            card_email, card_password = email, password
        else:
            result = service.acquire(quantity=1, login_after=True, overrides=overrides, log_fn=self.log)
            acquired = result["accounts"][0]
            login = acquired.get("login") or {}
            card_email = str(acquired.get("email") or "")
            # 密码已入库，注册结果里不回传明文之外的副本
            from sqlmodel import Session

            from core.db import AccountModel, engine

            with Session(engine) as session:
                model = session.get(AccountModel, int(acquired["id"]))
                card_password = str(model.password or "") if model else ""
        if not login.get("ok"):
            raise RuntimeError(
                f"Google 登录未完成（{login.get('state')}）: {login.get('message')}；"
                "账号与 profile 已保留，可在账号动作里重试登录"
            )
        return Account(
            platform=self.name,
            email=card_email,
            password=card_password,
            status=AccountStatus.REGISTERED,
            extra={
                "google_state": login.get("state"),
                "google_profile_dir": login.get("profile_dir"),
                "google_account_id": acquired.get("id"),
            },
        )

    def check_valid(self, account: Account) -> bool:
        try:
            result = self._service().keepalive_account(
                self._account_id_for(account), overrides=self._overrides(), log_fn=self.log
            )
            return bool(result.get("ok"))
        except Exception:
            return False

    def get_platform_actions(self) -> list:
        return [
            {"id": "google_login", "label": "登录 Google（建/复用 profile）", "params": [
                {"key": "proxy_url", "label": "代理(可选)", "type": "text"},
            ]},
            {"id": "keepalive_sync", "label": "Profile 保活刷新会话", "params": []},
            {"id": "authorize_freebeat", "label": "授权登录 Freebeat", "params": [
                {"key": "proxy_url", "label": "代理(可选)", "type": "text"},
            ]},
            {"id": "authorize_elevenlabs", "label": "授权登录 ElevenLabs", "params": [
                {"key": "proxy_url", "label": "代理(可选)", "type": "text"},
            ]},
            {"id": "authorize_higgsfield", "label": "授权登录 Higgsfield", "params": [
                {"key": "proxy_url", "label": "代理(可选)", "type": "text"},
            ]},
            {"id": "authorize_site", "label": "授权登录指定站点", "params": [
                {"key": "site", "label": "站点预置名(如 freebeat)", "type": "text"},
                {"key": "url", "label": "站点 URL(通用流程)", "type": "text"},
                {"key": "proxy_url", "label": "代理(可选)", "type": "text"},
            ]},
            {"id": "rotate_proxy", "label": "切换代理IP", "params": []},
            {"id": "stop_keepalive", "label": "停止自动保活", "params": []},
            {"id": "resume_keepalive", "label": "恢复自动保活", "params": []},
        ]

    def execute_action(self, action_id: str, account: Account, params: dict) -> dict:
        params = dict(params or {})
        service = self._service()
        account_id = self._account_id_for(account)
        overrides = self._overrides(params)

        if action_id == "google_login":
            result = service.login_account(account_id, overrides=overrides, log_fn=self.log)
            return {"ok": bool(result.get("ok")), "data": result,
                    "error": "" if result.get("ok") else str(result.get("message") or "")}
        if action_id == "keepalive_sync":
            result = service.keepalive_account(account_id, overrides=overrides, log_fn=self.log)
            return {"ok": bool(result.get("ok")), "data": result,
                    "error": "" if result.get("ok") else str(result.get("message") or "")}
        if action_id == "authorize_freebeat":
            result = service.authorize_account(
                account_id, site="freebeat", overrides=overrides, log_fn=self.log
            )
            return {"ok": bool(result.get("ok")), "data": result,
                    "error": "" if result.get("ok") else str(result.get("message") or "")}
        if action_id in {"authorize_elevenlabs", "authorize_higgsfield"}:
            result = service.authorize_account(
                account_id, site=action_id.removeprefix("authorize_"),
                overrides=overrides, log_fn=self.log,
            )
            return {"ok": bool(result.get("ok")), "data": result,
                    "error": "" if result.get("ok") else str(result.get("message") or "")}
        if action_id == "authorize_site":
            result = service.authorize_account(
                account_id,
                site=str(params.get("site") or "freebeat"),
                url=str(params.get("url") or ""),
                overrides=overrides, log_fn=self.log,
            )
            return {"ok": bool(result.get("ok")), "data": result,
                    "error": "" if result.get("ok") else str(result.get("message") or "")}
        if action_id == "rotate_proxy":
            try:
                result = service.rotate_proxy(account_id, log_fn=self.log)
            except Exception as exc:
                return {"ok": False, "data": {}, "error": str(exc)}
            return {"ok": True, "data": result, "error": ""}
        if action_id in {"stop_keepalive", "resume_keepalive"}:
            disabled = action_id == "stop_keepalive"
            service._save_overview(account_id, {"google_keepalive_disabled": disabled})
            return {"ok": True, "data": {
                "google_keepalive_disabled": disabled,
                "message": "Google profile 自动保活已停止" if disabled else "Google profile 自动保活已恢复",
            }}
        raise NotImplementedError(f"未知 Google 操作: {action_id}")

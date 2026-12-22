"""Higgsfield 平台插件。

账号来源：已登录 Google 授权账号 profile 授权登录 higgsfield.ai 后自动入库
（Google 账号动作「授权登录 Higgsfield」），cookie/proxy 存 overview，
profile 会话保留在 Google profile 目录。本插件提供账号列表可见性与
有效性检测；不提供独立注册（register 直接报错引导走 Google 授权）。
"""
from __future__ import annotations

from core.base_platform import Account, BasePlatform, RegisterConfig
from core.registry import register


@register
class HiggsfieldPlatform(BasePlatform):
    name = "higgsfield"
    display_name = "Higgsfield"
    version = "1.0.0"
    supported_executors = ["protocol"]
    supported_identity_modes = ["oauth_browser"]
    needs_mailbox = False

    def __init__(self, config: RegisterConfig = None, mailbox=None):
        super().__init__(config)
        self.mailbox = mailbox

    def register(self, email: str = None, password: str = None) -> Account:
        raise RuntimeError(
            "Higgsfield 不支持独立注册：请先准备已登录的 Google 授权账号，"
            "在账号页对 Google 账号执行「授权登录 Higgsfield」，授权成功后自动入库"
        )

    def check_valid(self, account: Account) -> bool:
        extra = getattr(account, "extra", None) or {}
        overview = extra.get("overview") if isinstance(extra, dict) else {}
        overview = overview if isinstance(overview, dict) else {}
        return bool(
            str(overview.get("cookie_header") or overview.get("cookies") or "").strip()
            or str(getattr(account, "token", "") or "").strip()
        )

    def get_platform_actions(self) -> list:
        return []

    def execute_action(self, action_id: str, account: Account, params: dict) -> dict:
        raise NotImplementedError(f"未知 Higgsfield 操作: {action_id}")

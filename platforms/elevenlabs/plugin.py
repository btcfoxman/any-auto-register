"""ElevenLabs 平台插件。

账号来源：已登录 Google 授权账号 profile 授权登录 elevenlabs.io 后自动入库
（Google 账号动作「授权登录 ElevenLabs」），Firebase 会话存 overview。
本插件提供账号列表可见性、有效性检测与同步到 ele2api 的动作；
不提供独立注册（register 直接报错引导走 Google 授权）。
"""
from __future__ import annotations

from typing import Any

from core.base_platform import Account, BasePlatform, RegisterConfig
from core.ele2api_sync import _merged_extra, sync_account_to_ele2api
from core.registry import register


@register
class ElevenLabsPlatform(BasePlatform):
    name = "elevenlabs"
    display_name = "ElevenLabs"
    version = "1.0.0"
    supported_executors = ["protocol"]
    supported_identity_modes = ["oauth_browser"]
    # 身份来自 Google 授权 profile，不需要系统邮箱 provider
    needs_mailbox = False

    def __init__(self, config: RegisterConfig = None, mailbox=None):
        super().__init__(config)
        self.mailbox = mailbox

    def register(self, email: str = None, password: str = None) -> Account:
        raise RuntimeError(
            "ElevenLabs 不支持独立注册：请先准备已登录的 Google 授权账号，"
            "在账号页对 Google 账号执行「授权登录 ElevenLabs」，授权成功后自动入库"
        )

    def check_valid(self, account: Account) -> bool:
        extra = _merged_extra(account)
        return bool(
            str(extra.get("access_token") or extra.get("accessToken") or getattr(account, "token", "") or "").strip()
            or str(extra.get("refresh_token") or "").strip()
        )

    def get_platform_actions(self) -> list:
        return [
            {"id": "sync_ele2api", "label": "同步到 ele2api", "params": []},
        ]

    def execute_action(self, action_id: str, account: Account, params: dict) -> dict:
        params = dict(params or {})
        if action_id == "sync_ele2api":
            result = sync_account_to_ele2api(account, log_fn=self.log)
            if not result:
                return {
                    "ok": False,
                    "data": {},
                    "error": "ele2api 未配置或同步失败（见日志；缺 token 时请重新走 Google 授权登录 ElevenLabs）",
                }
            return {"ok": True, "data": result, "error": ""}
        raise NotImplementedError(f"未知 ElevenLabs 操作: {action_id}")

from __future__ import annotations

from core.config_store import config_store
from infrastructure.provider_definitions_repository import ProviderDefinitionsRepository


class ConfigRepository:
    BASE_KEYS = {
        "default_executor",
        "default_identity_provider", "default_oauth_provider", "oauth_email_hint",
        "chrome_user_data_dir", "chrome_cdp_url",
        "cpa_api_url", "cpa_api_key",
        "team_manager_url", "team_manager_key",
        "any2api_url", "any2api_password",
        "elevenlabs_site_url", "ele2api_url", "ele2api_api_key",
        "freebeat_auto_authorize", "freebeat_auto_sync",
        "elevenlabs_auto_authorize", "elevenlabs_auto_sync",
        "higgsfield_auto_authorize", "higgsfield_auto_sync",
        "higg2api_url", "higg2api_api_key", "higg2api_max_concurrency",
        "higg2api_enable_auto_maintenance",
        "higg_browser_enabled", "higg_browser_required",
        "higg_browser_mode", "higg_browser_fallback_mode",
        "higg_chrome_executable", "higg_chrome_user_data_root",
        "higg_chrome_proxy_ports", "higg_chrome_cdp_base_port",
        "higg_bitbrowser_api_url", "higg_bitbrowser_profile_ids",
        "higg_bitbrowser_close_after_use", "higg_bitbrowser_clear_site_data",
        "higg_browser_timeout_seconds", "higg_proxy_reuse_cooldown_seconds",
        "higg_turnstile_max_sessions", "higg_turnstile_max_proof_responses",
        "freebeat_daily_sign_in_enabled", "freebeat_daily_sign_in_min_interval_seconds",
        "freebeat_daily_sign_in_max_interval_seconds", "freebeat_auto_daily_sign_in",
        "freebeat_retire_low_credit_enabled", "freebeat_retire_credit_threshold",
        "freebeat_retire_after_hours",
        "freebeat_auto_questionnaire",
        "freebeat_mail_provider",
        "freebeat_send_code_browser_enabled", "freebeat_send_code_browser_headless",
        "freebeat_send_code_browser_required", "freebeat_send_code_browser_timeout_seconds",
        "freebeat_send_code_browser_cdp_url", "freebeat_send_code_browser_cdp_launcher_url",
        "freebeat_send_code_browser_user_agent",
        "freebeat_send_code_turnstile_click_enabled",
        "freebeat2api_url", "freebeat2api_api_key", "freebeat2api_max_concurrency",
        "freebeat2api_enable_auto_maintenance",
        "account_low_quota_delete_ranges",
        "google_tkvip_base_url", "google_tkvip_api_key",
        "google_tkvip_goods_id", "google_tkvip_sub_id", "google_tkvip_goods_list",
        "google_profile_root", "google_browser_headless", "google_proxy_url", "google_use_proxy_pool",
        "google_browser_executable_path", "google_browser_channel",
        "google_login_timeout_seconds",
        "google_keepalive_enabled", "google_keepalive_interval_seconds",
        "google_keepalive_relogin",
        "external_api_token",
        "google_cf_hook", "google_cf_wait_seconds", "google_cf_rotate_retries", "google_ignore_https_errors",
    }

    def __init__(self, definitions: ProviderDefinitionsRepository | None = None):
        self.definitions = definitions or ProviderDefinitionsRepository()

    def get_allowed_keys(self) -> set[str]:
        keys = set(self.BASE_KEYS)
        for provider_type in ("mailbox", "captcha", "sms"):
            for definition in self.definitions.list_by_type(provider_type, enabled_only=False):
                for field in definition.get_fields():
                    field_key = str(field.get("key") or "").strip()
                    if field_key:
                        keys.add(field_key)
        return keys

    def get_flat(self) -> dict[str, str]:
        data = config_store.get_all()
        allowed = self.get_allowed_keys()
        result = {
            key: str(value or "")
            for key, value in data.items()
            if key in allowed
        }
        if "higg2api_max_concurrency" in result:
            result["higg2api_max_concurrency"] = "1"
        return result

    def update_flat(self, data: dict[str, str]) -> list[str]:
        allowed = self.get_allowed_keys()
        safe = {key: value for key, value in data.items() if key in allowed}
        if "higg2api_max_concurrency" in safe:
            safe["higg2api_max_concurrency"] = "1"
        config_store.set_many(safe)
        return list(safe.keys())

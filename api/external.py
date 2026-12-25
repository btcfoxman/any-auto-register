"""外部触发接口：供外部系统触发 Google 授权自动注册。

鉴权（任一命中即可）：
- 独立 external_api_token（设置 Google 授权邮箱页配置，或环境变量
  EXTERNAL_API_TOKEN）：请求头 ``X-API-Key: <token>``；
- 管理员鉴权：``Authorization: Bearer <APP_PASSWORD>`` 或 ``_auth`` cookie。
两者都未配置时拒绝（401）——外部触发会真实下单取号，不允许无鉴权裸奔；
本路由在 AuthMiddleware 中豁免，由这里自带鉴权（X-API-Key 不是管理员密码）。

POST /api/external/google/register       触发（async 默认 true 立即返回 task_id）
GET  /api/external/google/register/{id}  查状态/结果摘要（同鉴权）
任务日志也可走既有 GET /api/tasks/{task_id}/events（管理员鉴权）。
"""
from __future__ import annotations

import os
import secrets
import threading

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from application.external_google import EXTERNAL_SITES
from application.tasks import (
    TASK_TYPE_GOOGLE_REGISTER,
    claim_task,
    create_google_register_task,
    execute_task,
    get_task,
)

router = APIRouter(prefix="/external", tags=["external"])


class GoogleRegisterRequest(BaseModel):
    count: int = Field(default=1, ge=1, le=50, description="取号数量 1-50")
    proxy: str = Field(default="", max_length=512, description="可选代理，如 socks5://xray:20001；空=设置/代理池逻辑")
    auto_authorize: bool | None = Field(default=None, description="覆盖自动授权总开关；不传=按各站设置开关")
    sites: list[str] | None = Field(default=None, description="自动授权站点子集 freebeat/elevenlabs/higgsfield")
    async_: bool = Field(default=True, alias="async", description="true 立即返回 task_id；false 同步等待")
    timeout_seconds: int = Field(default=1800, ge=10, le=3600, description="同步等待上限秒数，超时转异步返回 task_id")

    model_config = {"populate_by_name": True}

    @field_validator("sites")
    @classmethod
    def _validate_sites(cls, value):
        if value is None:
            return None
        sites = [str(s).strip().lower() for s in value if str(s).strip()]
        unknown = [s for s in sites if s not in EXTERNAL_SITES]
        if unknown:
            raise ValueError(f"未知站点 {unknown}，可选 {list(EXTERNAL_SITES)}")
        return sites


def _external_token() -> str:
    token = os.environ.get("EXTERNAL_API_TOKEN", "").strip()
    if token:
        return token
    try:
        from core.config_store import config_store

        return str(config_store.get("external_api_token", "") or "").strip()
    except Exception:
        return ""


def _authorized(request: Request) -> bool:
    external_token = _external_token()
    if external_token:
        presented = request.headers.get("x-api-key") or ""
        if presented and secrets.compare_digest(presented, external_token):
            return True
    password = os.environ.get("APP_PASSWORD", "").strip()
    if password:
        auth_header = request.headers.get("authorization") or ""
        if auth_header.startswith("Bearer ") and secrets.compare_digest(auth_header[7:], password):
            return True
        if secrets.compare_digest(request.cookies.get("_auth") or "", password):
            return True
    return False


def _require_auth(request: Request) -> None:
    if _authorized(request):
        return
    if not _external_token() and not os.environ.get("APP_PASSWORD", "").strip():
        raise HTTPException(401, "未配置鉴权：请先在设置中配置 external_api_token，或设置 APP_PASSWORD")
    raise HTTPException(401, "Unauthorized：请带 X-API-Key（external_api_token）或管理员 Bearer/_auth cookie")


def _task_view(task: dict) -> dict:
    task_id = task["task_id"]
    return {
        "ok": task["status"] not in {"failed", "cancelled", "interrupted"},
        "task_id": task_id,
        "status": task["status"],
        "terminal": task["terminal"],
        "progress": task["progress"],
        "success_count": task["success"],
        "error_count": task["error_count"],
        "errors": task["errors"],
        "error": task["error"],
        "result": task.get("data"),
        "status_url": f"/api/external/google/register/{task_id}",
        "events_url": f"/api/tasks/{task_id}/events",
        "created_at": task["created_at"],
        "finished_at": task["finished_at"],
    }


@router.post("/google/register")
def trigger_google_register(body: GoogleRegisterRequest, request: Request):
    _require_auth(request)
    payload = {
        "count": body.count,
        "proxy": body.proxy.strip(),
        "auto_authorize": body.auto_authorize,
        "sites": body.sites,
        "source": "external_api",
    }
    task = create_google_register_task(payload)
    task_id = task["task_id"]
    if body.async_:
        return JSONResponse(status_code=202, content=_task_view(task))
    # 同步：claim 后在线程里执行并等待，超时转异步（任务继续跑，可查状态）
    if not claim_task(task_id):
        # 已被调度器 claim，按异步返回
        return JSONResponse(status_code=202, content=_task_view(get_task(task_id) or task))
    worker = threading.Thread(target=execute_task, args=(task_id,), daemon=True,
                              name=f"external-google-register-{task_id}")
    worker.start()
    worker.join(timeout=body.timeout_seconds)
    current = get_task(task_id) or task
    view = _task_view(current)
    if worker.is_alive():
        view["message"] = f"同步等待超过 {body.timeout_seconds}s，任务继续后台执行，请查 status_url"
        return JSONResponse(status_code=202, content=view)
    return JSONResponse(status_code=200 if view["ok"] else 502, content=view)


@router.get("/google/register/{task_id}")
def google_register_status(task_id: str, request: Request):
    _require_auth(request)
    task = get_task(task_id)
    if not task or task.get("type") != TASK_TYPE_GOOGLE_REGISTER:
        raise HTTPException(404, "任务不存在")
    return _task_view(task)

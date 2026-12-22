"""Google 授权邮箱 API：取号/导入/登录/保活/站点授权。

同步执行（浏览器流程分钟级），前端/调用方需设足够超时；账号动作也可走
/api/actions/google/{id}/{action} 的任务队列。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from application.google_accounts import GoogleAccountsService
from core.google_profile import TkvipError

router = APIRouter(prefix="/google-accounts", tags=["google-accounts"])
service = GoogleAccountsService()


class AcquireRequest(BaseModel):
    quantity: int = 1
    login_after: bool = True
    proxy_url: str = ""


class ImportRequest(BaseModel):
    text: str = Field(description="每行 邮箱|密码")
    login_after: bool = True
    proxy_url: str = ""


class AuthorizeRequest(BaseModel):
    site: str = "freebeat"
    url: str = ""
    proxy_url: str = ""


def _overrides(proxy_url: str) -> dict:
    return {"google_proxy_url": proxy_url} if proxy_url else {}


@router.get("")
def list_google_accounts():
    return {"accounts": service.list_google_accounts()}


@router.post("/acquire")
def acquire_google_accounts(body: AcquireRequest):
    try:
        return service.acquire(
            quantity=body.quantity,
            login_after=body.login_after,
            overrides=_overrides(body.proxy_url),
        )
    except TkvipError as exc:
        raise HTTPException(502, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/import")
def import_google_accounts(body: ImportRequest):
    try:
        return service.import_accounts(
            body.text, login_after=body.login_after, overrides=_overrides(body.proxy_url)
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{account_id}/login")
def login_google_account(account_id: int, body: AuthorizeRequest | None = None):
    try:
        return service.login_account(account_id, overrides=_overrides(body.proxy_url if body else ""))
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/{account_id}/keepalive")
def keepalive_google_account(account_id: int):
    try:
        return service.keepalive_account(account_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/{account_id}/authorize")
def authorize_google_account(account_id: int, body: AuthorizeRequest):
    try:
        return service.authorize_account(
            account_id, site=body.site, url=body.url,
            overrides=_overrides(body.proxy_url),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/{account_id}/live-screenshot")
def live_screenshot(account_id: int):
    """实时查看浏览器自动执行情况（约每 2 秒更新的当前页截图）。"""
    try:
        path = service.live_screenshot_path(account_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    if path is None:
        raise HTTPException(404, "暂无实时截图（浏览器未运行或尚未截图）")
    return FileResponse(path, media_type="image/png",
                        headers={"Cache-Control": "no-store"})

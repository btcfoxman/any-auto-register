"""Google 授权邮箱 API：取号/导入/登录/保活/站点授权。

同步执行（浏览器流程分钟级），前端/调用方需设足够超时；账号动作也可走
/api/actions/google/{id}/{action} 的任务队列。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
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


@router.post("/{account_id}/browser-viewer")
def browser_viewer(account_id: int, request: Request):
    """发 noVNC 查看 ticket（vid2api 同款）：浏览器运行中才有会话。"""
    from api.google_browser import PREFIX, issue_viewer_cookie
    try:
        session = service.browser_viewer_session(account_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    if session is None:
        raise HTTPException(409, "该账号浏览器当前未运行；执行登录/授权/保活期间可实时查看")
    result = JSONResponse({"url": PREFIX + "/viewer"})
    issue_viewer_cookie(result, request, session)
    return result

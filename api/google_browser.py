"""vid2api 同款同源 noVNC 网关：实时查看/操作 Google profile 浏览器。

移植自 vid2api app/browser_login_api.py：

- 查看入口先经已鉴权 API 发 ticket cookie（httponly、samesite=strict、
  仅 /api/google-browser 路径），credentials/assets/websockify 都校验
  ticket + 管理员鉴权（APP_PASSWORD 的 _auth cookie 或 Bearer）+ 同源；
- x11vnc 只监听 127.0.0.1 随机端口，websockify 由本网关的 WebSocket
  代理转发，不裸开 6080/5900 到公网；
- noVNC 静态资源只放行 /usr/share/novnc 下 core/vendor，防路径穿越。
"""
from __future__ import annotations

import asyncio
import os
import secrets
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse

from core.google_desktop import session_for_ticket

PREFIX = "/api/google-browser"
COOKIE = "google_browser_viewer"
NOVNC_ROOT = Path("/usr/share/novnc")
VIEWER_HTML = Path(__file__).parent / "google_browser_viewer.html"
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
           "X-Content-Type-Options": "nosniff", "X-Frame-Options": "SAMEORIGIN",
           "Content-Security-Policy": "frame-ancestors 'self'"}

router = APIRouter(prefix="/google-browser", tags=["google-browser"])


def same_origin(request, *, required: bool = False) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return not required and request.headers.get("sec-fetch-site") != "cross-site"
    source = urlsplit(origin)
    scheme = request.headers.get("x-forwarded-proto", "").split(",")[0].strip() or request.url.scheme
    scheme = {"ws": "http", "wss": "https"}.get(scheme, scheme)
    return source.scheme == scheme and source.netloc == request.headers.get("host")


def admin_authenticated(request) -> bool:
    """与 core/auth.py AuthMiddleware 同一口径：未设 APP_PASSWORD 时放行。"""
    password = os.environ.get("APP_PASSWORD", "").strip()
    if not password:
        return True
    if secrets.compare_digest(request.cookies.get("_auth") or "", password):
        return True
    auth_header = request.headers.get("authorization", "")
    return auth_header.startswith("Bearer ") and secrets.compare_digest(auth_header[7:], password)


def asset_path(asset: str) -> Path:
    if "\\" in asset or any(part.startswith(".") for part in Path(asset).parts):
        raise HTTPException(404)
    root = NOVNC_ROOT.resolve()
    candidate = (root / asset).resolve()
    if (not candidate.is_relative_to(root) or not candidate.is_file()
            or Path(asset).parts[0] not in {"core", "vendor"}):
        raise HTTPException(404)
    return candidate


def _viewer_session(request) -> dict:
    # ticket 由已鉴权的 browser-viewer POST 发放，本身即凭证；
    # 新 tab 导航带不了 Bearer/_auth cookie，不能再要求管理员鉴权。
    if not same_origin(request):
        raise HTTPException(403)
    session = session_for_ticket(request.cookies.get(COOKIE))
    if not session:
        raise HTTPException(401, "浏览器未运行或查看会话已过期")
    return session


def issue_viewer_cookie(response: JSONResponse, request: Request, session: dict) -> None:
    secure = (request.headers.get("x-forwarded-proto") or request.url.scheme) == "https"
    response.set_cookie(COOKIE, session["ticket"], httponly=True, secure=secure,
                        samesite="strict", path=PREFIX, max_age=20 * 60)


@router.get("/viewer")
def viewer_page(request: Request) -> FileResponse:
    if not same_origin(request):
        raise HTTPException(403)
    if not session_for_ticket(request.cookies.get(COOKIE)):
        raise HTTPException(401, "浏览器未运行或查看会话已过期，请从账号页重新打开")
    return FileResponse(VIEWER_HTML, headers=HEADERS)


@router.get("/credentials")
def credentials(request: Request) -> JSONResponse:
    session = _viewer_session(request)
    return JSONResponse(
        {"password": session["desktop"].password, "email": session["email"]},
        headers=HEADERS,
    )


@router.get("/novnc/{asset:path}")
def assets(asset: str, request: Request) -> FileResponse:
    _viewer_session(request)
    return FileResponse(asset_path(asset), headers=HEADERS)


_connections: set[WebSocket] = set()


@router.websocket("/websockify")
async def gateway(websocket: WebSocket) -> None:
    ticket = websocket.cookies.get(COOKIE)
    session = session_for_ticket(ticket)
    if (not same_origin(websocket, required=True)
            or not session or len(_connections) >= 4):
        await websocket.close(code=1008)
        return
    _connections.add(websocket)
    writer, tasks = None, []
    try:
        protocols = websocket.scope.get("subprotocols", [])
        await websocket.accept(subprotocol="binary" if "binary" in protocols else None)
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", session["desktop"].vnc_port), 3)

        async def incoming():
            while session_for_ticket(ticket) is session:
                message = await websocket.receive_bytes()
                if len(message) > 1024 * 1024 or session_for_ticket(ticket) is not session:
                    return
                writer.write(message)
                await writer.drain()

        async def outgoing():
            while session_for_ticket(ticket) is session:
                data = await reader.read(65536)
                if not data or session_for_ticket(ticket) is not session:
                    return
                await websocket.send_bytes(data)

        async def expiry():
            while session_for_ticket(ticket) is session:
                await asyncio.sleep(.5)

        tasks = [asyncio.create_task(fn()) for fn in (incoming, outgoing, expiry)]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except (WebSocketDisconnect, OSError, asyncio.TimeoutError, RuntimeError, KeyError):
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if writer:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), 2)
            except (OSError, asyncio.TimeoutError):
                pass
        _connections.discard(websocket)
        try:
            await websocket.close()
        except RuntimeError:
            pass

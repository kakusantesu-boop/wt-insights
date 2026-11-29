"""登录 / 注册 / 账号页 的路由。

Cookie 设置说明（三个属性缺一不可）：
  HttpOnly  —— JS 读不到，XSS 也偷不走会话
  Secure    —— 只走 HTTPS，站点本来就全站 HTTPS
  SameSite=Lax —— 跨站 POST 带不上 Cookie，挡掉大部分 CSRF；
                  同时保留从外部链接点进来仍是登录态的体验
"""

from __future__ import annotations

import logging
import math
import os
from typing import Annotated

from fastapi import APIRouter, Form, Path, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import auth
from ..db import MAX_DB_INT, connect, ensure_schema
from ..ratelimit import SlidingWindowLimiter
from .i18n import templates

logger = logging.getLogger(__name__)

router = APIRouter()

#: 本地开发（http://127.0.0.1）下 Secure Cookie 不会被浏览器保存，
#: 只有这种场景才允许关掉，线上必须为 True。
SECURE_COOKIES = os.environ.get("WT_INSECURE_COOKIES", "") != "1"

#: 同一来源 IP 5 分钟内最多 20 次登录/注册提交（两者共用额度）。
#: 每次提交都要做一次 argon2，不限速等于把 CPU、内存和暴力破解的口子一起敞开。
AUTH_ATTEMPTS = SlidingWindowLimiter(limit=20, window_seconds=300)
TOO_MANY_ATTEMPTS = "尝试次数过多，请稍后再试"
BUSY_RETRY_SECONDS = 5


def reset_auth_rate_limits() -> None:
    """仅供测试重置进程内的登录限速状态。"""
    AUTH_ATTEMPTS.reset()


def _db():
    conn = connect()
    ensure_schema(conn)
    return conn


def _set_session_cookie(response, token: str) -> None:
    response.set_cookie(
        auth.SESSION_COOKIE, token,
        max_age=auth.SESSION_DAYS * 86400,
        httponly=True, secure=SECURE_COOKIES, samesite="lax", path="/",
    )


def current_user(request: Request, conn):
    return auth.session_user(conn, request.cookies.get(auth.SESSION_COOKIE))


def _client_ip(request: Request) -> str:
    # 仅在显式声明位于 Cloudflare 后方时信任 CF-Connecting-IP，
    # 避免直连 Caddy/Nginx 部署时请求头被伪造。
    if os.environ.get("WT_TRUST_CF_IP") == "1":
        cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
        if cf_ip:
            return cf_ip
    return request.client.host if request.client else ""


def _safe_next(target: str | None) -> str:
    """只允许站内相对路径，防开放重定向（含 // 与反斜杠变体）。"""
    if not target or not target.startswith("/"):
        return "/"
    if target.startswith("//") or "\\" in target or "\r" in target or "\n" in target:
        return "/"
    return target


def _page(request, template: str, ctx: dict, status: int = 200):
    from .site import ASSET_VERSION
    base = {"v": ASSET_VERSION, "q": None, "page": "auth", "user": None}
    return templates.TemplateResponse(request, template, {**base, **ctx},
                                      status_code=status)


def _retry_page(request, ctx: dict, *, status: int, error: str, retry_after: float):
    """限速（429）或哈希名额满（503）：照常回显表单，并告诉客户端多久后再试。"""
    response = _page(request, "login.html", {**ctx, "error": error}, status=status)
    response.headers["Retry-After"] = str(max(1, math.ceil(retry_after)))
    return response


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str = "/"):
    target = _safe_next(next)
    conn = _db()
    try:
        if current_user(request, conn):
            return RedirectResponse(target, status_code=303)
        return _page(request, "login.html", {"mode": "login", "next": target})
    finally:
        conn.close()


@router.post("/login")
def login_submit(request: Request, username: str = Form(...),
                 password: str = Form(...), next: str = Form("/")):
    target = _safe_next(next)
    form = {"mode": "login", "next": target, "username": username}
    retry_after = AUTH_ATTEMPTS.hit(_client_ip(request))
    if retry_after is not None:
        return _retry_page(request, form, status=429, error=TOO_MANY_ATTEMPTS,
                           retry_after=retry_after)
    conn = _db()
    try:
        try:
            user = auth.authenticate(conn, username, password)
        except auth.AuthBusy as exc:
            return _retry_page(request, form, status=503, error=str(exc),
                               retry_after=BUSY_RETRY_SECONDS)
        except auth.AuthError as exc:
            return _page(request, "login.html", {**form, "error": str(exc)}, status=401)

        token = auth.start_session(
            conn, user,
            user_agent=request.headers.get("user-agent", ""),
            ip=_client_ip(request),
        )
        response = RedirectResponse(target, status_code=303)
        _set_session_cookie(response, token)
        return response
    finally:
        conn.close()


@router.get("/register", response_class=HTMLResponse)
def register_form(request: Request, invite: str = ""):
    return _page(request, "login.html", {"mode": "register", "invite": invite})


@router.post("/register")
def register_submit(request: Request, username: str = Form(...),
                    password: str = Form(...), invite: str = Form(...)):
    form = {"mode": "register", "username": username, "invite": invite}
    retry_after = AUTH_ATTEMPTS.hit(_client_ip(request))
    if retry_after is not None:
        return _retry_page(request, form, status=429, error=TOO_MANY_ATTEMPTS,
                           retry_after=retry_after)
    conn = _db()
    try:
        try:
            user = auth.register(conn, username, password, invite)
        except auth.AuthBusy as exc:
            return _retry_page(request, form, status=503, error=str(exc),
                               retry_after=BUSY_RETRY_SECONDS)
        except auth.AuthError as exc:
            return _page(request, "login.html", {**form, "error": str(exc)}, status=400)

        token = auth.start_session(
            conn, user,
            user_agent=request.headers.get("user-agent", ""),
            ip=_client_ip(request),
        )
        response = RedirectResponse("/account", status_code=303)
        _set_session_cookie(response, token)
        return response
    finally:
        conn.close()


@router.post("/logout")
def logout(request: Request):
    conn = _db()
    try:
        auth.end_session(conn, request.cookies.get(auth.SESSION_COOKIE))
    finally:
        conn.close()
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    return response


def _render_account(request, conn, user, *, new_token=None, new_invite=None):
    from ..live.service import list_my_sessions

    response = _page(request, "account.html", {
        "user": user,
        "quota": auth.quota_state(conn, user),
        "devices": auth.list_device_tokens(conn, user),
        "invites": _my_invites(conn, user),
        "live_sessions": list_my_sessions(conn, user_id=user.id),
        "new_token": new_token,
        "new_invite": new_invite,
    })
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@router.get("/account", response_class=HTMLResponse)
def account_page(request: Request):
    conn = _db()
    try:
        user = current_user(request, conn)
        if not user:
            return RedirectResponse("/login?next=/account", status_code=303)
        return _render_account(request, conn, user)
    finally:
        conn.close()


def _my_invites(conn, user) -> list[dict]:
    return [dict(r) for r in conn.execute(
        """SELECT code, used_by, created_at, expires_at FROM invite_code
           WHERE created_by = ? ORDER BY created_at DESC LIMIT 20""",
        (user.id,),
    )]


@router.post("/account/device")
def new_device_token(request: Request, label: str = Form("")):
    conn = _db()
    try:
        user = current_user(request, conn)
        if not user:
            return RedirectResponse("/login", status_code=303)
        token = auth.issue_device_token(conn, user, label)
        # 明文只在这一次回显，之后库里只有哈希
        return _render_account(request, conn, user, new_token=token)
    finally:
        conn.close()


@router.post("/account/device/{token_id}/revoke")
def revoke_device(request: Request,
                  token_id: Annotated[int, Path(ge=1, le=MAX_DB_INT)]):
    conn = _db()
    try:
        user = current_user(request, conn)
        if not user:
            return RedirectResponse("/login", status_code=303)
        auth.revoke_device_token(conn, user, token_id)
        return RedirectResponse("/account", status_code=303)
    finally:
        conn.close()


@router.post("/account/invite")
def new_invite(request: Request):
    conn = _db()
    try:
        user = current_user(request, conn)
        if not user:
            return RedirectResponse("/login", status_code=303)
        # 只有管理员能发码，否则任何人注册后都能无限拉人，邀请制失去意义
        if not user.is_admin:
            return RedirectResponse("/account", status_code=303)
        code = auth.create_invite(conn, created_by=user.id)
        return _render_account(request, conn, user, new_invite=code)
    finally:
        conn.close()

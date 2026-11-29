"""登录 / 注册 / 账号页 的路由。

Cookie 设置说明（三个属性缺一不可）：
  HttpOnly  —— JS 读不到，XSS 也偷不走会话
  Secure    —— 只走 HTTPS，站点本来就全站 HTTPS
  SameSite=Lax —— 跨站 POST 带不上 Cookie，挡掉大部分 CSRF；
                  同时保留从外部链接点进来仍是登录态的体验
"""

from __future__ import annotations

import logging
import os

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import auth
from ..db import connect, ensure_schema
from .i18n import templates

logger = logging.getLogger(__name__)

router = APIRouter()

#: 本地开发（http://127.0.0.1）下 Secure Cookie 不会被浏览器保存，
#: 只有这种场景才允许关掉，线上必须为 True。
SECURE_COOKIES = os.environ.get("WT_INSECURE_COOKIES", "") != "1"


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
    conn = _db()
    try:
        try:
            user = auth.authenticate(conn, username, password)
        except auth.AuthError as exc:
            return _page(request, "login.html",
                         {"mode": "login", "next": target, "error": str(exc),
                          "username": username}, status=401)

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
    conn = _db()
    try:
        try:
            user = auth.register(conn, username, password, invite)
        except auth.AuthError as exc:
            return _page(request, "login.html",
                         {"mode": "register", "error": str(exc),
                          "username": username, "invite": invite}, status=400)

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
def revoke_device(request: Request, token_id: int):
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

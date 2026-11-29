"""应用入口：网站 + JSON 接口。

单进程即可对外服务 —— 没有 MariaDB、没有 Redis、没有独立 worker。
定时刷新由进程内的后台线程做（app.scheduler）。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import logging
import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles

from ..catalog import ensure_columns
from ..config import public_base_url
from ..db import DEFAULT_TTL_HOURS, connect, freshness, init_schema
from ..web import queries
from ..web.accounts_routes import current_user, router as accounts_router
from ..web.i18n import LOCALE_COOKIE, explicit_locale, get_locale
from ..web.site import (
    UserIdPath,
    get_client,
    may_fetch,
    note_fetch,
    refresh_if_stale,
    router as web_router,
)
from .live import router as live_router, validate_live_auth_config
from .lookup import router as lookup_router
from ..lookup.auth import validate_lookup_auth_config

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def _startup() -> None:
    if (
        os.environ.get("WT_LIVE_API_KEY")
        or os.environ.get("WT_LIVE_AUTH_DISABLED") == "1"
        or not os.environ.get("WT_LOOKUP_API_KEYS", "").strip()
    ):
        validate_live_auth_config()
    validate_lookup_auth_config()
    conn = connect()
    init_schema(conn)
    ensure_columns(conn)
    from ..auth import ensure_admin, purge_expired_sessions
    created = ensure_admin(conn)
    if created:
        logging.getLogger(__name__).info("已创建管理员")
    purge_expired_sessions(conn)
    conn.close()
    from ..live.fetcher import start_live_fetch_worker
    from ..lookup.worker import start_lookup_worker
    from ..scheduler import start_background_refresh
    start_live_fetch_worker()
    start_lookup_worker()
    start_background_refresh()


def _shutdown() -> None:
    from ..live.fetcher import stop_live_fetch_worker
    from ..lookup.worker import stop_lookup_worker

    stop_live_fetch_worker()
    stop_lookup_worker()


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    _startup()
    try:
        yield
    finally:
        _shutdown()


app = FastAPI(title="水表鸡", version="1.0.0", docs_url="/api/docs", lifespan=_lifespan)

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
@app.middleware("http")
async def no_cache_html(request, call_next):
    """页面本身绝不缓存，静态资源照旧走长缓存。

    Starlette 默认不发 Cache-Control，浏览器会对 HTML 施加启发式缓存
    （常见是按 Last-Modified 距今时长的 10%）。于是模板改了之后用户仍拿到
    旧页面 —— 旧 HTML 里没有新按钮，表现就是"按钮点不动"。
    静态资源不受影响：它们的 URL 里带内容哈希，变了就是新 URL。
    """
    response = await call_next(request)
    ctype = response.headers.get("content-type", "")
    if ctype.startswith("text/html"):
        response.headers.setdefault("Cache-Control", "no-cache, must-revalidate")
        response.headers["Content-Language"] = get_locale(request)
        response.headers.add_vary_header("Accept-Language, Cookie")
    chosen = explicit_locale(request)
    if chosen is not None and (ctype.startswith("text/html") or response.status_code in {301, 302, 303, 307, 308}):
        is_https = public_base_url(request).startswith("https://")
        response.set_cookie(LOCALE_COOKIE, chosen, max_age=365 * 24 * 60 * 60,
                            httponly=True, secure=is_https, samesite="lax")
    return response


app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")
app.include_router(accounts_router)
app.include_router(web_router)
app.include_router(live_router)
app.include_router(lookup_router)


# ---------------------------------------------------------------- JSON 接口

@app.get("/api/health")
def health() -> dict:
    conn = connect()
    try:
        players = conn.execute(
            "SELECT COUNT(*) FROM user WHERE datetime IS NOT NULL"
        ).fetchone()[0]
        rows = conn.execute("SELECT COUNT(*) FROM unit_stat").fetchone()[0]
        return {"ok": True, "players": players, "unit_stat_rows": rows,
                "ttl_hours": DEFAULT_TTL_HOURS}
    finally:
        conn.close()


@app.get("/api/pool")
def pool_status(request: Request) -> list[dict]:
    conn = connect()
    try:
        user = current_user(request, conn)
    finally:
        conn.close()
    if not user:
        raise HTTPException(status_code=401, detail="需要登录")
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    try:
        return get_client().pool.status()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="号池不可用") from exc


@app.get("/api/players/{userid}")
def player_json(request: Request, userid: UserIdPath, refresh: bool = False) -> dict:
    conn = connect()
    try:
        if refresh:
            allowed = may_fetch(request, conn)
            state = refresh_if_stale(conn, userid, may_fetch=allowed)
            if state.get("fetched"):
                note_fetch(request, conn)
        else:
            state = freshness(conn, userid)
        header = queries.player_header(conn, userid)
        if header is None or header["nickname"] is None:
            raise HTTPException(status_code=404, detail="没有该玩家的数据")
        return {
            "player": header,
            "freshness": state,
            "modes": queries.mode_totals(conn, userid),
            "vehicles": queries.vehicles(conn, userid),
            "modifications": queries.modification_progress(conn, userid),
        }
    finally:
        conn.close()


@app.get("/api/players/{userid}/history")
def player_history(userid: UserIdPath) -> dict:
    conn = connect()
    try:
        return queries.history(conn, userid)
    finally:
        conn.close()


@app.get("/api/ai/models")
def ai_models(request: Request) -> dict:
    """Return the configured model list to signed-in users."""
    from ..ai import models as ai_models_mod

    conn = connect()
    try:
        if current_user(request, conn) is None:
            raise HTTPException(status_code=401, detail="需要登录")
    finally:
        conn.close()

    available = ai_models_mod.available_models()
    return {
        "default": ai_models_mod.DEFAULT_MODEL,
        "models": [{"id": m, "label": ai_models_mod.describe(m)} for m in available],
    }

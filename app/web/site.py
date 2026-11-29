"""网站路由。服务端渲染，无构建步骤。

核心行为：访问玩家页时按 6 小时 TTL 判断要不要重新去 Gaijin 抓
（见 app.db.freshness）。新鲜就直接读库，过期就抓完再渲染。
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import threading
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi import Path as PathParam
from fastapi.responses import HTMLResponse, RedirectResponse

from ..accounts.pool import NoAccountAvailable
from ..db import (
    DEFAULT_TTL_HOURS,
    MAX_DB_INT,
    connect,
    ensure_schema,
    freshness,
    mark_failure,
    parse_userid,
)
from ..ingest.extract import extract
from ..ingest.store import Store
from . import analysis, charts, queries
from .i18n import get_locale, templates, translate

logger = logging.getLogger(__name__)

router = APIRouter()

#: 路径里的 userid：超出 SQLite 整数范围时返回 422，而不是查询时 OverflowError 变成 500
UserIdPath = Annotated[int, PathParam(ge=1, le=MAX_DB_INT)]


def _asset_version() -> str:
    """静态资源指纹，取 css/js 内容哈希。

    Cloudflare 默认给 .css/.js 缓存 4 小时。把哈希拼进 URL，内容一变 URL 就变，
    CDN 自然当成新资源，不必手动清缓存。
    """
    import hashlib
    digest = hashlib.sha1()
    static_dir = Path(__file__).parent / "static"
    for name in sorted(("app.css", "app.js", "live.css", "live.js")):
        path = static_dir / name
        if path.exists():
            digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


ASSET_VERSION = _asset_version()


@router.get("/healthz", include_in_schema=False)
def healthz() -> dict:
    return {"ok": True, "assets": ASSET_VERSION}


#: 抓取客户端按需构造 —— 没配 accounts.yaml 时网站仍能只读浏览
_client = None
_client_lock = threading.Lock()


def _build_client():
    from ..accounts.pool import get_shared_pool
    from ..config import settings
    from ..gaijin.client import CharClient

    return CharClient(get_shared_pool(settings.accounts_file))


def get_client():
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = _build_client()
    return _client


#: 应急后门。用户体系上线后一般留空；忘掉密码或数据库出问题时能救场。
ADMIN_TOKEN = os.environ.get("WT_ADMIN_TOKEN", "").strip()


def current_user(request: Request, conn):
    """当前登录用户，未登录返回 None。"""
    from .. import auth
    return auth.session_user(conn, request.cookies.get(auth.SESSION_COOKIE))


def may_fetch(request: Request, conn=None) -> bool:
    """这个请求是否有权消耗号池去 Gaijin 抓数据。

    **默认拒绝**。抓取会用真实战雷账号打 Gaijin 接口，匿名可触发等于
    开放代理，会被脚本枚举烧光配额并导致封号。

    放行条件（任一）：
      - 有有效会话，且今日配额未用尽（管理员不计配额）
      - 携带应急管理员令牌
    """
    if ADMIN_TOKEN:
        supplied = (request.cookies.get("wt_admin")
                    or request.query_params.get("admin", ""))
        if supplied and secrets.compare_digest(supplied, ADMIN_TOKEN):
            return True

    if conn is None:
        return False
    from .. import auth
    user = current_user(request, conn)
    if user is None:
        return False
    if user.is_admin:
        return True
    return auth.quota_state(conn, user)["left"] > 0


def note_fetch(request: Request, conn) -> None:
    """抓取成功后扣一次配额。管理员和应急令牌不计。"""
    from .. import auth
    user = current_user(request, conn)
    if user is None or user.is_admin:
        return
    try:
        auth.consume_quota(conn, user)
    except auth.QuotaExceeded:
        # 闸门已经在 may_fetch 拦过，这里只可能是并发下的边界情况
        logger.info("用户 %s 配额在并发下超限", user.username)


def db():
    """请求用的连接。建表/迁移在启动时做；这里只读一下结构版本，不拿写锁。"""
    conn = connect()
    ensure_schema(conn)
    return conn


def refresh_if_stale(conn, userid: int, *, may_fetch: bool = False) -> dict:
    """TTL 到期就重抓。抓取失败不影响展示已有数据。

    **may_fetch 默认 False，这是安全边界不是性能开关。**

    抓取会消耗号池里的真实战雷账号去打 Gaijin 接口。如果匿名访客也能触发，
    任何人写个 `for i in range(1, 99999999): GET /p/{i}` 就能把号池配额烧光，
    并让 Gaijin 看到这几个账号在高频枚举用户 —— 后果是封号。
    所以匿名请求只读库内已有数据，查不到就是查不到；
    只有通过身份校验的调用方（登录用户、配套客户端）才允许把 may_fetch 打开。
    """
    state = freshness(conn, userid)
    if not state["stale"]:
        return {**state, "fetched": False}
    if not may_fetch:
        return {**state, "fetched": False, "fetch_blocked": True,
                "reason": state["reason"] + "；匿名访问不触发抓取"}

    attempted = False
    try:
        client = get_client()
        attempted = True
        root = client.fetch_userstat(userid)
        Store(conn).save(extract(root))
        logger.info("userid=%s 已刷新（%s）", userid, state["reason"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("userid=%s 刷新失败：%s", userid, exc)
        # 号池/配置问题不算玩家的连续失败，只进基础退避
        mark_failure(conn, userid, str(exc),
                     count=attempted and not isinstance(exc, NoAccountAvailable))
    return {**freshness(conn, userid), "fetched": attempted}


@router.get("/", response_class=HTMLResponse)
def home(request: Request):
    conn = db()
    try:
        return templates.TemplateResponse(request, "index.html", {
            "page": "home", "v": ASSET_VERSION, "user": current_user(request, conn),
            "q": None, "results": None,
            "remote": None, "remote_error": None,
            "players": queries.known_players(conn, limit=30),
        })
    finally:
        conn.close()


@router.get("/search", response_class=HTMLResponse)
def search(request: Request, q: str = ""):
    conn = db()
    try:
        term = q.strip()
        # 纯数字直接当 userid 跳转，走「没有就抓」的路径
        userid = parse_userid(term)
        if userid is not None:
            return RedirectResponse(f"/p/{userid}", status_code=303)

        # 库内已有的先出（瞬时），再问 Gaijin 要前缀候选。
        # 两边分开展示：库内的点进去直接看数据，Gaijin 的点进去才触发抓取。
        local = queries.search_players(conn, term)
        known = {r["id"] for r in local}
        remote, remote_error = [], None
        if term and may_fetch(request, conn):
            try:
                remote = [r for r in get_client().search_by_nick(term, limit=25)
                          if r["userid"] not in known]
            except Exception as exc:  # noqa: BLE001
                logger.warning("昵称搜索失败：%s", exc)
                remote_error = str(exc)
        elif term:
            remote_error = "ANON"

        return templates.TemplateResponse(request, "index.html", {
            "page": "home", "v": ASSET_VERSION, "user": current_user(request, conn), "q": term,
            "results": local,
            "remote": remote,
            "remote_error": remote_error,
            "players": None,
        })
    finally:
        conn.close()


@router.get("/p/{userid}", response_class=HTMLResponse)
def player(request: Request, userid: UserIdPath, mode: str = "historical"):
    conn = db()
    try:
        allowed = may_fetch(request, conn)
        state = refresh_if_stale(conn, userid, may_fetch=allowed)
        if state.get("fetched"):
            note_fetch(request, conn)
        header = queries.player_header(conn, userid)
        if header is None or header["nickname"] is None:
            return templates.TemplateResponse(request, "index.html", {
                "page": "home", "v": ASSET_VERSION, "user": current_user(request, conn), "q": str(userid),
                "results": [], "remote": None, "remote_error": None, "players": None,
            }, status_code=404)

        totals = queries.mode_totals(conn, userid)
        rows = queries.vehicles(conn, userid)
        heat_mode = mode if mode in queries.MODES else "historical"
        return templates.TemplateResponse(request, "player.html", {
            "page": "player", "v": ASSET_VERSION, "user": current_user(request, conn),
            "header": header,
            "fresh": state,
            "ttl_hours": DEFAULT_TTL_HOURS,
            "totals": totals,
            "total_spawns": sum(t["spawns"] for t in totals) or 0,
            "vehicles": rows,
            "facets": queries.vehicle_facets(rows),
            # 模式也做成筛选项，和兵种/等级/国籍用同一套勾选 UI
            "modes_facet": [{"value": t["label"], "count": t["vehicles"]} for t in totals],
            "max_spawns": max((r["spawns"] for r in rows), default=0),
            "mods": queries.modification_progress(conn, userid),
            "trend": charts.winrate_trend(
                queries.history(conn, userid), translate(get_locale(request), "各模式胜率随时间变化"),
            ),
            # 热力图和兵种战力都按单一模式统计 —— 三个模式的 BR 和打法差异太大，
            # 混在一起算出来的格子没有解释力
            "heat_mode": heat_mode,
            "heat": analysis.heatmap(conn, userid, heat_mode),
            "classes": analysis.class_breakdown(conn, userid, heat_mode),
            "nations": analysis.nation_breakdown(conn, userid),
            "top": analysis.top_vehicles(conn, userid, heat_mode),
            "modes": [{"mode": m, "label": queries.MODE_LABEL[m]} for m in queries.MODES],
            "q": None,
        })
    finally:
        conn.close()


#: 只对**已存在且当前用户有权看**的会话出页面 —— 否则任何人枚举 /live/m_xxx
#: 都能拿到一张空壳页或探测出「这个 id 存不存在／归属是谁」，也让搜索引擎
#: 收录出一堆死页面。形状不合法的直接 404，连库都不查；未登录一律先跳登录。
LIVE_SESSION_ID = re.compile(r"m_[A-Za-z0-9_-]{8,64}")


@router.get("/live", response_class=HTMLResponse)
def live_index(request: Request):
    """正在进行的对局。上锁的只有房主自己看得到。"""
    conn = db()
    try:
        user = current_user(request, conn)
        if user is None:
            return RedirectResponse("/login?next=/live", status_code=303)
        from ..live.service import list_live
        return templates.TemplateResponse(request, "live_index.html", {
            "page": "live", "v": ASSET_VERSION, "user": user, "q": None,
            "sessions": list_live(conn, viewer_user_id=user.id),
        })
    finally:
        conn.close()


@router.get("/live/{session_id}", response_class=HTMLResponse)
def live_session(request: Request, session_id: str):
    """实时对局观战页。数据由 live.js 走 SSE 拉，页面只做壳。"""
    conn = db()
    try:
        user = current_user(request, conn)
        if user is None:
            return RedirectResponse(
                f"/login?next=/live/{session_id}", status_code=303
            )
        if LIVE_SESSION_ID.fullmatch(session_id) is None:
            return _live_not_found(request, conn, user)
        from ..live.service import can_view
        row = conn.execute(
            "SELECT owner_user_id, visibility FROM live_session WHERE id = ?",
            (session_id,),
        ).fetchone()
        if row is None or not can_view(row, user.id):
            return _live_not_found(request, conn, user)
        return templates.TemplateResponse(request, "live.html", {
            "page": "live", "v": ASSET_VERSION, "user": user, "q": None,
            "session_id": session_id,
            "is_owner": row["owner_user_id"] == user.id,
            "visibility": row["visibility"],
        })
    finally:
        conn.close()


@router.post("/live/{session_id}/visibility")
def set_live_visibility(request: Request, session_id: str,
                        visibility: str = Form(...)):
    """房主切换上锁。

    刻意用 POST：会话 cookie 是 SameSite=Lax，跨站 POST 带不上 cookie，
    这就是这个开关的 CSRF 防护。写成 GET 会把它丢掉。
    """
    if visibility not in {"members", "private"}:
        raise HTTPException(status_code=400, detail="可见性取值非法")
    conn = db()
    try:
        user = current_user(request, conn)
        if user is None:
            return RedirectResponse(
                f"/login?next=/live/{session_id}", status_code=303
            )
        row = conn.execute(
            "SELECT owner_user_id FROM live_session WHERE id = ?", (session_id,)
        ).fetchone()
        if row is None or row["owner_user_id"] != user.id:
            raise HTTPException(status_code=404, detail="实时对局不存在")
        conn.execute(
            "UPDATE live_session SET visibility = ? WHERE id = ?",
            (visibility, session_id),
        )
        return RedirectResponse(f"/live/{session_id}", status_code=303)
    finally:
        conn.close()


def _live_not_found(request, conn, user):
    return templates.TemplateResponse(request, "index.html", {
        "page": "home", "v": ASSET_VERSION, "user": user, "q": None,
        "results": [], "remote": None, "remote_error": None, "players": None,
    }, status_code=404)


@router.get("/leaderboard", response_class=HTMLResponse)
def leaderboard(request: Request, mode: str = "historical",
                unit: str = "",
                min_spawns: Annotated[int, Query(ge=0, le=1_000_000_000)] = 20):
    conn = db()
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM user WHERE datetime IS NOT NULL"
        ).fetchone()[0]
        return templates.TemplateResponse(request, "leaderboard.html", {
            "page": "leaderboard", "v": ASSET_VERSION, "user": current_user(request, conn),
            "mode": mode, "unit": unit.strip(), "min_spawns": min_spawns,
            "player_count": count,
            "modes": [{"mode": m, "label": queries.MODE_LABEL[m]} for m in queries.MODES],
            "rows": queries.vehicle_leaderboard(
                conn, unit.strip() or None, mode, min_spawns
            ),
            "q": None,
        })
    finally:
        conn.close()


@router.get("/compare", response_class=HTMLResponse)
def compare(request: Request,
            a: str = Query("", description="玩家 A 的 userid"),
            b: str = Query("", description="玩家 B 的 userid")):
    conn = db()
    try:
        ctx = {"page": "compare", "v": ASSET_VERSION, "user": current_user(request, conn), "a": a, "b": b, "pair": None,
               "modes": [], "shared": [], "error": None, "q": None}

        userid_a, userid_b = parse_userid(a), parse_userid(b)
        if userid_a is None or userid_b is None:
            if a or b:
                ctx["error"] = translate(get_locale(request), "两边都要填 userid（纯数字）")
            return templates.TemplateResponse(request, "compare.html", ctx)

        sides = {}
        for key, value in (("a", userid_a), ("b", userid_b)):
            state = refresh_if_stale(conn, value, may_fetch=may_fetch(request, conn))
            if state.get("fetched"):
                note_fetch(request, conn)
            header = queries.player_header(conn, value)
            if header is None or header["nickname"] is None:
                ctx["error"] = translate(get_locale(request), "userid {userid} 没有数据", userid=value)
                return templates.TemplateResponse(request, "compare.html", ctx)
            sides[key] = {
                "header": header,
                "totals": {t["mode"]: t for t in queries.mode_totals(conn, value)},
                "vehicles": {(v["unit"], v["mode"]): v
                             for v in queries.vehicles(conn, value, limit=2000)},
            }

        ctx["pair"] = sides
        ctx["modes"] = _mode_comparison(sides)
        ctx["shared"] = _shared_vehicles(sides)
        return templates.TemplateResponse(request, "compare.html", ctx)
    finally:
        conn.close()


def _fmt(value) -> str:
    if value is None:
        return "—"
    return f"{value:,}" if isinstance(value, int) else str(value)


def _mode_comparison(sides: dict) -> list[dict]:
    """逐模式的指标对照。差值按「A 减 B」，并标出谁更好。"""
    metrics = [
        ("winrate", "胜率 %", True),
        ("spawns", "出击", True),
        ("kd", "K/D", True),
        ("kills", "击杀", True),
        ("deaths", "死亡", False),   # 越少越好
        ("vehicles", "载具数", True),
    ]
    out = []
    for mode in queries.MODES:
        ta = sides["a"]["totals"].get(mode)
        tb = sides["b"]["totals"].get(mode)
        if not ta and not tb:
            continue
        rows = []
        for key, label, higher_better in metrics:
            va = (ta or {}).get(key)
            vb = (tb or {}).get(key)
            better = ""
            diff = "—"
            if isinstance(va, (int, float)) and isinstance(vb, (int, float)):
                delta = round(va - vb, 2)
                diff = f"{'+' if delta > 0 else ''}{delta:,}"
                if delta:
                    wins_a = (delta > 0) if higher_better else (delta < 0)
                    better = "a" if wins_a else "b"
            rows.append({"label": label, "a": _fmt(va), "b": _fmt(vb),
                         "diff": diff, "better": better})
        out.append({"mode": mode, "label": queries.MODE_LABEL[mode],
                    "short": queries.MODE_SHORT[mode], "rows": rows})
    return out


def _shared_vehicles(sides: dict, limit: int = 60) -> list[dict]:
    common = sides["a"]["vehicles"].keys() & sides["b"]["vehicles"].keys()
    shared = [
        {"unit": unit, "mode": mode,
         "a": sides["a"]["vehicles"][(unit, mode)],
         "b": sides["b"]["vehicles"][(unit, mode)]}
        for unit, mode in common
    ]
    shared.sort(key=lambda s: s["a"]["spawns"] + s["b"]["spawns"], reverse=True)
    return shared[:limit]

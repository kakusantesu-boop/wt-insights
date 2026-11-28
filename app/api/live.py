from __future__ import annotations

import asyncio
import logging
import json
import os
import time

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import StreamingResponse

from ..db import connect
from ..live import service
from ..live.fetcher import queue_live_session
from ..live.schemas import CreateSessionRequest, RosterRequest

router = APIRouter(prefix="/api/v1/live", tags=["live"])


def validate_live_auth_config() -> None:
    """启动期检查。

    上报只认设备令牌，不再有共享 key，因此这里没有必需的环境变量。
    缺配置绝不抛异常 —— 曾经因为缺一个环境变量让整个 uvicorn 起不来，
    连不需要鉴权的公开查询页也一起挂掉。

    本地开发提醒：`WT_LIVE_AUTH_DISABLED=1` 时 `_require_writer` 返回的
    owner_user_id 是 `0`，写库时 `owner_user_id or None` 会把它存成
    NULL——也就是本地随手建的对局对谁都不可见（can_view 里无主局一律拒绝），
    `/live` 列表也不会列出来。第一次在本地关鉴权调试的人容易把这个当成 bug。
    """
    if os.environ.get("WT_LIVE_AUTH_DISABLED") == "1":
        logging.getLogger(__name__).warning(
            "WT_LIVE_AUTH_DISABLED=1 —— 上报接口已关闭鉴权，仅供本地测试"
        )


DEVICE_TOKEN_PREFIX = "wtd_"


def _require_writer(authorization: str | None = Header(default=None)) -> int:
    """上报接口的写权限，返回房主 user_id。

    只认按人签发、可单独吊销的设备令牌：共享 key 无法回答「这局是谁的」，
    而归属正是上锁和列表的前提。
    """
    if os.environ.get("WT_LIVE_AUTH_DISABLED") == "1":
        return 0

    prefix = "Bearer "
    supplied = (authorization[len(prefix):]
                if authorization and authorization.startswith(prefix) else "")
    if not supplied.startswith(DEVICE_TOKEN_PREFIX):
        raise HTTPException(
            status_code=401,
            detail="需要设备令牌（在 /account 生成）",
        )

    from ..auth import device_user
    from ..db import connect
    conn = connect()
    try:
        user = device_user(conn, supplied)
    finally:
        conn.close()
    if user is None:
        raise HTTPException(status_code=401, detail="设备令牌无效或已被吊销")
    return user.id


def _require_owner(conn, session_id: str, user_id: int) -> None:
    """不是自己的 session 一律当作不存在。"""
    row = conn.execute(
        "SELECT owner_user_id FROM live_session WHERE id = ?", (session_id,)
    ).fetchone()
    if row is None or (user_id != 0 and row["owner_user_id"] != user_id):
        raise HTTPException(status_code=404, detail=f"实时对局不存在: {session_id}")


def _not_found(exc: service.LiveSessionNotFound) -> HTTPException:
    return HTTPException(status_code=404, detail=f"实时对局不存在: {exc}")


def _viewer_user_id(request: Request) -> int | None:
    """读入口的当前登录用户 —— JSON 与 SSE 共用同一份判断。"""
    from ..web.site import current_user
    conn = connect()
    try:
        user = current_user(request, conn)
        return user.id if user else None
    finally:
        conn.close()


@router.post("/sessions", status_code=201)
def create_live_session(
    payload: CreateSessionRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict:
    owner_user_id = _require_writer(authorization)
    conn = connect()
    try:
        result, created = service.create_session(
            conn,
            client_session_id=payload.client_session_id,
            domain=payload.battle.domain,
            mode=payload.battle.mode,
            map_name=payload.battle.map_name,
            device_id=payload.device_id,
            companion_version=payload.companion_version,
            owner_user_id=owner_user_id,
            detection=(
                {
                    **(payload.detection.model_dump() if payload.detection else {}),
                    **({"detected_at": payload.detected_at} if payload.detected_at else {}),
                }
                or None
            ),
        )
        _require_owner(conn, result["session_id"], owner_user_id)
        base = str(request.base_url).rstrip("/")
        return {
            "session_id": result["session_id"],
            "state": result["state"],
            "viewer_url": f"{base}/live/{result['session_id']}",
            "heartbeat_interval_seconds": 10,
            "created": created,
        }
    finally:
        conn.close()


@router.post("/sessions/{session_id}/heartbeat")
def live_heartbeat(
    session_id: str, authorization: str | None = Header(default=None)
) -> dict:
    owner_user_id = _require_writer(authorization)
    conn = connect()
    try:
        _require_owner(conn, session_id, owner_user_id)
        try:
            result = service.heartbeat(conn, session_id)
            queue_live_session(session_id)
            return result
        except service.LiveSessionNotFound as exc:
            raise _not_found(exc) from exc
    finally:
        conn.close()


@router.put("/sessions/{session_id}/roster")
def put_live_roster(
    session_id: str,
    payload: RosterRequest,
    authorization: str | None = Header(default=None),
) -> dict:
    owner_user_id = _require_writer(authorization)
    conn = connect()
    try:
        _require_owner(conn, session_id, owner_user_id)
        try:
            result, changed = service.submit_roster(
                conn,
                session_id,
                revision=payload.revision,
                teams={
                    "friendly": [p.model_dump() for p in payload.teams.friendly],
                    "enemy": [p.model_dump() for p in payload.teams.enemy],
                },
                roster_hash=payload.roster_hash,
                provider=payload.provider,
                captured_at=payload.captured_at,
                battle=payload.battle.model_dump() if payload.battle else None,
            )
            result["changed"] = changed
            queue_live_session(session_id)
            return result
        except service.LiveSessionNotFound as exc:
            raise _not_found(exc) from exc
        except service.RosterConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    finally:
        conn.close()


@router.post("/sessions/{session_id}/end")
def finish_live_session(
    session_id: str, authorization: str | None = Header(default=None)
) -> dict:
    owner_user_id = _require_writer(authorization)
    conn = connect()
    try:
        _require_owner(conn, session_id, owner_user_id)
        try:
            return service.end_session(conn, session_id)
        except service.LiveSessionNotFound as exc:
            raise _not_found(exc) from exc
    finally:
        conn.close()


@router.get("/sessions/{session_id}")
def get_live_session(session_id: str, request: Request) -> dict:
    viewer = _viewer_user_id(request)
    if viewer is None:
        raise HTTPException(status_code=401, detail="需要登录")
    conn = connect()
    try:
        try:
            return service.snapshot(conn, session_id, viewer_user_id=viewer)
        except service.LiveSessionNotFound as exc:
            raise _not_found(exc) from exc
    finally:
        conn.close()


def _sse(event: str, snapshot: dict) -> str:
    body = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
    return f"id: {snapshot['version']}\nevent: {event}\ndata: {body}\n\n"


@router.get("/sessions/{session_id}/events")
async def live_events(session_id: str, request: Request) -> StreamingResponse:
    viewer = _viewer_user_id(request)
    if viewer is None:
        raise HTTPException(status_code=401, detail="需要登录")

    # SSE 一旦开始推流，响应头（含状态码）就已经落定为 200 —— 流内部再拒绝
    # 也改不了 HTTP 状态码，只能在真正开始推流前先做一次和 JSON 接口一致的判断。
    conn = connect()
    try:
        try:
            service.snapshot(conn, session_id, viewer_user_id=viewer)
        except service.LiveSessionNotFound as exc:
            raise _not_found(exc) from exc
    finally:
        conn.close()

    async def stream():
        conn = connect()
        last_version = -1
        last_writer_state = None
        heartbeat_at = time.monotonic()
        try:
            while not await request.is_disconnected():
                try:
                    current = service.snapshot(
                        conn, session_id, viewer_user_id=viewer
                    )
                except service.LiveSessionNotFound:
                    yield "event: error\ndata: {\"detail\":\"not found\"}\n\n"
                    return
                writer_state = current.get("writer", {}).get("state")
                if (
                    current["version"] != last_version
                    or writer_state != last_writer_state
                ):
                    event = "ended" if current["state"] == "ended" else "snapshot"
                    yield _sse(event, current)
                    last_version = current["version"]
                    last_writer_state = writer_state
                    if event == "ended":
                        return
                if time.monotonic() - heartbeat_at >= 15:
                    yield ": heartbeat\n\n"
                    heartbeat_at = time.monotonic()
                await asyncio.sleep(1)
        finally:
            conn.close()

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )

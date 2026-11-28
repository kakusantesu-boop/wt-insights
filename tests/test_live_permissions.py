"""读权限矩阵。

三个入口（HTML 页 / JSON 快照 / SSE 流）必须给出同一个答案 —— 漏掉
任何一个都不会报错，只会静默泄露。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.db as db_module  # noqa: E402
from app import auth as user_auth  # noqa: E402
from app.api.live import router as live_router  # noqa: E402
from app.db import connect, init_schema  # noqa: E402
from app.live import service  # noqa: E402
from app.web.accounts_routes import router as accounts_router  # noqa: E402
from app.web.site import router as site_router  # noqa: E402


@pytest.fixture
def world(tmp_path, monkeypatch):
    # 会话 Cookie 默认带 Secure，而 TestClient 走 http://testserver ——
    # 不关掉的话 cookie 根本不会被存下，"已登录"的用例会静默地以匿名身份跑。
    monkeypatch.setattr("app.web.accounts_routes.SECURE_COOKIES", False)

    path = tmp_path / "perm.sqlite3"
    conn = connect(path)
    init_schema(conn)
    owner = user_auth.register(conn, "owner", "pw-owner-12345",
                               user_auth.create_invite(conn))
    other = user_auth.register(conn, "other", "pw-other-12345",
                               user_auth.create_invite(conn))
    open_session, _ = service.create_session(
        conn, client_session_id="c-open", domain="ground",
        mode="historical", owner_user_id=owner.id)
    locked, _ = service.create_session(
        conn, client_session_id="c-locked", domain="ground",
        mode="historical", owner_user_id=owner.id)
    conn.execute("UPDATE live_session SET visibility='private' WHERE id=?",
                 (locked["session_id"],))
    orphan, _ = service.create_session(
        conn, client_session_id="c-orphan", domain="ground",
        mode="historical", owner_user_id=0)
    conn.close()
    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", str(path))

    api = FastAPI()
    api.include_router(accounts_router)   # /login —— 没有它就登录不了
    api.include_router(live_router)
    api.include_router(site_router)
    return {
        "client": TestClient(api),
        "path": path,
        "owner": owner,
        "other": other,
        "open": open_session["session_id"],
        "locked": locked["session_id"],
        "orphan": orphan["session_id"],
    }


def _login(client, username, password):
    session = TestClient(client.app)
    session.post("/login", data={"username": username, "password": password})
    return session


@pytest.mark.parametrize(
    "who,which,expected",
    [
        ("owner", "open", 200),
        ("owner", "locked", 200),      # 房主看得到自己上锁的局
        ("other", "open", 200),        # members：登录用户可见
        ("other", "locked", 404),      # 上锁：对别人就是不存在
        ("anon", "open", 303),         # 未登录跳登录
        ("anon", "locked", 303),
        ("owner", "orphan", 404),      # 无主历史局对谁都不可见
        ("other", "orphan", 404),
    ],
)
def test_html_page_permission_matrix(world, who, which, expected) -> None:
    if who == "anon":
        client = TestClient(world["client"].app)
    else:
        client = _login(world["client"], who, f"pw-{who}-12345")
    response = client.get(f"/live/{world[which]}", follow_redirects=False)
    assert response.status_code == expected
    if expected == 303:
        assert "/login?next=" in response.headers["location"]


@pytest.mark.parametrize(
    "who,which,expected",
    [
        ("owner", "open", 200),
        ("owner", "locked", 200),
        ("other", "open", 200),
        ("other", "locked", 404),
        ("anon", "open", 401),
        ("anon", "locked", 401),
        ("owner", "orphan", 404),
        ("other", "orphan", 404),
    ],
)
def test_json_snapshot_permission_matrix(world, who, which, expected) -> None:
    if who == "anon":
        client = TestClient(world["client"].app)
    else:
        client = _login(world["client"], who, f"pw-{who}-12345")
    response = client.get(f"/api/v1/live/sessions/{world[which]}")
    assert response.status_code == expected


@pytest.mark.parametrize(
    "who,which,expected",
    [
        ("owner", "open", 200),
        ("owner", "locked", 200),      # 房主看得到自己上锁的局
        ("other", "open", 200),        # members：登录用户可见
        ("other", "locked", 404),      # 上锁：对别人就是不存在
        ("anon", "open", 401),
        ("owner", "orphan", 404),      # 无主历史局对谁都不可见
    ],
)
def test_sse_stream_permission_matrix(world, who, which, expected) -> None:
    """与 JSON 快照同一份判断（app/api/live.py 的 _viewer_user_id + can_view）。

    200 的分支不能用 `client.stream(...)` 只看头就退出：流生成器在
    `while not await request.is_disconnected()` 里循环，TestClient 关闭连接
    后仍会等生成器真正 return，对一场还在 active 的对局，这个循环不会自己
    结束，会直接挂死（已验证：单跑这个用例 45s 超时被杀）。

    这里改成先把目标会话 `end_session`，让流在发出 `ended` 事件后自然
    return，再用普通 `client.get(...)` 断言状态码——参考
    `tests/test_live_service.py` 里同样先结束会话再读 `/events` 的写法。
    `can_view`（`app/live/service.py`）判断可见性只看 `owner_user_id` 和
    `visibility`，从不看 `state`，所以「先结束会话」不会动这个矩阵真正要
    测的东西（权限判断），只是让流变成有限长度。对全部 6 格统一这么做，
    不按 `expected` 分支——单一代码路径更好验证，也顺带确认了 401/404 分支
    不受会话状态影响。`world` 由 `tmp_path` 驱动，每个参数化用例都是独立
    数据库，这里的 `end_session` 不会漏到别的用例里。
    """
    conn = connect(world["path"])
    service.end_session(conn, world[which])
    conn.close()

    if who == "anon":
        client = TestClient(world["client"].app)
    else:
        client = _login(world["client"], who, f"pw-{who}-12345")
    response = client.get(f"/api/v1/live/sessions/{world[which]}/events")
    assert response.status_code == expected


def test_live_index_lists_only_what_the_viewer_may_see(world) -> None:
    from app.live import service as live_service

    conn = connect(world["path"])
    # 心跳新鲜度：默认创建时 last_seen_at = now，视为新鲜
    mine = live_service.list_live(conn, viewer_user_id=world["owner"].id)
    theirs = live_service.list_live(conn, viewer_user_id=world["other"].id)
    conn.close()

    mine_ids = [row["session_id"] for row in mine]
    theirs_ids = [row["session_id"] for row in theirs]

    # 房主看得到自己的两局（含上锁的），且都标记为自己的
    assert world["open"] in mine_ids and world["locked"] in mine_ids
    assert all(row["is_mine"] for row in mine)
    # 别人只看得到未上锁的那局
    assert theirs_ids == [world["open"]]
    # 无主历史局谁都看不到
    assert world["orphan"] not in mine_ids + theirs_ids


def test_live_index_drops_ended_and_stale_sessions(world) -> None:
    from app.live import service as live_service

    conn = connect(world["path"])
    live_service.end_session(conn, world["open"])
    conn.execute(
        "UPDATE live_session SET last_seen_at = datetime('now','-10 minutes') "
        "WHERE id = ?", (world["locked"],))
    rows = live_service.list_live(conn, viewer_user_id=world["owner"].id)
    conn.close()

    # 结束的掉下来，心跳过期的僵尸局也掉下来
    assert rows == []


def test_list_live_sql_agrees_with_can_view(world) -> None:
    """list_live 用 SQL 复刻了一遍 can_view 的可见性判断（详情页走的是 Python
    版本的 can_view）。规则写了两份，就有漂移的风险：以后 can_view 长出新的
    拒绝条件，list_live 的 SQL 不会自动跟上，届时列表页会悄悄比详情页多显示——
    不报错，只是静默泄露。这个测试就是让那种漂移第一时间炸出来，而不是悄悄发生。
    """
    from app.live import service as live_service

    conn = connect(world["path"])
    # 覆盖 owner/other × members/private 的交叉，外加一局无主局，让两份实现
    # 有地方可以吵架。全部保持"未结束 + 心跳新鲜"（create_session 默认就是），
    # 这样 state 和心跳不参与比较，被检验的只有 visibility 规则本身。
    owner_members, _ = live_service.create_session(
        conn, client_session_id="c-owner-members", domain="ground",
        mode="historical", owner_user_id=world["owner"].id)
    owner_private, _ = live_service.create_session(
        conn, client_session_id="c-owner-private", domain="ground",
        mode="historical", owner_user_id=world["owner"].id)
    conn.execute("UPDATE live_session SET visibility='private' WHERE id=?",
                 (owner_private["session_id"],))
    other_members, _ = live_service.create_session(
        conn, client_session_id="c-other-members", domain="ground",
        mode="historical", owner_user_id=world["other"].id)
    other_private, _ = live_service.create_session(
        conn, client_session_id="c-other-private", domain="ground",
        mode="historical", owner_user_id=world["other"].id)
    conn.execute("UPDATE live_session SET visibility='private' WHERE id=?",
                 (other_private["session_id"],))
    live_service.create_session(
        conn, client_session_id="c-ownerless-2", domain="ground",
        mode="historical", owner_user_id=0)

    for viewer in (world["owner"], world["other"]):
        sql_ids = {row["session_id"]
                   for row in live_service.list_live(conn, viewer_user_id=viewer.id)}
        candidates = conn.execute(
            "SELECT id, owner_user_id, visibility FROM live_session"
        ).fetchall()
        python_ids = {row["id"] for row in candidates
                      if live_service.can_view(row, viewer.id)}
        assert sql_ids == python_ids

    conn.close()


def test_live_index_page_requires_login(world) -> None:
    anon = TestClient(world["client"].app)
    response = anon.get("/live", follow_redirects=False)
    assert response.status_code == 303
    assert "/login?next=/live" in response.headers["location"]


def test_only_the_owner_may_toggle_visibility(world) -> None:
    owner = _login(world["client"], "owner", "pw-owner-12345")
    other = _login(world["client"], "other", "pw-other-12345")
    target = world["open"]

    # 别人改不了 —— 404，不暴露这局存在
    assert other.post(f"/live/{target}/visibility",
                      data={"visibility": "private"},
                      follow_redirects=False).status_code == 404

    # 房主可以
    response = owner.post(f"/live/{target}/visibility",
                          data={"visibility": "private"},
                          follow_redirects=False)
    assert response.status_code == 303
    conn = connect(world["path"])
    assert conn.execute(
        "SELECT visibility FROM live_session WHERE id=?", (target,)
    ).fetchone()["visibility"] == "private"
    conn.close()

    # 非法值被拒
    assert owner.post(f"/live/{target}/visibility",
                      data={"visibility": "public"},
                      follow_redirects=False).status_code == 400


def test_visibility_toggle_is_not_reachable_by_get(world) -> None:
    """cookie 是 SameSite=Lax：跨站 POST 带不上，GET 会把这层保护丢掉。"""
    owner = _login(world["client"], "owner", "pw-owner-12345")
    response = owner.get(f"/live/{world['open']}/visibility?visibility=private",
                         follow_redirects=False)
    assert response.status_code == 405


def test_my_sessions_includes_ended_ones(world) -> None:
    from app.live import service as live_service

    conn = connect(world["path"])
    live_service.end_session(conn, world["open"])
    rows = live_service.list_my_sessions(conn, user_id=world["owner"].id)
    other_rows = live_service.list_my_sessions(conn, user_id=world["other"].id)
    conn.close()

    ids = [row["session_id"] for row in rows]
    # 结束的仍在（供回看），上锁的也在
    assert world["open"] in ids and world["locked"] in ids
    assert [r["state"] for r in rows if r["session_id"] == world["open"]] == ["ended"]
    # 只列自己的
    assert other_rows == []


def test_purge_uses_the_last_sign_of_life_not_just_ended_at(world) -> None:
    """僵尸局（没发 end 就断了）也要被清掉，否则永远留在库里。"""
    from app.live import service as live_service

    conn = connect(world["path"])
    # 正常结束但很久以前
    live_service.end_session(conn, world["open"])
    conn.execute(
        "UPDATE live_session SET ended_at = datetime('now','-30 days'), "
        "updated_at = datetime('now','-30 days'), "
        "last_seen_at = datetime('now','-30 days') WHERE id = ?",
        (world["open"],))
    # 僵尸：还是 active，但心跳停在 30 天前
    conn.execute(
        "UPDATE live_session SET last_seen_at = datetime('now','-30 days'), "
        "updated_at = datetime('now','-30 days') WHERE id = ?",
        (world["locked"],))
    conn.execute(
        """INSERT INTO live_player
           (session_id, side, row_no, raw_name, normalized_name,
            ocr_confidence, resolution_state, stats_state)
           VALUES (?, 'friendly', 0, 'X', 'x', 0.9, 'unresolved', 'pending')""",
        (world["locked"],))

    removed = live_service.purge_old_sessions(conn, retention_days=7)

    assert removed == 2
    assert conn.execute("SELECT COUNT(*) FROM live_session").fetchone()[0] == 1
    # live_player 靠外键 CASCADE 跟随
    assert conn.execute(
        "SELECT COUNT(*) FROM live_player WHERE session_id = ?",
        (world["locked"],)).fetchone()[0] == 0
    conn.close()

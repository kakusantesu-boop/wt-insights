from __future__ import annotations

import concurrent.futures
import sys
import threading
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.db as db_module  # noqa: E402
from app.api.live import router, validate_live_auth_config  # noqa: E402
from app.db import connect, init_schema  # noqa: E402
from app.ingest.store import Store  # noqa: E402
from app.live import service  # noqa: E402
from app.web.queries import notable_vehicles  # noqa: E402

from tests.fictional_wt import sample_stats  # noqa: E402

@pytest.fixture
def seeded_db(tmp_path):
    path = tmp_path / "live.sqlite3"
    conn = connect(path)
    init_schema(conn)
    data = sample_stats()
    Store(conn).save(data, when="2026-08-07 00:00:00")
    yield path, conn, data
    conn.close()


def _roster(data):
    return {
        "friendly": [
            {
                "row": 0,
                "raw_name": data.user.nickname,
                "confidence": 0.99,
                "userid": data.user.userid,
            }
        ],
        "enemy": [{"row": 0, "raw_name": "Unknown_Enemy", "confidence": 0.84}],
    }


def test_session_is_idempotent_and_snapshot_uses_leaderboard_stats(seeded_db) -> None:
    from app import auth as user_auth

    _, conn, data = seeded_db
    owner = user_auth.register(conn, "tester1", "pw-tester-12345",
                               user_auth.create_invite(conn))
    first, created = service.create_session(
        conn,
        client_session_id="client-session-0001",
        domain="ground",
        mode="historical",
        owner_user_id=owner.id,
    )
    second, created_again = service.create_session(
        conn,
        client_session_id="client-session-0001",
        domain="ground",
        mode="historical",
        owner_user_id=owner.id,
    )
    assert created is True
    assert created_again is False
    assert second["session_id"] == first["session_id"]

    current, changed = service.submit_roster(
        conn,
        first["session_id"],
        revision=1,
        teams=_roster(data),
        roster_hash=None,
        provider="fixture",
        captured_at="2026-08-07T00:00:01Z",
    )
    assert changed is True
    assert current["battle"]["scope"] == "tank_realistic"
    assert current["progress"] == {"recognized": 2, "resolved": 1, "ready": 1}

    player = current["teams"]["friendly"][0]
    assert player["userid"] == data.user.userid
    assert player["battles"] == 125
    assert player["winrate"] == pytest.approx(60.0)
    assert player["kd"] == pytest.approx(1.6)
    assert player["kr"] == pytest.approx(1.2)
    assert player["average_score"] == 1200
    assert player["detail_url"] == f"/p/{data.user.userid}"

    unchanged, changed_again = service.submit_roster(
        conn,
        first["session_id"],
        revision=1,
        teams=_roster(data),
        roster_hash=None,
        provider="fixture",
        captured_at="2026-08-07T00:00:01Z",
    )
    assert changed_again is False
    assert unchanged["version"] == current["version"]


def test_roster_revision_and_battle_context_conflicts(seeded_db) -> None:
    from app import auth as user_auth

    _, conn, data = seeded_db
    owner = user_auth.register(conn, "tester2", "pw-tester-12345",
                               user_auth.create_invite(conn))
    created, _ = service.create_session(
        conn,
        client_session_id="client-session-0002",
        domain="unknown",
        mode="unknown",
        owner_user_id=owner.id,
    )
    service.submit_roster(
        conn,
        created["session_id"],
        revision=2,
        teams=_roster(data),
        roster_hash=None,
        provider="fixture",
        captured_at=None,
        battle={"domain": "ground", "mode": "historical", "map_name": None},
    )

    with pytest.raises(service.RosterConflict, match="revision"):
        service.submit_roster(
            conn,
            created["session_id"],
            revision=1,
            teams=_roster(data),
            roster_hash=None,
            provider="fixture",
            captured_at=None,
        )

    with pytest.raises(service.RosterConflict, match="战斗类型"):
        service.submit_roster(
            conn,
            created["session_id"],
            revision=3,
            teams=_roster(data),
            roster_hash=None,
            provider="fixture",
            captured_at=None,
            battle={"domain": "air", "mode": "historical", "map_name": None},
        )


def test_notable_vehicles_are_filtered_and_ranked_by_backend(seeded_db) -> None:
    _, conn, data = seeded_db
    from app.catalog import ensure_columns

    ensure_columns(conn)
    rows = conn.execute(
        """SELECT s.unit_id
           FROM unit_stat s JOIN gamemode g ON g.id = s.gamemode_id
           WHERE s.user_id = ? AND g.name = 'historical' AND s.spawns >= 20
           ORDER BY s.spawns DESC LIMIT 5""",
        (data.user.userid,),
    ).fetchall()
    assert rows
    for index, row in enumerate(rows):
        conn.execute(
            """UPDATE unit
               SET vehicle_type = 'tank', display_name = ?
               WHERE id = ?""",
            (f"测试载具 {index + 1}", row["unit_id"]),
        )

    result = notable_vehicles(
        conn,
        data.user.userid,
        domain="ground",
        mode="historical",
    )
    assert 1 <= len(result) <= 3
    assert [item["threat_score"] for item in result] == sorted(
        (item["threat_score"] for item in result), reverse=True
    )
    assert all(item["spawns"] >= 20 for item in result)
    assert all(item["name"].startswith("测试载具") for item in result)
    assert any(item["missions"] != item["spawns"] for item in result)
    for item in result:
        source = conn.execute(
            """SELECT s.victories, s.defeats, s.spawns
               FROM unit_stat s
               JOIN unit u ON u.id = s.unit_id
               JOIN gamemode g ON g.id = s.gamemode_id
               WHERE s.user_id = ? AND u.name = ?
                 AND g.name = 'historical'""",
            (data.user.userid, item["unit"]),
        ).fetchone()
        assert source is not None
        missions = int(source["victories"]) + int(source["defeats"])
        assert item["missions"] == missions
        assert item["winrate"] == pytest.approx(
            round(100 * int(source["victories"]) / missions, 1)
        )
    assert notable_vehicles(
        conn,
        data.user.userid,
        domain="naval",
        mode="historical",
    ) == []


def test_create_session_is_idempotent_under_concurrency(tmp_path) -> None:
    from app import auth as user_auth

    path = tmp_path / "concurrent-create.sqlite3"
    conn = connect(path)
    init_schema(conn)
    owner = user_auth.register(conn, "tester3", "pw-tester-12345",
                               user_auth.create_invite(conn))
    conn.close()
    barrier = threading.Barrier(2)

    def create_once():
        local = connect(path)
        try:
            barrier.wait()
            return service.create_session(
                local,
                client_session_id="same-concurrent-client",
                domain="ground",
                mode="historical",
                owner_user_id=owner.id,
            )
        finally:
            local.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: create_once(), range(2)))
    assert sorted(created for _, created in results) == [False, True]
    assert len({result["session_id"] for result, _ in results}) == 1


def test_roster_revision_is_serialized_and_ended_session_is_immutable(
    tmp_path,
) -> None:
    from app import auth as user_auth

    path = tmp_path / "concurrent-roster.sqlite3"
    conn = connect(path)
    init_schema(conn)
    owner = user_auth.register(conn, "tester4", "pw-tester-12345",
                               user_auth.create_invite(conn))
    created, _ = service.create_session(
        conn,
        client_session_id="concurrent-roster-client",
        domain="ground",
        mode="historical",
        owner_user_id=owner.id,
    )
    session_id = created["session_id"]
    conn.close()
    barrier = threading.Barrier(2)

    def submit(name: str):
        local = connect(path)
        try:
            barrier.wait()
            return service.submit_roster(
                local,
                session_id,
                revision=1,
                teams={
                    "friendly": [
                        {"row": 0, "raw_name": name, "confidence": 1.0}
                    ],
                    "enemy": [],
                },
                roster_hash=None,
                provider="fixture",
                captured_at=None,
            )
        except service.RosterConflict as exc:
            return exc
        finally:
            local.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(submit, ("Alpha", "Bravo")))
    assert sum(isinstance(result, service.RosterConflict) for result in results) == 1

    conn = connect(path)
    service.end_session(conn, session_id)
    with pytest.raises(service.RosterConflict, match="已经结束"):
        service.submit_roster(
            conn,
            session_id,
            revision=2,
            teams={"friendly": [], "enemy": []},
            roster_hash=None,
            provider="fixture",
            captured_at=None,
        )
    assert service.snapshot(
        conn, session_id, viewer_user_id=owner.id
    )["state"] == "ended"
    conn.close()


def test_live_api_auth_snapshot_and_ended_event(
    seeded_db, monkeypatch
) -> None:
    from app import auth as user_auth

    path, conn, data = seeded_db
    owner = user_auth.register(conn, "route-tester", "fixture-only",
                               user_auth.create_invite(conn))
    device_credential = user_auth.issue_device_token(conn, owner, "测试机")

    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", str(path))
    monkeypatch.delenv("WT_LIVE_API_KEY", raising=False)
    queued_sessions = []
    monkeypatch.setattr(
        "app.api.live.queue_live_session",
        queued_sessions.append,
    )

    api = FastAPI()
    api.include_router(router)
    client = TestClient(api)

    create_payload = {
        "client_session_id": "client-session-api-01",
        "battle": {"domain": "ground", "mode": "historical"},
    }
    assert client.post("/api/v1/live/sessions", json=create_payload).status_code == 401
    headers = {"Authorization": f"Bearer {device_credential}"}
    created = client.post(
        "/api/v1/live/sessions", json=create_payload, headers=headers
    )
    assert created.status_code == 201
    session_id = created.json()["session_id"]
    assert created.json()["viewer_url"].endswith(f"/live/{session_id}")

    duplicate_rows = {
        "revision": 1,
        "teams": {
            "friendly": [
                {"row": 0, "raw_name": "One"},
                {"row": 0, "raw_name": "Two"},
            ],
            "enemy": [],
        },
    }
    assert client.put(
        f"/api/v1/live/sessions/{session_id}/roster",
        json=duplicate_rows,
        headers=headers,
    ).status_code == 422

    roster = {
        "revision": 1,
        "provider": "fixture",
        "teams": {
            "friendly": [
                {
                    "row": 0,
                    "raw_name": data.user.nickname,
                    "userid": data.user.userid,
                    "confidence": 1,
                }
            ],
            "enemy": [],
        },
    }
    put = client.put(
        f"/api/v1/live/sessions/{session_id}/roster",
        json=roster,
        headers=headers,
    )
    assert put.status_code == 200
    assert put.json()["teams"]["friendly"][0]["stats_state"] == "ready"
    assert queued_sessions == [session_id]

    heartbeat = client.post(
        f"/api/v1/live/sessions/{session_id}/heartbeat",
        headers=headers,
    )
    assert heartbeat.status_code == 200
    assert queued_sessions == [session_id, session_id]

    unchanged = client.put(
        f"/api/v1/live/sessions/{session_id}/roster",
        json=roster,
        headers=headers,
    )
    assert unchanged.status_code == 200
    assert unchanged.json()["changed"] is False
    assert queued_sessions == [session_id, session_id, session_id]

    ended = client.post(
        f"/api/v1/live/sessions/{session_id}/end", headers=headers
    )
    assert ended.status_code == 200

    # 读 JSON/SSE 现在要求登录 —— 这里没有挂 accounts_router（用不到 /login
    # 页面），直接发一份会话 token 并塞进 Cookie，等价于房主已登录。
    login_conn = connect(path)
    session_token = user_auth.start_session(login_conn, owner)
    login_conn.close()
    client.cookies.set(user_auth.SESSION_COOKIE, session_token)

    events = client.get(f"/api/v1/live/sessions/{session_id}/events")
    assert events.status_code == 200
    assert "event: ended" in events.text
    assert f'"session_id":"{session_id}"' in events.text


def test_live_writer_auth_fails_closed_when_unconfigured(
    tmp_path,
    monkeypatch,
) -> None:
    path = tmp_path / "auth.sqlite3"
    conn = connect(path)
    init_schema(conn)
    conn.close()
    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", str(path))
    monkeypatch.delenv("WT_LIVE_API_KEY", raising=False)
    monkeypatch.delenv("WT_LIVE_AUTH_DISABLED", raising=False)

    # 启动检查不再抛异常：缺一个可选功能的密钥不该拖垮整个进程，
    # 公开查询页与实时上报是两回事（线上曾因此宕机）。
    # 「fail closed」的边界改在请求层 —— 上报只认设备令牌，没有令牌一律 401。
    validate_live_auth_config()

    api = FastAPI()
    api.include_router(router)
    response = TestClient(api).post(
        "/api/v1/live/sessions",
        json={
            "client_session_id": "auth-not-configured",
            "battle": {"domain": "unknown", "mode": "unknown"},
        },
    )
    assert response.status_code == 401


def test_live_writer_auth_can_only_be_explicitly_disabled_for_development(
    tmp_path,
    monkeypatch,
) -> None:
    path = tmp_path / "auth-disabled.sqlite3"
    conn = connect(path)
    init_schema(conn)
    conn.close()
    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", str(path))
    monkeypatch.delenv("WT_LIVE_API_KEY", raising=False)
    monkeypatch.setenv("WT_LIVE_AUTH_DISABLED", "1")

    validate_live_auth_config()
    api = FastAPI()
    api.include_router(router)
    response = TestClient(api).post(
        "/api/v1/live/sessions",
        json={
            "client_session_id": "auth-disabled-local-development",
            "battle": {"domain": "unknown", "mode": "unknown"},
        },
    )
    assert response.status_code == 201


def test_snapshot_reports_writer_staleness(tmp_path) -> None:
    from app import auth as user_auth

    path = tmp_path / "writer-state.sqlite3"
    conn = connect(path)
    init_schema(conn)
    owner = user_auth.register(conn, "tester5", "pw-tester-12345",
                               user_auth.create_invite(conn))
    created, _ = service.create_session(
        conn,
        client_session_id="writer-state-session",
        domain="unknown",
        mode="unknown",
        owner_user_id=owner.id,
    )
    session_id = created["session_id"]
    assert service.snapshot(
        conn, session_id, viewer_user_id=owner.id
    )["writer"]["state"] == "online"

    conn.execute(
        "UPDATE live_session SET last_seen_at = datetime('now', '-45 seconds') "
        "WHERE id = ?",
        (session_id,),
    )
    stale = service.snapshot(conn, session_id, viewer_user_id=owner.id)["writer"]
    assert stale["state"] == "stale"
    assert stale["age_seconds"] >= 44

    conn.execute(
        "UPDATE live_session SET last_seen_at = datetime('now', '-2 minutes') "
        "WHERE id = ?",
        (session_id,),
    )
    assert service.snapshot(
        conn, session_id, viewer_user_id=owner.id
    )["writer"]["state"] == "offline"
    assert service.end_session(conn, session_id)["writer"]["state"] == "ended"
    conn.close()


def test_snapshot_data_age_comes_from_selected_leaderboard_row(seeded_db) -> None:
    from app import auth as user_auth

    _, conn, data = seeded_db
    owner = user_auth.register(conn, "tester6", "pw-tester-12345",
                               user_auth.create_invite(conn))
    created, _ = service.create_session(
        conn,
        client_session_id="leaderboard-data-age",
        domain="ground",
        mode="historical",
        owner_user_id=owner.id,
    )
    service.submit_roster(
        conn,
        created["session_id"],
        revision=1,
        teams=_roster(data),
        roster_hash=None,
        provider="fixture",
        captured_at=None,
    )
    conn.execute(
        "UPDATE user SET datetime = '2026-08-07 12:00:00' WHERE id = ?",
        (data.user.userid,),
    )
    conn.execute(
        """UPDATE leaderboard_stat SET datetime = '2026-07-30 03:04:05'
           WHERE user_id = ? AND scope = 'tank_realistic' AND period = 'total'""",
        (data.user.userid,),
    )

    player = service.snapshot(
        conn, created["session_id"], viewer_user_id=owner.id
    )["teams"]["friendly"][0]
    assert player["data_age"] == "2026-07-30 03:04:05"
    assert player["profile_updated_at"] == "2026-08-07 12:00:00"


def test_init_schema_migrates_existing_live_player_terminal_columns(
    tmp_path,
) -> None:
    conn = connect(tmp_path / "old-live-schema.sqlite3")
    conn.execute(
        """CREATE TABLE live_player (
             session_id TEXT NOT NULL,
             side TEXT NOT NULL,
             row_no INTEGER NOT NULL,
             raw_name TEXT NOT NULL,
             normalized_name TEXT NOT NULL,
             ocr_confidence REAL NOT NULL,
             user_id INTEGER,
             resolution_state TEXT NOT NULL,
             provider TEXT,
             captured_at TEXT,
             PRIMARY KEY (session_id, side, row_no)
           )"""
    )
    conn.execute(
        """INSERT INTO live_player
           (session_id, side, row_no, raw_name, normalized_name,
            ocr_confidence, user_id, resolution_state)
           VALUES ('m_old', 'enemy', 0, 'Missing', 'missing', 0.8, NULL,
                   'not_found')"""
    )

    init_schema(conn)

    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(live_player)")
    }
    migrated = conn.execute(
        "SELECT stats_state, last_error FROM live_player"
    ).fetchone()
    assert {"stats_state", "last_error"} <= columns
    assert migrated["stats_state"] == "not_found"
    assert migrated["last_error"] is None
    conn.close()


def test_snapshot_keeps_old_stats_but_exposes_refresh_failure(seeded_db) -> None:
    from app import auth as user_auth

    _, conn, data = seeded_db
    owner = user_auth.register(conn, "tester7", "pw-tester-12345",
                               user_auth.create_invite(conn))
    created, _ = service.create_session(
        conn,
        client_session_id="old-cache-refresh-failed",
        domain="ground",
        mode="historical",
        owner_user_id=owner.id,
    )
    service.submit_roster(
        conn,
        created["session_id"],
        revision=1,
        teams=_roster(data),
        roster_hash=None,
        provider="fixture",
        captured_at=None,
    )
    conn.execute(
        """UPDATE live_player
           SET stats_state = 'failed', last_error = 'upstream down'
           WHERE session_id = ? AND user_id = ?""",
        (created["session_id"], data.user.userid),
    )

    player = service.snapshot(
        conn, created["session_id"], viewer_user_id=owner.id
    )["teams"]["friendly"][0]
    assert player["stats_state"] == "ready"
    assert player["refresh_state"] == "refresh_failed"
    assert player["last_error"] == "upstream down"
    assert player["battles"] == 125


def test_live_writer_accepts_device_token(tmp_path, monkeypatch) -> None:
    """没有共享 key 时，设备令牌仍应放行 —— 这是迁移后的主路径。"""
    pytest.importorskip("argon2", reason="需要 argon2-cffi")
    from app import auth as user_auth

    path = tmp_path / "device.sqlite3"
    conn = connect(path)
    init_schema(conn)
    user = user_auth.register(conn, "companion", "long-enough-pw",
                              user_auth.create_invite(conn))
    token = user_auth.issue_device_token(conn, user, "测试机")
    conn.close()

    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", str(path))
    monkeypatch.delenv("WT_LIVE_API_KEY", raising=False)
    monkeypatch.delenv("WT_LIVE_AUTH_DISABLED", raising=False)

    api = FastAPI()
    api.include_router(router)
    client = TestClient(api)
    body = {"client_session_id": "device-auth",
            "battle": {"domain": "unknown", "mode": "unknown"}}

    # 无凭据 → 401（不再有共享 key，就没有「未配置」这一说）
    assert client.post("/api/v1/live/sessions", json=body).status_code == 401
    # 被吊销/伪造的设备令牌 → 401
    assert client.post("/api/v1/live/sessions", json=body,
                       headers={"Authorization": "Bearer wtd_forged"}).status_code == 401
    # 有效设备令牌 → 放行（201）
    assert client.post("/api/v1/live/sessions", json=body,
                       headers={"Authorization": f"Bearer {token}"}).status_code == 201


def test_live_session_owner_migration_is_additive(tmp_path) -> None:
    """旧库（无归属列）升级后必须有列、有默认值，且原有行不丢。"""
    import sqlite3

    from app.db import _migrate_live_session_owner

    path = tmp_path / "old.sqlite3"
    old = sqlite3.connect(path)
    old.row_factory = sqlite3.Row
    old.execute(
        """CREATE TABLE live_session (
             id TEXT PRIMARY KEY, client_session_id TEXT NOT NULL UNIQUE,
             state TEXT NOT NULL, domain TEXT NOT NULL, mode TEXT NOT NULL,
             map_name TEXT, version INTEGER NOT NULL DEFAULT 1,
             roster_revision INTEGER NOT NULL DEFAULT 0, roster_hash TEXT,
             device_id TEXT, companion_version TEXT, detection_json TEXT,
             created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
             last_seen_at TEXT, ended_at TEXT)"""
    )
    old.execute(
        """INSERT INTO live_session
           (id, client_session_id, state, domain, mode, created_at, updated_at)
           VALUES ('m_old','c_old','active','ground','historical','t','t')"""
    )
    old.commit()

    _migrate_live_session_owner(old)

    row = old.execute("SELECT * FROM live_session WHERE id='m_old'").fetchone()
    assert row["owner_user_id"] is None       # 历史局无主
    assert row["visibility"] == "members"     # 但默认值要落上
    # 重复执行不能报错（启动时每次都会跑）
    _migrate_live_session_owner(old)
    old.close()


def test_owner_user_id_is_foreign_key_enforced(tmp_path) -> None:
    """外键在两条路径上都要生效：新建库走 schema.sql，老库走 ALTER TABLE。"""
    import sqlite3

    import pytest

    from app.db import _migrate_live_session_owner, connect, init_schema

    # 路径 1：新建库，通过 init_schema + schema.sql 创建表
    fresh = connect(tmp_path / "fresh.sqlite3")
    init_schema(fresh)
    with pytest.raises(sqlite3.IntegrityError):
        fresh.execute(
            """INSERT INTO live_session
               (id, client_session_id, state, domain, mode,
                created_at, updated_at, owner_user_id)
               VALUES ('m_x','c_x','active','ground','historical',
                       't','t', 999999)"""
        )
    fresh.close()

    # 路径 2：老库，通过 _migrate_live_session_owner 添加列
    old = connect(tmp_path / "old.sqlite3")
    old.row_factory = sqlite3.Row
    # 创建最小的 account_user 表（供外键约束）
    old.execute(
        """CREATE TABLE account_user (
             id INTEGER PRIMARY KEY,
             username TEXT NOT NULL UNIQUE,
             password_hash TEXT NOT NULL,
             role TEXT NOT NULL DEFAULT 'user',
             daily_quota INTEGER NOT NULL DEFAULT 50,
             disabled INTEGER NOT NULL DEFAULT 0,
             created_at TEXT NOT NULL DEFAULT (datetime('now')))"""
    )
    # 创建旧版表结构（无 owner_user_id 和 visibility 列）
    old.execute(
        """CREATE TABLE live_session (
             id TEXT PRIMARY KEY, client_session_id TEXT NOT NULL UNIQUE,
             state TEXT NOT NULL, domain TEXT NOT NULL, mode TEXT NOT NULL,
             map_name TEXT, version INTEGER NOT NULL DEFAULT 1,
             roster_revision INTEGER NOT NULL DEFAULT 0, roster_hash TEXT,
             device_id TEXT, companion_version TEXT, detection_json TEXT,
             created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
             last_seen_at TEXT, ended_at TEXT)"""
    )
    old.commit()

    # 运行迁移添加两列
    _migrate_live_session_owner(old)

    # 迁移后外键约束应生效
    with pytest.raises(sqlite3.IntegrityError):
        old.execute(
            """INSERT INTO live_session
               (id, client_session_id, state, domain, mode,
                created_at, updated_at, owner_user_id)
               VALUES ('m_y','c_y','active','ground','historical',
                       't','t', 999998)"""
        )
    old.close()


def test_live_write_requires_a_device_token_and_ownership(
    seeded_db, monkeypatch
) -> None:
    """共享 key 不再被接受；有效令牌也只能写自己的 session。"""
    from app import auth as user_auth

    path, conn, _ = seeded_db
    # register 需要邀请码 —— 没有 create_user 这个函数
    alice = user_auth.register(conn, "alice", "pw-alice-12345",
                               user_auth.create_invite(conn))
    bob = user_auth.register(conn, "bob", "pw-bob-1234567",
                             user_auth.create_invite(conn))
    alice_token = user_auth.issue_device_token(conn, alice, "alice机")
    bob_token = user_auth.issue_device_token(conn, bob, "bob机")

    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", str(path))
    monkeypatch.setenv("WT_LIVE_API_KEY", "legacy-shared-key")
    monkeypatch.delenv("WT_LIVE_AUTH_DISABLED", raising=False)
    monkeypatch.setattr("app.api.live.queue_live_session", lambda _sid: None)

    api = FastAPI()
    api.include_router(router)
    client = TestClient(api)
    body = {"client_session_id": "owner-test-01",
            "battle": {"domain": "ground", "mode": "historical"}}

    # 共享 key 即使配置了也不再放行
    assert client.post("/api/v1/live/sessions", json=body,
                       headers={"Authorization": "Bearer legacy-shared-key"}
                       ).status_code == 401
    # 无凭据
    assert client.post("/api/v1/live/sessions", json=body).status_code == 401

    created = client.post(
        "/api/v1/live/sessions", json=body,
        headers={"Authorization": f"Bearer {alice_token}"})
    assert created.status_code == 201
    session_id = created.json()["session_id"]

    # bob 拿自己的有效令牌去写 alice 的局 —— 一律 404（不是 403）
    for method, path_suffix, payload in (
        ("post", "/heartbeat", None),
        ("post", "/end", None),
        ("put", "/roster", {"revision": 1,
                            "teams": {"friendly": [], "enemy": []}}),
    ):
        response = getattr(client, method)(
            f"/api/v1/live/sessions/{session_id}{path_suffix}",
            headers={"Authorization": f"Bearer {bob_token}"},
            **({"json": payload} if payload else {}),
        )
        assert response.status_code == 404, (method, path_suffix)

    # 房主自己三条写路由都可以（正对照不能只测 heartbeat 一条）
    alice_headers = {"Authorization": f"Bearer {alice_token}"}
    assert client.post(f"/api/v1/live/sessions/{session_id}/heartbeat",
                       headers=alice_headers).status_code == 200
    assert client.put(
        f"/api/v1/live/sessions/{session_id}/roster",
        json={"revision": 1, "teams": {"friendly": [], "enemy": []}},
        headers=alice_headers,
    ).status_code == 200
    assert client.post(f"/api/v1/live/sessions/{session_id}/end",
                       headers=alice_headers).status_code == 200

    owner = connect(path).execute(
        "SELECT owner_user_id, visibility FROM live_session WHERE id = ?",
        (session_id,)).fetchone()
    assert owner["owner_user_id"] == alice.id
    assert owner["visibility"] == "members"

    # create 路由的幂等分支同样不能泄露归属：bob 重放 alice 的
    # client_session_id 只能拿到 404，不能借此探测出真实 session_id/state。
    assert client.post(
        "/api/v1/live/sessions", json=body,
        headers={"Authorization": f"Bearer {bob_token}"},
    ).status_code == 404
    # alice 自己重放同一个 client_session_id 仍然幂等：201 + created=False，
    # 且不会因为重放而改写归属。
    replay = client.post(
        "/api/v1/live/sessions", json=body,
        headers={"Authorization": f"Bearer {alice_token}"},
    )
    assert replay.status_code == 201
    assert replay.json()["created"] is False
    assert replay.json()["session_id"] == session_id


def test_init_schema_upgrades_a_database_that_predates_the_owner_columns(
    tmp_path,
) -> None:
    """老库跑 init_schema 必须直接可用 —— 这是部署时真正走的那条路。

    schema.sql 里 CREATE TABLE IF NOT EXISTS 在老库上是空操作，所以任何引用新列
    的语句（比如索引）都不能写在 schema.sql 里：executescript 先跑，加列的迁移
    后跑，中间那条会当场 no such column 把整个 init_schema 打断，站点每个走
    db() 的页面随即 500。上线时就是这么炸的。
    """

    import sqlite3

    path = tmp_path / "legacy.sqlite3"
    legacy = sqlite3.connect(path)
    legacy.executescript(
        """CREATE TABLE live_session (
             id TEXT PRIMARY KEY, client_session_id TEXT NOT NULL UNIQUE,
             state TEXT NOT NULL, domain TEXT NOT NULL, mode TEXT NOT NULL,
             map_name TEXT, version INTEGER NOT NULL DEFAULT 1,
             roster_revision INTEGER NOT NULL DEFAULT 0, roster_hash TEXT,
             device_id TEXT, companion_version TEXT, detection_json TEXT,
             created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
             last_seen_at TEXT, ended_at TEXT);
           INSERT INTO live_session
             (id, client_session_id, state, domain, mode, created_at, updated_at)
             VALUES ('m_legacy','c_legacy','active','ground','historical','t','t');"""
    )
    legacy.commit()
    legacy.close()

    conn = connect(path)
    init_schema(conn)          # 炸过的就是这一行

    columns = {row["name"] for row in conn.execute("PRAGMA table_info(live_session)")}
    assert {"owner_user_id", "visibility"} <= columns
    indexes = {row["name"] for row in conn.execute(
        "PRAGMA index_list(live_session)")}
    assert "idx_live_session_owner" in indexes
    # 老数据还在，且拿到了默认可见性
    row = conn.execute(
        "SELECT owner_user_id, visibility FROM live_session WHERE id='m_legacy'"
    ).fetchone()
    assert row["owner_user_id"] is None
    assert row["visibility"] == "members"
    # 重复启动是常态，必须幂等
    init_schema(conn)
    conn.close()

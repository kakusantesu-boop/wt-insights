"""设备令牌触发的上游抓取同样计入每日配额。

回归场景：网页路径一直按 (用户, 日期) 计配额，但实时对局名单里带 userid、
或者批量查询任务，会直接让 worker 去抓上游而不扣任何配额 —— daily_quota=0
的用户在网页上被拦住，却能经设备令牌一次名单触发 32 次抓取。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.db as db_module
from app import auth
from app.db import TIME_FMT, connect, init_schema
from app.gaijin.client import UserSearchResult
from app.ingest.extract import Extracted, LeaderboardStat, UserRecord
from app.live import service as live_service
from app.live.fetcher import LiveFetchWorker
from app.lookup import service as lookup_service
from app.lookup.worker import LookupWorker


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "quota.sqlite3"
    conn = connect(path)
    init_schema(conn)
    yield path, conn
    conn.close()


def _site_user(conn, name: str, *, quota: int, role: str = "user") -> int:
    cur = conn.execute(
        """INSERT INTO account_user (username, password_hash, role, daily_quota)
           VALUES (?, 'not-a-real-hash', ?, ?)""",
        (name, role, quota),
    )
    return cur.lastrowid


def _used(conn, user_id: int) -> int:
    row = conn.execute("SELECT SUM(used) FROM fetch_quota WHERE user_id = ?", (user_id,)).fetchone()
    return row[0] or 0


def _profile(userid: int) -> Extracted:
    return Extracted(
        user=UserRecord(userid=userid, nickname=f"pilot{userid}"),
        leaderboard_stats=[LeaderboardStat(scope="tank_realistic", period="total",
                                           victories=5, sessions=10)],
    )


class Upstream:
    def __init__(self, names: dict[str, int] | None = None) -> None:
        self.names = names or {}
        self.fetched: list[int] = []
        self.resolved: list[str] = []

    def fetch(self, userid: int) -> Extracted:
        self.fetched.append(userid)
        return _profile(userid)

    def resolve(self, nickname: str):
        self.resolved.append(nickname)
        userid = self.names.get(nickname)
        return UserSearchResult(userid, nickname) if userid else None


# ---------------------------------------------------------------- 实时对局

def _live_session(conn, owner: int, *, client_id: str, userids=(), nicknames=()) -> str:
    created, _ = live_service.create_session(
        conn, client_session_id=client_id, domain="ground", mode="historical",
        owner_user_id=owner)
    rows = [{"row": i, "raw_name": f"x{u}", "userid": u} for i, u in enumerate(userids)]
    rows += [{"row": len(rows) + i, "raw_name": name} for i, name in enumerate(nicknames)]
    live_service.submit_roster(
        conn, created["session_id"], revision=1, teams={"friendly": rows, "enemy": []},
        roster_hash=None, provider="fixture", captured_at=None)
    return created["session_id"]


def _run_live(path, upstream: Upstream, *session_ids: str) -> None:
    worker = LiveFetchWorker(db_path=str(path), fetch=upstream.fetch,
                             resolve=upstream.resolve, retry_delay_seconds=0)
    for session_id in session_ids:
        worker.enqueue_session(session_id)
    worker.start()
    try:
        assert worker.wait_idle()
    finally:
        worker.stop()


def _rows(conn, session_id: str):
    return conn.execute(
        "SELECT user_id, stats_state, last_error FROM live_player WHERE session_id = ? ORDER BY row_no",
        (session_id,),
    ).fetchall()


def test_live_fetches_are_charged_to_the_session_owner(db) -> None:
    path, conn = db
    owner = _site_user(conn, "owner", quota=2)
    session_id = _live_session(conn, owner, client_id="quota-two-players",
                               userids=(7001, 7002, 7003))
    upstream = Upstream()

    _run_live(path, upstream, session_id)

    assert len(upstream.fetched) == 2
    assert _used(conn, owner) == 2
    failed = [row for row in _rows(conn, session_id) if row["stats_state"] == "failed"]
    assert len(failed) == 1
    assert failed[0]["last_error"] == auth.FETCH_QUOTA_EXHAUSTED


def test_live_owner_without_quota_triggers_no_upstream_requests(db) -> None:
    path, conn = db
    owner = _site_user(conn, "broke", quota=0)
    session_id = _live_session(conn, owner, client_id="quota-zero-session",
                               userids=(7101, 7102), nicknames=("SomePilot", "OtherPilot"))
    upstream = Upstream({"SomePilot": 7103, "OtherPilot": 7104})

    _run_live(path, upstream, session_id)

    assert upstream.fetched == []
    assert upstream.resolved == []
    rows = _rows(conn, session_id)
    assert {row["stats_state"] for row in rows} == {"failed"}
    assert {row["last_error"] for row in rows} == {auth.FETCH_QUOTA_EXHAUSTED}
    # 不是玩家的问题：不能因此把这些玩家送进抓取退避
    assert conn.execute("SELECT COUNT(*) FROM user WHERE fetch_failed_at IS NOT NULL").fetchone()[0] == 0


def test_admin_sessions_are_not_metered(db) -> None:
    path, conn = db
    admin = _site_user(conn, "admin", quota=0, role="admin")
    session_id = _live_session(conn, admin, client_id="admin-session-01",
                               userids=(7201, 7202))
    upstream = Upstream()

    _run_live(path, upstream, session_id)

    assert sorted(upstream.fetched) == [7201, 7202]
    assert _used(conn, admin) == 0


def test_a_shared_player_is_charged_to_an_owner_with_quota_left(db) -> None:
    path, conn = db
    broke = _site_user(conn, "broke", quota=0)
    funded = _site_user(conn, "funded", quota=5)
    first = _live_session(conn, broke, client_id="squad-member-a", userids=(7301,))
    second = _live_session(conn, funded, client_id="squad-member-b", userids=(7301,))
    upstream = Upstream()

    _run_live(path, upstream, first, second)

    assert upstream.fetched == [7301]
    assert (_used(conn, broke), _used(conn, funded)) == (0, 1)


def test_players_of_ended_sessions_are_not_fetched(db) -> None:
    """提交名单后立刻结束对局，排队中的抓取不能借此绕过计量。"""
    path, conn = db
    owner = _site_user(conn, "quitter", quota=5)
    session_id = _live_session(conn, owner, client_id="end-right-away", userids=(7401, 7402))
    worker = LiveFetchWorker(db_path=str(path), fetch=Upstream().fetch, retry_delay_seconds=0)
    assert worker.enqueue_session(session_id)
    live_service.end_session(conn, session_id)
    calls: list[int] = []
    worker.fetch = lambda userid: calls.append(userid) or _profile(userid)
    worker.start()
    try:
        assert worker.wait_idle()
    finally:
        worker.stop()
    assert calls == []
    assert _used(conn, owner) == 0


# ---------------------------------------------------------------- 批量查询

def _lookup_job(conn, *, owner: int | None, names: list[str], request_id: str) -> str:
    job_id, created = lookup_service.create_job(
        conn, fingerprint="fp-quota", client_request_id=request_id, scope="tank_realistic",
        entries=[{"entry_id": f"e{i}", "nickname": n} for i, n in enumerate(names)],
        ttl_seconds=3600, owner_user_id=owner)
    assert created
    return job_id


def _entries(conn, job_id: str):
    return conn.execute(
        """SELECT nickname, user_id, resolution_state, stats_state, refresh_state, last_error
           FROM lookup_entry WHERE job_id = ? ORDER BY ordinal""",
        (job_id,),
    ).fetchall()


def test_lookup_device_jobs_are_metered_and_fall_back_to_cache(db) -> None:
    path, conn = db
    owner = _site_user(conn, "batcher", quota=1)
    stale = (datetime.now(timezone.utc) - timedelta(days=2)).strftime(TIME_FMT)
    conn.execute("INSERT INTO user (id, nickname, datetime) VALUES (8002, 'Cached', ?)", (stale,))
    conn.execute(
        """INSERT INTO leaderboard_stat (datetime, user_id, scope, period, victories, sessions,
                                         spawns, kills, deaths, score, win_rate)
           VALUES (?, 8002, 'tank_realistic', 'total', 30, 50, 90, 70, 60, 50000, 0.6)""",
        (stale,),
    )
    job_id = _lookup_job(conn, owner=owner, names=["Fresh", "Cached"], request_id="metered-job-01")
    upstream = Upstream({"Fresh": 8001, "Cached": 8002})
    LookupWorker(db_path=str(path), fetch=upstream.fetch, resolve=upstream.resolve,
                 retry_delay_seconds=0)._process_job(job_id)

    assert upstream.resolved == ["Fresh", "Cached"]
    assert upstream.fetched == [8001]
    assert _used(conn, owner) == 1
    fresh, cached = _entries(conn, job_id)
    assert (fresh["stats_state"], fresh["refresh_state"]) == ("ready", "refreshed")
    assert (cached["stats_state"], cached["refresh_state"]) == ("ready", "refresh_failed")
    assert auth.FETCH_QUOTA_EXHAUSTED in cached["last_error"]


def test_lookup_jobs_without_quota_make_no_upstream_requests(db) -> None:
    path, conn = db
    owner = _site_user(conn, "empty", quota=0)
    job_id = _lookup_job(conn, owner=owner, names=["A_pilot", "B_pilot"], request_id="empty-job-01")
    upstream = Upstream({"A_pilot": 8101, "B_pilot": 8102})
    LookupWorker(db_path=str(path), fetch=upstream.fetch, resolve=upstream.resolve,
                 retry_delay_seconds=0)._process_job(job_id)

    assert upstream.resolved == [] and upstream.fetched == []
    assert {row["resolution_state"] for row in _entries(conn, job_id)} == {"failed"}
    assert {row["last_error"] for row in _entries(conn, job_id)} == {auth.FETCH_QUOTA_EXHAUSTED}


def test_lookup_jobs_from_legacy_api_keys_are_not_metered(db) -> None:
    path, conn = db
    job_id = _lookup_job(conn, owner=None, names=["Legacy_one", "Legacy_two"],
                         request_id="legacy-key-01")
    upstream = Upstream({"Legacy_one": 8201, "Legacy_two": 8202})
    LookupWorker(db_path=str(path), fetch=upstream.fetch, resolve=upstream.resolve,
                 retry_delay_seconds=0)._process_job(job_id)
    assert sorted(upstream.fetched) == [8201, 8202]


def test_lookup_api_records_the_device_token_owner(db, monkeypatch) -> None:
    path, conn = db
    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", str(path))
    from app.api import lookup as lookup_api
    from app.lookup.auth import reset_lookup_quota

    reset_lookup_quota()
    monkeypatch.setattr(lookup_api, "queue_lookup_job", lambda job_id: True)
    owner = _site_user(conn, "device_owner", quota=3)
    token = auth.issue_device_token(
        conn, auth.User(id=owner, username="device_owner", role="user", daily_quota=3))
    api = FastAPI()
    api.include_router(lookup_api.router)
    res = TestClient(api).post(
        "/api/v1/lookup/jobs", headers={"Authorization": f"Bearer {token}"},
        json={"client_request_id": "device-owner-01", "scope": "tank_realistic",
              "entries": [{"entry_id": "e0", "nickname": "SomePilot"}]})
    assert res.status_code == 202, res.text
    stored = conn.execute("SELECT owner_user_id FROM lookup_job WHERE id = ?",
                          (res.json()["job_id"],)).fetchone()
    assert stored["owner_user_id"] == owner

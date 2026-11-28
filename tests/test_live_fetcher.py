from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from app.db import connect, init_schema
from app.decode.charblk import parse
from app.gaijin.client import AmbiguousUserError, NoDataError, UserSearchResult
from app.ingest.extract import extract
from app.live import service
from app.live.fetcher import LiveFetchWorker, ResolveTask

from tests.fictional_wt import sample_stats  # noqa: E402

def test_live_worker_fetches_missing_scope_and_updates_snapshot(tmp_path) -> None:
    data = sample_stats()
    path = tmp_path / "worker.sqlite3"
    conn = connect(path)
    init_schema(conn)
    created, _ = service.create_session(
        conn,
        client_session_id="fetch-worker-client-01",
        domain="ground",
        mode="historical",
        owner_user_id=0,
    )
    before, _ = service.submit_roster(
        conn,
        created["session_id"],
        revision=1,
        teams={
            "friendly": [
                {
                    "row": 0,
                    "raw_name": data.user.nickname,
                    "confidence": 1.0,
                    "userid": data.user.userid,
                }
            ],
            "enemy": [],
        },
        roster_hash=None,
        provider="fixture",
        captured_at=None,
    )
    assert before["teams"]["friendly"][0]["stats_state"] == "pending"
    before_version = before["version"]
    conn.close()

    calls = []

    def fake_fetch(userid: int):
        calls.append(userid)
        return data

    worker = LiveFetchWorker(db_path=str(path), fetch=fake_fetch)
    assert worker.enqueue_session(created["session_id"]) == [data.user.userid]
    assert worker.enqueue_session(created["session_id"]) == []
    worker.start()
    try:
        assert worker.wait_idle()
    finally:
        worker.stop()

    conn = connect(path)
    try:
        after = service._snapshot_unchecked(conn, created["session_id"])
    finally:
        conn.close()
    assert calls == [data.user.userid]
    assert after["version"] > before_version
    assert after["teams"]["friendly"][0]["resolution_state"] == "resolved"
    assert after["teams"]["friendly"][0]["stats_state"] == "ready"
    assert after["teams"]["friendly"][0]["battles"] == 125


def test_live_worker_resolves_exact_nickname_then_fetches_stats(tmp_path) -> None:
    data = sample_stats()
    path = tmp_path / "resolver.sqlite3"
    conn = connect(path)
    init_schema(conn)
    created, _ = service.create_session(
        conn,
        client_session_id="resolver-worker-client",
        domain="ground",
        mode="historical",
        owner_user_id=0,
    )
    service.submit_roster(
        conn,
        created["session_id"],
        revision=1,
        teams={
            "friendly": [],
            "enemy": [
                {
                    "row": 0,
                    "raw_name": data.user.nickname,
                    "confidence": 0.94,
                }
            ],
        },
        roster_hash=None,
        provider="fixture",
        captured_at=None,
    )
    conn.close()

    resolved = []

    def fake_resolve(nickname: str):
        resolved.append(nickname)
        return UserSearchResult(data.user.userid, data.user.nickname)

    worker = LiveFetchWorker(
        db_path=str(path),
        fetch=lambda userid: data,
        resolve=fake_resolve,
    )
    worker.enqueue_session(created["session_id"])
    worker.start()
    try:
        assert worker.wait_idle()
    finally:
        worker.stop()
    conn = connect(path)
    try:
        snapshot = service._snapshot_unchecked(conn, created["session_id"])
    finally:
        conn.close()
    player = snapshot["teams"]["enemy"][0]
    assert resolved == [data.user.nickname]
    assert player["userid"] == data.user.userid
    assert player["resolution_state"] == "resolved"
    assert player["stats_state"] == "ready"


@pytest.mark.parametrize(
    ("case", "raw_name", "returned_name"),
    [
        (
            "cyrillic-fallback",
            "ТЕСТОВAЯПТИЦА#1",
            "ТЕСТОВАЯПТИЦА#1",
        ),
        ("halfwidth-kana", "ﾌﾟﾚｲﾔｰA", "ﾌﾟﾚｲﾔｰA"),
    ],
)
def test_live_worker_accepts_safe_script_candidates_without_rewriting(
    tmp_path,
    case: str,
    raw_name: str,
    returned_name: str,
) -> None:
    data = sample_stats()
    path = tmp_path / f"resolver-{case}.sqlite3"
    conn = connect(path)
    init_schema(conn)
    created, _ = service.create_session(
        conn,
        client_session_id=f"resolver-{case}",
        domain="ground",
        mode="historical",
        owner_user_id=0,
    )
    service.submit_roster(
        conn,
        created["session_id"],
        revision=1,
        teams={
            "friendly": [],
            "enemy": [
                {"row": 0, "raw_name": raw_name, "confidence": 0.94}
            ],
        },
        roster_hash=None,
        provider="fixture",
        captured_at=None,
    )
    conn.close()

    resolved_inputs = []

    def resolve(nickname: str):
        resolved_inputs.append(nickname)
        return UserSearchResult(data.user.userid, returned_name)

    worker = LiveFetchWorker(
        db_path=str(path),
        fetch=lambda _userid: data,
        resolve=resolve,
    )
    worker.enqueue_session(created["session_id"])
    worker.start()
    try:
        assert worker.wait_idle()
    finally:
        worker.stop()

    conn = connect(path)
    try:
        player = service._snapshot_unchecked(conn, created["session_id"])[
            "teams"
        ]["enemy"][0]
    finally:
        conn.close()
    assert resolved_inputs == [raw_name]
    assert player["userid"] == data.user.userid
    assert player["resolution_state"] == "resolved"
    assert player["stats_state"] == "ready"


def _explicit_player_session(tmp_path, client_session_id: str):
    data = sample_stats()
    path = tmp_path / f"{client_session_id}.sqlite3"
    conn = connect(path)
    init_schema(conn)
    created, _ = service.create_session(
        conn,
        client_session_id=client_session_id,
        domain="ground",
        mode="historical",
        owner_user_id=0,
    )
    before, _ = service.submit_roster(
        conn,
        created["session_id"],
        revision=1,
        teams={
            "friendly": [
                {
                    "row": 0,
                    "raw_name": data.user.nickname,
                    "confidence": 1.0,
                    "userid": data.user.userid,
                }
            ],
            "enemy": [],
        },
        roster_hash=None,
        provider="fixture",
        captured_at=None,
    )
    conn.close()
    return path, created["session_id"], data, before["version"]


def test_live_fetch_retries_transient_failure_then_becomes_ready(tmp_path) -> None:
    path, session_id, data, _ = _explicit_player_session(
        tmp_path, "fetch-transient-retry"
    )
    calls = 0

    def flaky_fetch(userid: int):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise RuntimeError("temporary upstream failure")
        return data

    worker = LiveFetchWorker(
        db_path=str(path),
        fetch=flaky_fetch,
        retry_delay_seconds=0,
    )
    worker.enqueue_session(session_id)
    worker.start()
    try:
        assert worker.wait_idle()
    finally:
        worker.stop()

    conn = connect(path)
    try:
        player = service._snapshot_unchecked(conn, session_id)["teams"]["friendly"][0]
    finally:
        conn.close()
    assert calls == 3
    assert player["stats_state"] == "ready"
    assert player["last_error"] is None


def test_live_fetch_no_data_is_permanent_and_visible(tmp_path) -> None:
    path, session_id, _, before_version = _explicit_player_session(
        tmp_path, "fetch-permanent-failure"
    )
    calls = 0

    def no_data(userid: int):
        nonlocal calls
        calls += 1
        raise NoDataError(f"userid={userid} has no public data")

    worker = LiveFetchWorker(
        db_path=str(path),
        fetch=no_data,
        retry_delay_seconds=0,
    )
    worker.enqueue_session(session_id)
    worker.start()
    try:
        assert worker.wait_idle()
    finally:
        worker.stop()

    conn = connect(path)
    try:
        after = service._snapshot_unchecked(conn, session_id)
    finally:
        conn.close()
    player = after["teams"]["friendly"][0]
    assert calls == 1
    assert after["version"] > before_version
    assert player["stats_state"] == "failed"
    assert "no public data" in player["last_error"]
    assert worker.enqueue_session(session_id) == []


@pytest.mark.parametrize(
    ("case", "expected"),
    [("not_found", "not_found"), ("ambiguous", "ambiguous"), ("failed", "failed")],
)
def test_live_resolver_terminal_states_are_visible(
    tmp_path,
    case: str,
    expected: str,
) -> None:
    path = tmp_path / f"resolve-{case}.sqlite3"
    conn = connect(path)
    init_schema(conn)
    created, _ = service.create_session(
        conn,
        client_session_id=f"resolve-terminal-{case}",
        domain="ground",
        mode="historical",
        owner_user_id=0,
    )
    service.submit_roster(
        conn,
        created["session_id"],
        revision=1,
        teams={
            "friendly": [],
            "enemy": [{"row": 0, "raw_name": "Unknown_Name", "confidence": 0.8}],
        },
        roster_hash=None,
        provider="fixture",
        captured_at=None,
    )
    conn.close()
    calls = 0

    def resolve(_nickname: str):
        nonlocal calls
        calls += 1
        if case == "not_found":
            return None
        if case == "ambiguous":
            raise AmbiguousUserError("multiple exact users")
        raise RuntimeError("contact service unavailable")

    worker = LiveFetchWorker(
        db_path=str(path),
        fetch=lambda _userid: pytest.fail("fetch must not run"),
        resolve=resolve,
        retry_delay_seconds=0,
    )
    worker.enqueue_session(created["session_id"])
    worker.start()
    try:
        assert worker.wait_idle()
    finally:
        worker.stop()

    conn = connect(path)
    try:
        player = service._snapshot_unchecked(conn, created["session_id"])["teams"]["enemy"][0]
    finally:
        conn.close()
    assert calls == (3 if case == "failed" else 1)
    assert player["resolution_state"] == expected
    assert player["stats_state"] == expected


def test_live_resolver_retries_transient_failure_then_fetches(tmp_path) -> None:
    data = sample_stats()
    path = tmp_path / "resolve-transient.sqlite3"
    conn = connect(path)
    init_schema(conn)
    created, _ = service.create_session(
        conn,
        client_session_id="resolve-transient",
        domain="ground",
        mode="historical",
        owner_user_id=0,
    )
    service.submit_roster(
        conn,
        created["session_id"],
        revision=1,
        teams={
            "friendly": [],
            "enemy": [
                {"row": 0, "raw_name": data.user.nickname, "confidence": 0.9}
            ],
        },
        roster_hash=None,
        provider="fixture",
        captured_at=None,
    )
    conn.close()
    calls = 0

    def resolve(nickname: str):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise RuntimeError("temporary contact failure")
        return UserSearchResult(data.user.userid, nickname)

    worker = LiveFetchWorker(
        db_path=str(path),
        fetch=lambda _userid: data,
        resolve=resolve,
        retry_delay_seconds=0,
    )
    worker.enqueue_session(created["session_id"])
    worker.start()
    try:
        assert worker.wait_idle()
    finally:
        worker.stop()

    conn = connect(path)
    try:
        player = service._snapshot_unchecked(conn, created["session_id"])["teams"]["enemy"][0]
    finally:
        conn.close()
    assert calls == 3
    assert player["resolution_state"] == "resolved"
    assert player["stats_state"] == "ready"


@pytest.mark.parametrize("keep_zero_session_sentinel", [False, True])
def test_successful_fetch_without_current_scope_stats_is_terminal(
    tmp_path,
    keep_zero_session_sentinel: bool,
) -> None:
    source = sample_stats()
    data = (
        source
        if keep_zero_session_sentinel
        else replace(
            source,
            leaderboard_stats=[
                stat
                for stat in source.leaderboard_stats
                if not (
                    stat.scope == "tank_simulation"
                    and stat.period == "total"
                )
            ],
        )
    )
    path = tmp_path / f"no-scope-{keep_zero_session_sentinel}.sqlite3"
    conn = connect(path)
    init_schema(conn)
    created, _ = service.create_session(
        conn,
        client_session_id=f"no-scope-{keep_zero_session_sentinel}",
        domain="ground",
        mode="simulation",
        owner_user_id=0,
    )
    before, _ = service.submit_roster(
        conn,
        created["session_id"],
        revision=1,
        teams={
            "friendly": [
                {
                    "row": 0,
                    "raw_name": data.user.nickname,
                    "confidence": 1.0,
                    "userid": data.user.userid,
                }
            ],
            "enemy": [],
        },
        roster_hash=None,
        provider="fixture",
        captured_at=None,
    )
    conn.close()

    worker = LiveFetchWorker(
        db_path=str(path),
        fetch=lambda _userid: data,
        retry_delay_seconds=0,
    )
    assert worker.enqueue_session(created["session_id"]) == [data.user.userid]
    worker.start()
    try:
        assert worker.wait_idle()
    finally:
        worker.stop()

    conn = connect(path)
    try:
        after = service._snapshot_unchecked(conn, created["session_id"])
    finally:
        conn.close()
    player = after["teams"]["friendly"][0]
    assert after["version"] > before["version"]
    assert after["state"] == "ready"
    assert after["progress"]["ready"] == 0
    assert player["resolution_state"] == "resolved"
    assert player["stats_state"] == "no_stats"
    assert player["battles"] is None
    assert player["last_error"] is None
    assert worker.enqueue_session(created["session_id"]) == []


def test_recovery_only_queues_recent_bounded_sessions_at_low_priority(
    tmp_path,
) -> None:
    path = tmp_path / "bounded-recovery.sqlite3"
    conn = connect(path)
    init_schema(conn)
    session_ids = []
    for index in range(3):
        created, _ = service.create_session(
            conn,
            client_session_id=f"recovery-session-{index}",
            domain="ground",
            mode="historical",
            owner_user_id=0,
        )
        session_ids.append(created["session_id"])
        service.submit_roster(
            conn,
            created["session_id"],
            revision=1,
            teams={
                "friendly": [],
                "enemy": [
                    {
                        "row": 0,
                        "raw_name": f"Recovery_{index}",
                        "confidence": 0.9,
                    }
                ],
            },
            roster_hash=None,
            provider="fixture",
            captured_at=None,
        )
    conn.execute(
        "UPDATE live_session SET last_seen_at = datetime('now', '-5 minutes') "
        "WHERE id = ?",
        (session_ids[0],),
    )
    conn.execute(
        "UPDATE live_session SET last_seen_at = datetime('now', '-10 seconds') "
        "WHERE id = ?",
        (session_ids[1],),
    )
    conn.execute(
        "UPDATE live_session SET last_seen_at = datetime('now') WHERE id = ?",
        (session_ids[2],),
    )
    conn.close()

    worker = LiveFetchWorker(
        db_path=str(path),
        recovery_window_seconds=90,
        recovery_session_limit=1,
    )
    worker.recover()

    assert worker._queued == {
        ("resolve", session_ids[2], "enemy", 0, "Recovery_2"): 10
    }


def test_current_task_is_promoted_ahead_of_recovery_backlog(tmp_path) -> None:
    worker = LiveFetchWorker(db_path=str(tmp_path / "priority.sqlite3"))
    promoted = ResolveTask("m_current", "enemy", 0, "Current")
    for index in range(16):
        worker.enqueue_resolution(
            ResolveTask(f"m_old_{index}", "enemy", 0, f"Old_{index}"),
            priority=10,
        )
    worker.enqueue_resolution(promoted, priority=10)
    assert worker.enqueue_resolution(promoted, priority=0) is True

    priority, _sequence, first = worker.tasks.get_nowait()
    worker.tasks.task_done()
    assert priority == 0
    assert first == promoted

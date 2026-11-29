"""后台刷新的失败退避：一直抓不到的玩家不能把正常玩家饿死。

回归场景：封号/注销的玩家每次抓取都失败，datetime 永远最旧；旧实现按 datetime
取最旧的 40 个、固定 30 分钟退避（恰好等于扫描间隔），于是每轮 40 个名额全花在
这些坏 ID 上，正常过期的玩家一个都刷不到，还每轮白烧 40 次号池请求。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import app.db as db_module
from app import scheduler
from app.accounts.pool import NoAccountAvailable
from app.db import (
    FAILURE_BACKOFF_MAX_MINUTES,
    FAILURE_BACKOFF_MINUTES,
    TIME_FMT,
    connect,
    failure_backoff_minutes,
    freshness,
    init_schema,
    mark_failure,
)
from app.gaijin.client import NoDataError
from app.ingest import extract as extract_module
from app.ingest.extract import Extracted, UnitStat, UserRecord
from app.ingest.store import Store
from app.web import site


def _ago(**delta) -> str:
    return (datetime.now(timezone.utc) - timedelta(**delta)).strftime(TIME_FMT)


@pytest.fixture
def conn(tmp_path, monkeypatch):
    path = tmp_path / "refresh.sqlite3"
    connection = connect(path)
    init_schema(connection)
    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", str(path))
    yield connection
    connection.close()


def _profile(userid: int) -> Extracted:
    return Extracted(
        user=UserRecord(userid=userid, nickname=f"pilot{userid}"),
        unit_stats=[UnitStat(unit="test_tank", gamemode="historical", spawns=3,
                             victories=1, defeats=1)],
    )


class FakeClient:
    def __init__(self, dead: set[int], error: Exception | None = None) -> None:
        self.dead = dead
        self.error = error
        self.calls: list[int] = []

    def fetch_userstat(self, userid: int):
        self.calls.append(userid)
        if self.error is not None:
            raise self.error
        if userid in self.dead:
            raise NoDataError(f"userid={userid} has no public data")
        return userid


@pytest.fixture
def fake_upstream(monkeypatch):
    monkeypatch.setattr(extract_module, "extract", _profile)

    def install(client: FakeClient) -> FakeClient:
        monkeypatch.setattr(site, "_client", client)
        return client

    return install


def _fail_count(conn, userid: int) -> int:
    return conn.execute(
        "SELECT fetch_fail_count FROM user WHERE id = ?", (userid,)
    ).fetchone()[0]


# ---------------------------------------------------------------- 退避时长

def test_backoff_starts_at_the_base_and_doubles_up_to_the_cap() -> None:
    assert failure_backoff_minutes(0) == FAILURE_BACKOFF_MINUTES
    assert failure_backoff_minutes(1) == FAILURE_BACKOFF_MINUTES
    assert failure_backoff_minutes(2) == 2 * FAILURE_BACKOFF_MINUTES
    assert failure_backoff_minutes(3) == 4 * FAILURE_BACKOFF_MINUTES
    assert failure_backoff_minutes(12) == FAILURE_BACKOFF_MAX_MINUTES
    assert failure_backoff_minutes(10**9) == FAILURE_BACKOFF_MAX_MINUTES


def test_repeated_failures_lengthen_the_backoff(conn) -> None:
    for _ in range(3):
        mark_failure(conn, 7, "NO_DATA")
    assert _fail_count(conn, 7) == 3                 # 第三次失败 → 退避 120 分钟
    conn.execute("UPDATE user SET fetch_failed_at = ? WHERE id = 7", (_ago(minutes=61),))
    assert freshness(conn, 7)["stale"] is False
    conn.execute("UPDATE user SET fetch_failed_at = ? WHERE id = 7", (_ago(minutes=121),))
    assert freshness(conn, 7)["stale"] is True


def test_failures_that_are_not_the_players_fault_keep_the_base_backoff(conn) -> None:
    mark_failure(conn, 8, "pool exhausted", count=False)
    mark_failure(conn, 8, "pool exhausted", count=False)
    assert _fail_count(conn, 8) == 0
    assert freshness(conn, 8)["stale"] is False      # 仍然进入基础退避


def test_a_successful_save_resets_the_failure_count(conn) -> None:
    mark_failure(conn, 9, "NO_DATA")
    mark_failure(conn, 9, "NO_DATA")
    Store(conn).save(_profile(9))
    row = conn.execute(
        "SELECT fetch_failed_at, fetch_error, fetch_fail_count FROM user WHERE id = 9"
    ).fetchone()
    assert tuple(row) == (None, None, 0)


def test_sql_selection_agrees_with_python_backoff(conn) -> None:
    """scheduler 的 SQL 退避条件和 freshness() 必须给出同一个答案。"""
    userid = 100
    for count in range(0, 14):
        minutes = failure_backoff_minutes(count)
        for elapsed in (minutes - 1, minutes + 1):
            conn.execute(
                """INSERT INTO user (id, nickname, datetime, fetch_failed_at,
                                     fetch_error, fetch_fail_count)
                   VALUES (?, 'p', ?, ?, 'NO_DATA', ?)""",
                (userid, _ago(days=30), _ago(minutes=elapsed), count),
            )
            userid += 1
    selected = set(scheduler._stale_userids(conn, 10_000))
    expected = {
        row[0] for row in conn.execute("SELECT id FROM user")
        if freshness(conn, row[0])["stale"]
    }
    assert selected == expected
    assert 0 < len(selected) < userid - 100


# ---------------------------------------------------------------- 后台刷新

def test_permanently_failing_players_no_longer_starve_healthy_ones(conn, fake_upstream) -> None:
    dead = set(range(1, 41))
    healthy = set(range(500, 510))
    for uid in dead:
        conn.execute("INSERT INTO user (id, nickname, datetime) VALUES (?,?,?)",
                     (uid, f"gone{uid}", _ago(days=9)))
    for uid in healthy:
        conn.execute("INSERT INTO user (id, nickname, datetime) VALUES (?,?,?)",
                     (uid, f"live{uid}", _ago(days=1)))
    client = fake_upstream(FakeClient(dead))

    def next_round() -> set[int]:
        client.calls.clear()
        scheduler.refresh_round(limit=40)
        # 模拟两轮之间的 30 分钟扫描间隔
        conn.execute("UPDATE user SET fetch_failed_at = ? WHERE fetch_failed_at IS NOT NULL",
                     (_ago(minutes=31),))
        return set(client.calls)

    assert next_round() == dead                      # 第一轮：40 个最旧的坏 ID
    second = next_round()
    assert healthy <= second                         # 第二轮：正常玩家排在反复失败的前面
    assert all(not freshness(conn, uid)["stale"] for uid in healthy)
    third = next_round()
    assert len(third) < len(dead)                    # 坏 ID 的退避在拉长，不再每轮全量重试
    assert third.isdisjoint(healthy)


def test_pool_outage_ends_the_round_without_blaming_players(conn, fake_upstream) -> None:
    for uid in (1, 2, 3):
        conn.execute("INSERT INTO user (id, nickname, datetime) VALUES (?,?,?)",
                     (uid, f"p{uid}", _ago(days=2)))
    client = fake_upstream(FakeClient(set(), error=NoAccountAvailable("all accounts cooling down")))

    result = scheduler.refresh_round(limit=40)

    assert client.calls == [1]                       # 第一次就发现号池不可用，后面不再白试
    assert result["refreshed"] == 0 and result["failed"] == 0
    failed_rows = conn.execute(
        "SELECT COUNT(*) FROM user WHERE fetch_failed_at IS NOT NULL").fetchone()[0]
    assert failed_rows == 0


def test_old_databases_gain_the_failure_counter(tmp_path) -> None:
    conn = connect(tmp_path / "old.sqlite3")
    conn.execute(
        """CREATE TABLE user (id INTEGER PRIMARY KEY, clan_id INTEGER, nickname TEXT,
                              clan_member_role_id TEXT, last_day TEXT, register_day TEXT,
                              selected_title_id INTEGER, icon_id TEXT, frame_id INTEGER,
                              background_id INTEGER, datetime TEXT,
                              fetch_failed_at TEXT, fetch_error TEXT)"""
    )
    conn.execute("INSERT INTO user (id, fetch_failed_at, fetch_error) VALUES (1, ?, 'x')",
                 (_ago(minutes=5),))
    init_schema(conn)
    assert _fail_count(conn, 1) == 0
    assert freshness(conn, 1)["stale"] is False
    conn.close()

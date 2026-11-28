"""落库集成测试（SQLite）。

每个测试用临时库，互不干扰 —— 之前 MariaDB 版本因为共用一个库，
「首次写入」在非空库上会变成 0 条，测试不可重入。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import connect, init_schema  # noqa: E402
from app.ingest.store import Store  # noqa: E402

from tests.fictional_wt import sample_stats  # noqa: E402

@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "test.sqlite3")
    init_schema(connection)
    yield connection
    connection.close()


def test_writes_all_unit_stats(conn) -> None:
    data = sample_stats()
    written = Store(conn).save(data)
    assert written["unit_stat"] == len(data.unit_stats)

    count = conn.execute(
        "SELECT COUNT(*) FROM unit_stat WHERE user_id = ?", (data.user.userid,)
    ).fetchone()[0]
    assert count == len(data.unit_stats)


def test_writes_leaderboard_stats(conn) -> None:
    data = sample_stats()
    written = Store(conn).save(data)
    assert written["leaderboard_stat"] == len(data.leaderboard_stats)

    row = conn.execute(
        """SELECT sessions, average_score, win_rate, kd, kr
           FROM leaderboard_stat
           WHERE user_id = ? AND scope = 'tank_realistic' AND period = 'total'""",
        (data.user.userid,),
    ).fetchone()
    assert row is not None
    assert row["sessions"] == 125
    assert row["average_score"] == pytest.approx(1200, rel=1e-5)


def test_user_and_clan_persisted(conn) -> None:
    data = sample_stats()
    Store(conn).save(data)

    row = conn.execute(
        "SELECT u.nickname, c.tag FROM user u LEFT JOIN clan c ON c.id = u.clan_id "
        "WHERE u.id = ?", (data.user.userid,)
    ).fetchone()
    assert row is not None, "玩家没写进库"
    assert row["nickname"] == data.user.nickname
    assert row["tag"] == data.user.clan_tag, "中队没跟着落库（外键那步漏了）"


def test_totals_survive_round_trip(conn) -> None:
    """库里各模式的出击合计必须和抽取结果一致。"""
    data = sample_stats()
    Store(conn).save(data)

    expected: dict[str, int] = {}
    for stat in data.unit_stats:
        expected[stat.gamemode] = expected.get(stat.gamemode, 0) + stat.spawns

    actual = {
        row[0]: row[1]
        for row in conn.execute(
            """SELECT g.name, SUM(s.spawns) FROM unit_stat s
               JOIN gamemode g ON g.id = s.gamemode_id
               WHERE s.user_id = ? GROUP BY g.name""",
            (data.user.userid,),
        )
    }
    assert actual == expected


def test_snapshots_accumulate(conn) -> None:
    """保留历史：同一玩家抓两次应当有两批快照，而不是覆盖。"""
    data = sample_stats("bravo")
    store = Store(conn)
    store.save(data, when="2026-08-01 00:00:00")
    store.save(data, when="2026-08-02 00:00:00")

    stamps = [
        row[0] for row in conn.execute(
            "SELECT DISTINCT datetime FROM unit_stat WHERE user_id = ? ORDER BY 1",
            (data.user.userid,),
        )
    ]
    assert stamps == ["2026-08-01 00:00:00", "2026-08-02 00:00:00"]


def test_modifications_deduplicate_on_rerun(conn) -> None:
    """改装记录只在状态变化时新增，重复抓取不该产生冗余行。"""
    data = sample_stats()
    store = Store(conn)

    first = store.save(data)
    assert first["modification"] > 0, "首次写入应当插入改装记录"

    second = store.save(data)
    assert second["modification"] == 0, (
        f"重复写入产生了 {second['modification']} 条冗余改装记录"
    )


def test_two_players_coexist(conn) -> None:
    store = Store(conn)
    a = sample_stats()
    b = sample_stats("charlie")
    assert a.user.userid != b.user.userid

    store.save(a)
    store.save(b)

    for data in (a, b):
        count = conn.execute(
            "SELECT COUNT(*) FROM unit_stat WHERE user_id = ?", (data.user.userid,)
        ).fetchone()[0]
        assert count == len(data.unit_stats), f"{data.user.nickname} 的数据不完整"


def test_failed_fetch_marker_cleared_on_success(conn) -> None:
    """先前抓取失败的记录，成功后必须清掉失败标记，否则会一直处于退避状态。"""
    from app.db import mark_failure

    data = sample_stats("bravo")
    mark_failure(conn, data.user.userid, "TOKEN_REQUIRED")
    assert conn.execute(
        "SELECT fetch_failed_at FROM user WHERE id = ?", (data.user.userid,)
    ).fetchone()[0] is not None

    Store(conn).save(data)
    row = conn.execute(
        "SELECT fetch_failed_at, fetch_error FROM user WHERE id = ?",
        (data.user.userid,),
    ).fetchone()
    assert row["fetch_failed_at"] is None and row["fetch_error"] is None

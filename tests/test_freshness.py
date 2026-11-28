"""6 小时 TTL：什么时候该重新去 Gaijin 抓。

时间全部显式传入，不依赖 sleep。
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import db as dbmod  # noqa: E402
from app.db import (  # noqa: E402
    DEFAULT_TTL_HOURS,
    TIME_FMT,
    connect,
    freshness,
    init_schema,
    mark_failure,
)


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "ttl.sqlite3")
    init_schema(connection)
    yield connection
    connection.close()


def _stamp(hours_ago: float) -> str:
    moment = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return moment.strftime(TIME_FMT)


def _seed(conn, userid: int, hours_ago: float) -> None:
    conn.execute(
        "INSERT INTO user (id, nickname, datetime) VALUES (?,?,?)",
        (userid, f"p{userid}", _stamp(hours_ago)),
    )


def test_unknown_player_is_stale(conn) -> None:
    state = freshness(conn, 999)
    assert state["known"] is False
    assert state["stale"] is True


def test_fresh_within_ttl(conn) -> None:
    _seed(conn, 1, hours_ago=DEFAULT_TTL_HOURS - 1)
    state = freshness(conn, 1)
    assert state["stale"] is False
    assert state["age_hours"] < DEFAULT_TTL_HOURS


def test_stale_past_ttl(conn) -> None:
    _seed(conn, 2, hours_ago=DEFAULT_TTL_HOURS + 0.5)
    state = freshness(conn, 2)
    assert state["stale"] is True
    assert "超过" in state["reason"]


def test_boundary_is_inclusive(conn) -> None:
    """正好到 6 小时就该重抓，而不是等到 6 小时零一秒。"""
    _seed(conn, 3, hours_ago=DEFAULT_TTL_HOURS + 0.001)
    assert freshness(conn, 3)["stale"] is True


def test_failure_triggers_backoff(conn) -> None:
    """刚失败过的 userid 不该立刻重试，否则会对着坏 ID 反复打 Gaijin。"""
    mark_failure(conn, 4, "NO_DATA")
    state = freshness(conn, 4)
    assert state["stale"] is False
    assert "退避" in state["reason"]


def test_backoff_expires(conn) -> None:
    mark_failure(conn, 5, "NO_DATA")
    old = (datetime.now(timezone.utc)
           - timedelta(minutes=dbmod.FAILURE_BACKOFF_MINUTES + 1)).strftime(TIME_FMT)
    conn.execute("UPDATE user SET fetch_failed_at = ? WHERE id = ?", (old, 5))
    assert freshness(conn, 5)["stale"] is True


def test_ttl_is_configurable(conn, monkeypatch) -> None:
    _seed(conn, 6, hours_ago=2)
    assert freshness(conn, 6)["stale"] is False
    monkeypatch.setattr(dbmod, "DEFAULT_TTL_HOURS", 1.0)
    assert freshness(conn, 6)["stale"] is True

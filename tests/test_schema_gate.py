"""请求路径不再每次跑 init_schema。

以前 site.db() / accounts_routes._db() 每个请求都执行整个建表脚本，其中
modification_status 的 upsert 每次真实改 3 行 —— 每个 GET 都是一次写事务，
别的连接持写锁时页面就跟着排队。现在改成看 PRAGMA user_version：
已是当前版本就只读一下文件头，不拿写锁。
"""

from __future__ import annotations

import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.db as db_module
from app.db import SCHEMA_VERSION, connect, ensure_schema, init_schema
from app.web.accounts_routes import router as accounts_router
from app.web.site import router as site_router


def _version(conn) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def test_init_schema_records_the_schema_version(tmp_path) -> None:
    conn = connect(tmp_path / "v.sqlite3")
    init_schema(conn)
    assert _version(conn) == SCHEMA_VERSION
    conn.close()


def test_ensure_schema_creates_a_brand_new_database(tmp_path) -> None:
    conn = connect(tmp_path / "new.sqlite3")
    ensure_schema(conn)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"user", "unit_stat", "account_user", "live_session"} <= tables
    assert _version(conn) == SCHEMA_VERSION
    conn.close()


def test_ensure_schema_migrates_an_outdated_database(tmp_path) -> None:
    conn = connect(tmp_path / "old.sqlite3")
    init_schema(conn)
    conn.execute("PRAGMA user_version = 0")      # 模拟升级前建的库
    ensure_schema(conn)
    assert _version(conn) == SCHEMA_VERSION
    conn.close()


def test_ensure_schema_on_a_current_database_neither_writes_nor_needs_the_write_lock(tmp_path) -> None:
    path = tmp_path / "busy.sqlite3"
    conn = connect(path)
    init_schema(conn)
    conn.close()

    writer = sqlite3.connect(path, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")            # 另一个连接正持有写锁
    writer.execute("UPDATE user SET nickname = nickname WHERE id = -1")
    reader = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        before = reader.total_changes
        ensure_schema(reader)                    # 要是还需要写锁，这里会立刻 "database is locked"
        assert reader.total_changes == before
    finally:
        reader.close()
        writer.execute("ROLLBACK")
        writer.close()


def test_read_only_pages_do_not_write_to_the_database(tmp_path, monkeypatch) -> None:
    path = tmp_path / "pages.sqlite3"
    conn = connect(path)
    init_schema(conn)
    conn.close()
    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", str(path))

    api = FastAPI()
    api.include_router(accounts_router)
    api.include_router(site_router)
    client = TestClient(api)
    # data_version 在「别的连接」提交写入后才会变；页面请求用的都是别的连接。
    monitor = sqlite3.connect(path, isolation_level=None)
    try:
        before = monitor.execute("PRAGMA data_version").fetchone()[0]
        for url in ("/", "/leaderboard", "/compare", "/login", "/register"):
            assert client.get(url).status_code == 200, url
        after = monitor.execute("PRAGMA data_version").fetchone()[0]
    finally:
        monitor.close()
    assert after == before, "read-only page requests committed a write"

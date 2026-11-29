"""SQLite 连接与建表。

选 SQLite 而非 MariaDB 的理由：这个量级（几百到几千玩家、百 MB 级）SQLite 绰绰有余，
而且常驻内存接近零、备份就是复制一个文件——部署在已经跑满服务的小 VPS 上，
省下的 400MB 比什么都实在。
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = os.environ.get("WT_DB", "data/wt.sqlite3")
SCHEMA_PATH = Path(__file__).resolve().parent.parent / "sql" / "schema.sqlite.sql"

#: 玩家数据超过这个时长就重新去 Gaijin 抓
DEFAULT_TTL_HOURS = float(os.environ.get("WT_TTL_HOURS", "6"))

#: 抓取失败后多久才允许再试，避免对着不存在的 userid 反复打。
#: 这是首次失败的退避；之后每连续失败一次翻倍，封顶 FAILURE_BACKOFF_MAX_MINUTES。
FAILURE_BACKOFF_MINUTES = 30
FAILURE_BACKOFF_MAX_MINUTES = 7 * 24 * 60
BACKOFF_MAX_DOUBLINGS = 16          # 2**16 × 30 分钟早已超过封顶，只为防移位溢出

TIME_FMT = "%Y-%m-%d %H:%M:%S"

#: 库结构版本，写在 SQLite 文件头的 ``PRAGMA user_version`` 里。
#: **改 sql/schema.sqlite.sql 或新增 _migrate_* 时必须 +1**，否则已初始化的库
#: 在请求路径上不会补跑新迁移（进程启动时的 init_schema 仍会照常执行）。
SCHEMA_VERSION = 3

_schema_lock = threading.Lock()


#: SQLite INTEGER 的上界。更大的 Python int 绑定成 SQL 参数时直接 OverflowError。
MAX_DB_INT = 2**63 - 1


def parse_userid(text: str | None) -> int | None:
    """把用户输入解析成 userid；不是纯 ASCII 数字或超出范围时返回 None。

    ``str.isdigit()`` 会放行 '²' 这类上标数字，``int()`` 却解析不了（以前直接 500）；
    超过 MAX_DB_INT 的数字则在查询 SQLite 时溢出。先截掉前导零再看长度，
    超长输入也不会撞上 Python 的整数转换位数上限。
    """
    text = (text or "").strip()
    if not text.isascii() or not text.isdecimal():
        return None
    digits = text.lstrip("0")
    if not digits or len(digits) > len(str(MAX_DB_INT)):
        return None
    value = int(digits)
    return value if value <= MAX_DB_INT else None


def now_text() -> str:
    return datetime.now(timezone.utc).strftime(TIME_FMT)


def parse_time(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.strptime(text, TIME_FMT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def connect(path: str | os.PathLike[str] | None = None) -> sqlite3.Connection:
    db_path = Path(path or DEFAULT_DB_PATH)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """建表 + 跑全部迁移。会写库，只该在启动、命令行工具或 ensure_schema 里调用。"""
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    _migrate_live_player(conn)
    _migrate_lookup_result_packet(conn)
    _migrate_live_session_owner(conn)
    _migrate_user_fetch_backoff(conn)
    _migrate_lookup_job_owner(conn)
    conn.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")


def ensure_schema(conn: sqlite3.Connection) -> None:
    """请求路径用：库已是当前版本就什么都不做。

    以前每个页面请求都跑一遍 init_schema —— 整个建表脚本加一条真实写入的
    upsert，等于每个 GET 都要拿写锁，WAL 的「读不被写阻塞」完全失效。
    读 ``PRAGMA user_version`` 不需要写锁；只有全新或旧版本的库才会真正去建表/迁移。
    """
    if _schema_version(conn) >= SCHEMA_VERSION:
        return
    with _schema_lock:
        if _schema_version(conn) < SCHEMA_VERSION:
            init_schema(conn)


def _schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _migrate_live_player(conn: sqlite3.Connection) -> None:
    """Apply the small additive live-table migration to existing SQLite files."""

    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(live_player)")
    }
    if "stats_state" not in columns:
        conn.execute(
            "ALTER TABLE live_player "
            "ADD COLUMN stats_state TEXT NOT NULL DEFAULT 'pending'"
        )
        conn.execute(
            """UPDATE live_player
               SET stats_state = CASE
                 WHEN resolution_state IN ('not_found', 'ambiguous', 'failed')
                   THEN resolution_state
                 WHEN user_id IS NULL THEN 'unresolved'
                 ELSE 'pending'
               END"""
        )
    if "last_error" not in columns:
        conn.execute("ALTER TABLE live_player ADD COLUMN last_error TEXT")


def _migrate_lookup_result_packet(conn: sqlite3.Connection) -> None:
    """Add immutable completed-result storage to existing lookup databases."""

    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(lookup_job)")
    }
    for name in ("result_json", "result_hash", "result_generated_at"):
        if name not in columns:
            conn.execute(f"ALTER TABLE lookup_job ADD COLUMN {name} TEXT")


def _migrate_live_session_owner(conn: sqlite3.Connection) -> None:
    """给已有库补上对局归属与可见性。

    历史行 owner_user_id 保持 NULL —— 那些是共享 key 时代的无主局，
    读权限规则会让它们对谁都不可见，等保留期到自然清掉。
    """

    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(live_session)")
    }
    if "owner_user_id" not in columns:
        conn.execute(
            "ALTER TABLE live_session "
            "ADD COLUMN owner_user_id INTEGER REFERENCES account_user(id)"
        )
    if "visibility" not in columns:
        conn.execute(
            "ALTER TABLE live_session "
            "ADD COLUMN visibility TEXT NOT NULL DEFAULT 'members'"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_live_session_owner "
        "ON live_session(owner_user_id)"
    )


def _migrate_user_fetch_backoff(conn: sqlite3.Connection) -> None:
    """给已有库补上连续失败计数。老库里已失败的行按 0 计，即仍是基础退避。"""

    columns = {row["name"] for row in conn.execute("PRAGMA table_info(user)")}
    if "fetch_fail_count" not in columns:
        conn.execute(
            "ALTER TABLE user ADD COLUMN fetch_fail_count INTEGER NOT NULL DEFAULT 0"
        )


def _migrate_lookup_job_owner(conn: sqlite3.Connection) -> None:
    """给已有库的批量查询任务补上所属用户。老任务保持 NULL（不计量），TTL 到期自然清掉。"""

    columns = {row["name"] for row in conn.execute("PRAGMA table_info(lookup_job)")}
    if "owner_user_id" not in columns:
        conn.execute(
            "ALTER TABLE lookup_job "
            "ADD COLUMN owner_user_id INTEGER REFERENCES account_user(id)"
        )


@contextmanager
def session(path: str | os.PathLike[str] | None = None):
    conn = connect(path)
    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------- 新鲜度

def failure_backoff_minutes(fail_count: int | None) -> int:
    """连续失败 n 次后的退避：30 分钟起步，每多失败一次翻倍，封顶 7 天。

    固定 30 分钟退避恰好等于后台扫描间隔：封号/注销的玩家每轮都失败、每轮都被
    重试，而它们的 datetime 永远最旧、永远排在队头，会把正常玩家的名额挤光。
    """
    doublings = min(max(int(fail_count or 0) - 1, 0), BACKOFF_MAX_DOUBLINGS)
    return min(FAILURE_BACKOFF_MINUTES * 2 ** doublings, FAILURE_BACKOFF_MAX_MINUTES)


#: failure_backoff_minutes 的 SQL 版，给批量挑选用。两边公式必须一致（有测试对拍）。
#: 参数依次是 backoff_sql_params() 的三个值。
BACKOFF_ELAPSED_SQL = (
    "(fetch_failed_at IS NULL OR fetch_failed_at <= datetime('now', '-' || "
    "min(? * (1 << min(max(fetch_fail_count - 1, 0), ?)), ?) || ' minutes'))"
)


def backoff_sql_params() -> tuple[int, int, int]:
    return (FAILURE_BACKOFF_MINUTES, BACKOFF_MAX_DOUBLINGS, FAILURE_BACKOFF_MAX_MINUTES)


def freshness(conn: sqlite3.Connection, userid: int) -> dict:
    """这个玩家的数据有多新，以及现在该不该重抓。"""
    row = conn.execute(
        """SELECT datetime, fetch_failed_at, fetch_error, fetch_fail_count
           FROM user WHERE id = ?""",
        (userid,),
    ).fetchone()

    if row is None:
        return {"known": False, "stale": True, "age_hours": None,
                "fetched_at": None, "reason": "从未抓取过"}

    fetched = parse_time(row["datetime"])
    failed = parse_time(row["fetch_failed_at"])
    now = datetime.now(timezone.utc)
    backoff = timedelta(minutes=failure_backoff_minutes(row["fetch_fail_count"]))

    # 刚失败过就先别重试，免得对着坏 userid 反复打
    if failed and now - failed < backoff:
        return {"known": True, "stale": False, "fetched_at": row["datetime"],
                "age_hours": (now - fetched).total_seconds() / 3600 if fetched else None,
                "reason": f"最近抓取失败（{row['fetch_error']}），退避中"}

    if fetched is None:
        return {"known": True, "stale": True, "age_hours": None,
                "fetched_at": None, "reason": "有记录但没有抓取时间"}

    age_hours = (now - fetched).total_seconds() / 3600
    stale = age_hours >= DEFAULT_TTL_HOURS
    return {
        "known": True,
        "stale": stale,
        "age_hours": age_hours,
        "fetched_at": row["datetime"],
        "reason": (f"已过 {age_hours:.1f} 小时，超过 {DEFAULT_TTL_HOURS} 小时阈值"
                   if stale else f"{age_hours:.1f} 小时前抓的，仍然新鲜"),
    }


def mark_failure(conn: sqlite3.Connection, userid: int, error: str, *,
                 count: bool = True) -> None:
    """记下抓取失败，供退避判断。用户行可能还不存在。

    ``count=False`` 用于号池耗尽、配置缺失这类与该玩家无关的失败：照样进入基础
    退避，但不累加连续失败次数，免得一次号池故障把正常玩家的退避越推越长。
    """
    step = 1 if count else 0
    conn.execute(
        """INSERT INTO user (id, fetch_failed_at, fetch_error, fetch_fail_count)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
               fetch_failed_at = excluded.fetch_failed_at,
               fetch_error = excluded.fetch_error,
               fetch_fail_count = fetch_fail_count + ?""",
        (userid, now_text(), error[:300], step, step),
    )

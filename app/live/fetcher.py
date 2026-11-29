from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from itertools import count

from nickname_text import nickname_key

from .. import auth
from .. import db as db_module
from ..accounts.pool import NoAccountAvailable
from ..db import DEFAULT_TTL_HOURS, connect, mark_failure, now_text
from ..gaijin.client import (
    AmbiguousUserError,
    NoDataError,
    UserSearchResult,
    nickname_query_candidates,
)
from ..ingest.extract import Extracted, extract
from ..ingest.store import Store
from .service import battle_scope, normalize_name

logger = logging.getLogger(__name__)


def _default_fetch(userid: int) -> Extracted:
    # Lazy import avoids constructing the account pool until work really exists.
    from ..web.site import get_client

    return extract(get_client().fetch_userstat(userid))


def _default_resolve(nickname: str) -> UserSearchResult | None:
    from ..web.site import get_client

    return get_client().find_exact_user(nickname)


@dataclass(frozen=True)
class ResolveTask:
    session_id: str
    side: str
    row_no: int
    raw_name: str


class LiveFetchWorker:
    """Single-process, de-duplicated high-priority player fetch queue."""

    def __init__(
        self,
        *,
        db_path: str | None = None,
        fetch: Callable[[int], Extracted] = _default_fetch,
        resolve: Callable[[str], UserSearchResult | None] = _default_resolve,
        max_attempts: int = 3,
        retry_delay_seconds: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
        recovery_window_seconds: int = 90,
        recovery_session_limit: int = 8,
    ) -> None:
        self.db_path = str(db_path or db_module.DEFAULT_DB_PATH)
        self.fetch = fetch
        self.resolve = resolve
        self.max_attempts = max(1, int(max_attempts))
        self.retry_delay_seconds = max(0.0, float(retry_delay_seconds))
        self.sleep = sleep
        self.recovery_window_seconds = max(1, int(recovery_window_seconds))
        self.recovery_session_limit = max(1, int(recovery_session_limit))
        self.tasks: queue.PriorityQueue[
            tuple[int, int, int | ResolveTask | None]
        ] = queue.PriorityQueue()
        self._queued: dict[tuple, int] = {}
        self._sequence = count()
        self._lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._run, name="wt-live-fetch", daemon=True
        )
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        self._thread.start()
        self._started = True
        self.recover()

    def stop(self, timeout: float = 15.0) -> None:
        if not self._started:
            return
        self.tasks.put((-100, next(self._sequence), None))
        self._thread.join(timeout=timeout)

    def _put(self, task: int | ResolveTask, key: tuple, priority: int) -> bool:
        priority = int(priority)
        with self._lock:
            existing = self._queued.get(key)
            if existing is not None and existing <= priority:
                return False
            self._queued[key] = priority
            sequence = next(self._sequence)
        self.tasks.put((priority, sequence, task))
        return True

    def enqueue(self, userid: int, *, priority: int = 0) -> bool:
        key = ("fetch", userid)
        return self._put(userid, key, priority)

    def enqueue_resolution(
        self,
        task: ResolveTask,
        *,
        priority: int = 0,
    ) -> bool:
        key = ("resolve", task.session_id, task.side, task.row_no, task.raw_name)
        return self._put(task, key, priority)

    def enqueue_session(self, session_id: str, *, priority: int = 0) -> list[int]:
        conn = connect(self.db_path)
        try:
            session = conn.execute(
                "SELECT domain, mode, state FROM live_session WHERE id = ?",
                (session_id,),
            ).fetchone()
            if session is None or session["state"] == "ended":
                return []
            unresolved = conn.execute(
                """SELECT side, row_no, raw_name
                   FROM live_player
                   WHERE session_id = ? AND user_id IS NULL
                     AND resolution_state IN ('unresolved', 'resolving')""",
                (session_id,),
            ).fetchall()
            for row in unresolved:
                self.enqueue_resolution(
                    ResolveTask(
                        session_id=session_id,
                        side=row["side"],
                        row_no=int(row["row_no"]),
                        raw_name=row["raw_name"],
                    ),
                    priority=priority,
                )
            scope = battle_scope(session["domain"], session["mode"])
            if scope is None:
                return []
            fresh_after = f"-{DEFAULT_TTL_HOURS} hours"
            rows = conn.execute(
                """SELECT DISTINCT lp.user_id
                   FROM live_player lp
                   WHERE lp.session_id = ? AND lp.user_id IS NOT NULL
                     AND lp.stats_state NOT IN ('failed', 'no_stats')
                     AND NOT EXISTS (
                       SELECT 1 FROM leaderboard_stat ls
                       WHERE ls.user_id = lp.user_id
                         AND ls.scope = ? AND ls.period = 'total'
                         AND ls.datetime > datetime('now', ?)
                     )""",
                (session_id, scope, fresh_after),
            ).fetchall()
        finally:
            conn.close()
        queued = [
            int(row["user_id"])
            for row in rows
            if self.enqueue(int(row["user_id"]), priority=priority)
        ]
        if queued:
            logger.info("实时战局 %s 入队 %d 名玩家", session_id, len(queued))
        return queued

    def recover(self) -> None:
        """Recover live work after an app restart."""

        conn = connect(self.db_path)
        try:
            session_ids = [
                row["id"]
                for row in conn.execute(
                    """SELECT id FROM live_session
                       WHERE state <> 'ended'
                         AND last_seen_at >= datetime('now', ?)
                       ORDER BY last_seen_at DESC
                       LIMIT ?""",
                    (
                        f"-{self.recovery_window_seconds} seconds",
                        self.recovery_session_limit,
                    ),
                )
            ]
        finally:
            conn.close()
        for session_id in session_ids:
            self.enqueue_session(session_id, priority=10)

    def wait_idle(self, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while self.tasks.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.01)
        return self.tasks.unfinished_tasks == 0

    def _mark_sessions_updated(self, conn, userid: int) -> None:
        now = now_text()
        players = conn.execute(
            """SELECT lp.session_id, lp.side, lp.row_no, s.domain, s.mode
               FROM live_player lp
               JOIN live_session s ON s.id = lp.session_id
               WHERE lp.user_id = ? AND s.state <> 'ended'""",
            (userid,),
        ).fetchall()
        updated_sessions: set[str] = set()
        for player in players:
            scope = battle_scope(player["domain"], player["mode"])
            stat = (
                conn.execute(
                    """SELECT sessions FROM leaderboard_stat
                       WHERE user_id = ? AND scope = ? AND period = 'total'
                       ORDER BY datetime DESC, id DESC LIMIT 1""",
                    (userid, scope),
                ).fetchone()
                if scope
                else None
            )
            stats_state = (
                "ready"
                if stat is not None and int(stat["sessions"] or 0) > 0
                else "no_stats"
            )
            conn.execute(
                """UPDATE live_player
                   SET resolution_state = 'resolved', stats_state = ?,
                       last_error = NULL
                   WHERE session_id = ? AND side = ? AND row_no = ?
                     AND user_id = ?""",
                (
                    stats_state,
                    player["session_id"],
                    player["side"],
                    player["row_no"],
                    userid,
                ),
            )
            updated_sessions.add(player["session_id"])
        for session_id in updated_sessions:
            conn.execute(
                """UPDATE live_session
                   SET version = version + 1, updated_at = ?
                   WHERE id = ?""",
                (now, session_id),
            )

    def _mark_fetch_failed(self, conn, userid: int, error: str) -> None:
        now = now_text()
        safe_error = str(error).replace("\r", " ").replace("\n", " ")[:300]
        conn.execute(
            """UPDATE live_player
               SET stats_state = 'failed', last_error = ?
               WHERE user_id = ?""",
            (safe_error, userid),
        )
        conn.execute(
            """UPDATE live_session
               SET version = version + 1, updated_at = ?
               WHERE state <> 'ended' AND id IN (
                 SELECT session_id FROM live_player WHERE user_id = ?
               )""",
            (now, userid),
        )

    def _with_retry(
        self,
        operation: Callable[[], object],
        *,
        permanent: tuple[type[BaseException], ...] = (NoDataError,),
    ) -> object:
        for attempt in range(self.max_attempts):
            try:
                return operation()
            except permanent:
                raise
            except Exception:
                if attempt + 1 >= self.max_attempts:
                    raise
                self.sleep(self.retry_delay_seconds * (2 ** attempt))
        raise AssertionError("unreachable retry loop")

    def _fetch_payer(self, conn, userid: int) -> str:
        """这次上游抓取由谁付配额。返回 "charged" / "quota" / "unneeded"。

        同一名玩家可能同时出现在几个人的对局里（车队一起开 Companion）：任一房主
        还有配额就抓，并只扣那一位（管理员优先，不计数）；所有房主都用尽才放弃。
        已没有进行中的对局需要这名玩家时直接不抓 —— 否则提交名单后立刻结束对局，
        排队中的抓取就能绕开计量。无主局（本地关鉴权调试、共享 key 时代的旧局）不计量。
        """
        rows = conn.execute(
            """SELECT DISTINCT s.owner_user_id, u.role
               FROM live_player lp
               JOIN live_session s ON s.id = lp.session_id
               LEFT JOIN account_user u ON u.id = s.owner_user_id
               WHERE lp.user_id = ? AND s.state <> 'ended'""",
            (userid,),
        ).fetchall()
        if not rows:
            return "unneeded"
        owners = sorted(
            (row["role"] != "admin", row["owner_user_id"])
            for row in rows if row["owner_user_id"] is not None
        )
        if not owners:
            return "charged"
        for _non_admin, owner in owners:
            try:
                auth.charge_fetch(conn, owner)
                return "charged"
            except auth.QuotaExceeded:
                continue
        return "quota"

    def _owner_has_quota(self, session_id: str) -> bool:
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT owner_user_id FROM live_session WHERE id = ?", (session_id,)
            ).fetchone()
            if row is None or row["owner_user_id"] is None:
                return True
            return auth.has_fetch_quota(conn, row["owner_user_id"])
        finally:
            conn.close()

    def _process(self, userid: int) -> None:
        conn = connect(self.db_path)
        try:
            payer = self._fetch_payer(conn, userid)
            if payer == "unneeded":
                logger.info("实时玩家 userid=%s 已无进行中的对局需要，跳过抓取", userid)
                return
            if payer == "quota":
                logger.info("实时玩家 userid=%s 未抓取：相关房主今日配额已用尽", userid)
                # 不是玩家的问题：不进 mark_failure 的退避，只把行标成失败
                self._mark_fetch_failed(conn, userid, auth.FETCH_QUOTA_EXHAUSTED)
                return
            try:
                data = self._with_retry(lambda: self.fetch(userid))
                if not isinstance(data, Extracted):
                    raise TypeError("fetch did not return Extracted data")
                if data.user.userid != userid:
                    raise ValueError(
                        f"fetch returned userid={data.user.userid}, expected {userid}"
                    )
                Store(conn).save(data)
                self._mark_sessions_updated(conn, userid)
                logger.info("实时玩家 userid=%s 战绩已就绪", userid)
            except Exception as exc:  # noqa: BLE001
                logger.warning("实时玩家 userid=%s 抓取失败：%s", userid, exc)
                mark_failure(conn, userid, str(exc),
                             count=not isinstance(exc, NoAccountAvailable))
                self._mark_fetch_failed(conn, userid, str(exc))
        finally:
            conn.close()

    def _set_resolution(
        self,
        task: ResolveTask,
        *,
        userid: int | None,
        resolution_state: str,
        stats_state: str,
        error: str | None = None,
    ) -> bool:
        conn = connect(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                session = conn.execute(
                    "SELECT state FROM live_session WHERE id = ?",
                    (task.session_id,),
                ).fetchone()
                if session is None or session["state"] == "ended":
                    conn.execute("COMMIT")
                    return False
                cursor = conn.execute(
                    """UPDATE live_player
                       SET user_id = ?, resolution_state = ?, stats_state = ?,
                           last_error = ?
                       WHERE session_id = ? AND side = ? AND row_no = ?
                         AND raw_name = ? AND user_id IS NULL""",
                    (
                        userid,
                        resolution_state,
                        stats_state,
                        error.replace("\r", " ").replace("\n", " ")[:300]
                        if error else None,
                        task.session_id,
                        task.side,
                        task.row_no,
                        task.raw_name,
                    ),
                )
                if cursor.rowcount:
                    conn.execute(
                        """UPDATE live_session
                           SET version = version + 1, updated_at = ?
                           WHERE id = ?""",
                        (now_text(), task.session_id),
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
        return bool(cursor.rowcount)

    def _resolve(self, task: ResolveTask, *, priority: int = 0) -> None:
        if not self._set_resolution(
            task,
            userid=None,
            resolution_state="resolving",
            stats_state="resolving",
        ):
            return
        if not self._owner_has_quota(task.session_id):
            # 和网页搜索同一口径：昵称解析不扣次，但配额用尽后不再打上游
            self._set_resolution(
                task,
                userid=None,
                resolution_state="failed",
                stats_state="failed",
                error=auth.FETCH_QUOTA_EXHAUSTED,
            )
            return
        try:
            match = self._with_retry(
                lambda: self.resolve(task.raw_name),
                permanent=(AmbiguousUserError,),
            )
        except AmbiguousUserError:
            self._set_resolution(
                task,
                userid=None,
                resolution_state="ambiguous",
                stats_state="ambiguous",
                error="nickname matched more than one userid",
            )
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("实时昵称 %r 解析失败：%s", task.raw_name, exc)
            self._set_resolution(
                task,
                userid=None,
                resolution_state="failed",
                stats_state="failed",
                error=str(exc),
            )
            return

        if match is None:
            self._set_resolution(
                task,
                userid=None,
                resolution_state="not_found",
                stats_state="not_found",
                error="exact nickname was not found",
            )
            return
        if not isinstance(match, UserSearchResult):
            self._set_resolution(
                task,
                userid=None,
                resolution_state="failed",
                stats_state="failed",
                error="resolver returned an invalid result",
            )
            return

        targets = {
            nickname_key(candidate)
            for candidate in nickname_query_candidates(task.raw_name)
        }
        returned = nickname_key(match.nickname)
        if returned not in targets:
            logger.warning("contact proxy 对 %r 未返回精确匹配", task.raw_name)
            self._set_resolution(
                task,
                userid=None,
                resolution_state="failed",
                stats_state="failed",
                error="resolver returned a non-exact nickname",
            )
            return

        if self._set_resolution(
            task,
            userid=match.userid,
            resolution_state="resolved",
            stats_state="pending",
        ):
            self.enqueue(match.userid, priority=priority)

    def _run(self) -> None:
        while True:
            priority, _sequence, task = self.tasks.get()
            try:
                if task is None:
                    return
                key = (
                    ("resolve", task.session_id, task.side, task.row_no, task.raw_name)
                    if isinstance(task, ResolveTask)
                    else ("fetch", task)
                )
                with self._lock:
                    if self._queued.get(key) != priority:
                        continue
                if isinstance(task, ResolveTask):
                    self._resolve(task, priority=priority)
                else:
                    self._process(task)
            finally:
                if task is not None:
                    key = (
                        ("resolve", task.session_id, task.side, task.row_no, task.raw_name)
                        if isinstance(task, ResolveTask)
                        else ("fetch", task)
                    )
                    with self._lock:
                        if self._queued.get(key) == priority:
                            self._queued.pop(key, None)
                self.tasks.task_done()


_worker: LiveFetchWorker | None = None
_worker_lock = threading.Lock()


def get_live_fetch_worker() -> LiveFetchWorker:
    global _worker
    with _worker_lock:
        if _worker is None:
            _worker = LiveFetchWorker()
        return _worker


def start_live_fetch_worker() -> None:
    get_live_fetch_worker().start()


def queue_live_session(session_id: str) -> list[int]:
    """Queue only after the application lifecycle has started the worker."""

    if _worker is None or not _worker._started:
        return []
    return _worker.enqueue_session(session_id)


def stop_live_fetch_worker() -> None:
    if _worker is not None:
        _worker.stop()

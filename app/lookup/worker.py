from __future__ import annotations

import logging
import os
import queue
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone

from nickname_text import nickname_key

from .. import auth
from .. import db as db_module
from ..accounts.pool import NoAccountAvailable
from ..db import DEFAULT_TTL_HOURS, connect, mark_failure, parse_time
from ..gaijin.client import (
    AmbiguousUserError,
    NoDataError,
    UserSearchResult,
    nickname_query_candidates,
)
from ..ingest.extract import Extracted, extract
from ..ingest.store import Store
from . import service
from .auth import get_lookup_quota
from .stats import leaderboard_summary

logger = logging.getLogger(__name__)


_lookup_client = None
_lookup_client_lock = threading.Lock()


def _bounded_env_float(
    name: str, default: float, *, minimum: float, maximum: float
) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


def _get_lookup_client():
    """Use the shared account pool with lookup-specific latency bounds."""

    global _lookup_client
    if _lookup_client is None:
        with _lookup_client_lock:
            if _lookup_client is None:
                from ..accounts.pool import get_shared_pool
                from ..config import settings
                from ..gaijin.client import CharClient

                _lookup_client = CharClient(
                    get_shared_pool(settings.accounts_file),
                    timeout=_bounded_env_float(
                        "WT_LOOKUP_UPSTREAM_TIMEOUT_SECONDS",
                        10.0,
                        minimum=1.0,
                        maximum=30.0,
                    ),
                    # The lookup worker owns retry/failure state.  Do not
                    # multiply its retry count by CharClient host retries.
                    host_retries=1,
                )
    return _lookup_client


def _default_fetch(userid: int) -> Extracted:
    return extract(_get_lookup_client().fetch_userstat(userid))


def _default_resolve(nickname: str) -> UserSearchResult | None:
    return _get_lookup_client().find_exact_user(nickname)


class LookupWorker:
    """Bounded, durable batch-job worker.

    SQLite holds all input and progress. The in-memory queue only contains job
    IDs, so a process restart can safely recover unfinished work.
    """

    def __init__(
        self,
        *,
        db_path: str | None = None,
        fetch: Callable[[int], Extracted] = _default_fetch,
        resolve: Callable[[str], UserSearchResult | None] = _default_resolve,
        max_attempts: int = 1,
        retry_delay_seconds: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
        max_queued_jobs: int = 256,
        recovery_job_limit: int = 256,
        cleanup_interval_seconds: float = 30.0,
        on_job_terminal: Callable[[str], None] | None = None,
    ) -> None:
        self.db_path = str(db_path or db_module.DEFAULT_DB_PATH)
        self.fetch = fetch
        self.resolve = resolve
        self.max_attempts = max(1, int(max_attempts))
        self.retry_delay_seconds = max(0.0, float(retry_delay_seconds))
        self.sleep = sleep
        self.recovery_job_limit = max(1, int(recovery_job_limit))
        self.cleanup_interval_seconds = max(
            1.0, float(cleanup_interval_seconds)
        )
        self.max_queued_jobs = max(1, int(max_queued_jobs))
        # Capacity is enforced against the unique-ID set.  The Queue itself is
        # unbounded so the worker can always requeue the current job after one
        # fair scheduling turn without racing a new API submission for a slot.
        self.jobs: queue.Queue[str | None] = queue.Queue()
        self._queued: set[str] = set()
        self._lock = threading.Lock()
        self._stop_requested = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="wt-lookup-worker", daemon=True
        )
        self._started = False
        self.on_job_terminal = (
            on_job_terminal or get_lookup_quota().release_job
        )

    def start(self) -> None:
        if self._started:
            return
        conn = connect(self.db_path)
        try:
            for fingerprint in service.cleanup_expired_jobs(conn):
                self.on_job_terminal(fingerprint)
            get_lookup_quota().seed_active(service.active_job_counts(conn))
            recover = service.pending_job_ids(
                conn, limit=self.recovery_job_limit
            )
        finally:
            conn.close()
        self._thread.start()
        self._started = True
        for job_id in recover:
            if not self.enqueue(job_id):
                break

    def stop(self, timeout: float = 15.0) -> None:
        if not self._started:
            return
        self._stop_requested.set()
        self.jobs.put(None)
        self._thread.join(timeout=timeout)

    def enqueue(self, job_id: str) -> bool:
        with self._lock:
            if self._stop_requested.is_set():
                return False
            if job_id in self._queued:
                return True
            if len(self._queued) >= self.max_queued_jobs:
                return False
            self.jobs.put_nowait(job_id)
            self._queued.add(job_id)
        return True

    def wait_idle(self, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while self.jobs.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.01)
        return self.jobs.unfinished_tasks == 0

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
                self.sleep(self.retry_delay_seconds * (2**attempt))
        raise AssertionError("unreachable retry loop")

    @staticmethod
    def _stat_is_fresh(stat: dict | None) -> bool:
        fetched = parse_time(stat.get("datetime") if stat else None)
        if fetched is None:
            return False
        age_hours = (
            datetime.now(timezone.utc) - fetched
        ).total_seconds() / 3600
        return age_hours < DEFAULT_TTL_HOURS

    def _terminal(
        self,
        conn,
        *,
        job_id: str,
        entry_id: str,
        user_id: int | None,
        resolution_state: str,
        stats_state: str,
        refresh_state: str,
        error: str | None = None,
    ) -> None:
        service.set_entry(
            conn,
            job_id=job_id,
            entry_id=entry_id,
            user_id=user_id,
            resolution_state=resolution_state,
            stats_state=stats_state,
            refresh_state=refresh_state,
            last_error=error,
        )

    def _resolve_entry(self, conn, job, entry) -> int | None:
        owner = job["owner_user_id"]
        if owner is not None and not auth.has_fetch_quota(conn, owner):
            # 和网页搜索同一口径：昵称解析不扣次，但配额用尽后不再打上游
            self._terminal(
                conn,
                job_id=job["id"],
                entry_id=entry["entry_id"],
                user_id=None,
                resolution_state="failed",
                stats_state="failed",
                refresh_state="failed",
                error=auth.FETCH_QUOTA_EXHAUSTED,
            )
            return None
        service.set_entry(
            conn,
            job_id=job["id"],
            entry_id=entry["entry_id"],
            resolution_state="resolving",
            stats_state="pending",
            refresh_state="resolving",
        )
        try:
            match = self._with_retry(
                lambda: self.resolve(entry["nickname"]),
                permanent=(AmbiguousUserError,),
            )
        except AmbiguousUserError:
            self._terminal(
                conn,
                job_id=job["id"],
                entry_id=entry["entry_id"],
                user_id=None,
                resolution_state="ambiguous",
                stats_state="ambiguous",
                refresh_state="ambiguous",
                error="nickname matched more than one userid",
            )
            return None
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "lookup resolver failed job=%s key=%s error=%s",
                job["id"],
                job["client_key_fingerprint"],
                type(exc).__name__,
            )
            self._terminal(
                conn,
                job_id=job["id"],
                entry_id=entry["entry_id"],
                user_id=None,
                resolution_state="failed",
                stats_state="failed",
                refresh_state="failed",
                error="nickname resolver unavailable after retries",
            )
            return None
        if match is None:
            self._terminal(
                conn,
                job_id=job["id"],
                entry_id=entry["entry_id"],
                user_id=None,
                resolution_state="not_found",
                stats_state="not_found",
                refresh_state="not_found",
                error="exact nickname was not found",
            )
            return None
        if not isinstance(match, UserSearchResult):
            self._terminal(
                conn,
                job_id=job["id"],
                entry_id=entry["entry_id"],
                user_id=None,
                resolution_state="failed",
                stats_state="failed",
                refresh_state="failed",
                error="nickname resolver returned an invalid result",
            )
            return None
        targets = {
            nickname_key(candidate)
            for candidate in nickname_query_candidates(entry["nickname"])
        }
        if nickname_key(match.nickname) not in targets:
            self._terminal(
                conn,
                job_id=job["id"],
                entry_id=entry["entry_id"],
                user_id=None,
                resolution_state="failed",
                stats_state="failed",
                refresh_state="failed",
                error="nickname resolver returned a non-exact result",
            )
            return None
        service.set_entry(
            conn,
            job_id=job["id"],
            entry_id=entry["entry_id"],
            user_id=match.userid,
            resolution_state="resolved",
            stats_state="pending",
            refresh_state="queued",
        )
        return match.userid

    def _fetch_entry(self, conn, job, entry, userid: int) -> None:
        old_stat = leaderboard_summary(conn, userid, job["scope"])
        if self._stat_is_fresh(old_stat):
            stats_state = (
                "ready"
                if int(old_stat.get("sessions") or 0) > 0
                else "no_stats"
            )
            self._terminal(
                conn,
                job_id=job["id"],
                entry_id=entry["entry_id"],
                user_id=userid,
                resolution_state="resolved",
                stats_state=stats_state,
                refresh_state="ready",
            )
            return

        owner = job["owner_user_id"]
        if owner is not None:
            try:
                auth.charge_fetch(conn, owner)
            except auth.QuotaExceeded:
                self._quota_exhausted(conn, job, entry, userid, old_stat)
                return

        service.set_entry(
            conn,
            job_id=job["id"],
            entry_id=entry["entry_id"],
            user_id=userid,
            resolution_state="resolved",
            stats_state="fetching",
            refresh_state="fetching",
        )
        try:
            data = self._with_retry(lambda: self.fetch(userid))
            if not isinstance(data, Extracted):
                raise TypeError("fetch did not return Extracted data")
            if data.user.userid != userid:
                raise ValueError("fetch returned another userid")
            Store(conn).save(data)
            current = leaderboard_summary(conn, userid, job["scope"])
            stats_state = (
                "ready"
                if current and int(current.get("sessions") or 0) > 0
                else "no_stats"
            )
            self._terminal(
                conn,
                job_id=job["id"],
                entry_id=entry["entry_id"],
                user_id=userid,
                resolution_state="resolved",
                stats_state=stats_state,
                refresh_state="refreshed",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "lookup stats fetch failed job=%s key=%s userid=%s error=%s",
                job["id"],
                job["client_key_fingerprint"],
                userid,
                type(exc).__name__,
            )
            mark_failure(conn, userid, type(exc).__name__,
                         count=not isinstance(exc, NoAccountAvailable))
            if old_stat is not None:
                fallback_state = (
                    "ready"
                    if int(old_stat.get("sessions") or 0) > 0
                    else "no_stats"
                )
                self._terminal(
                    conn,
                    job_id=job["id"],
                    entry_id=entry["entry_id"],
                    user_id=userid,
                    resolution_state="resolved",
                    stats_state=fallback_state,
                    refresh_state="refresh_failed",
                    error="stats refresh unavailable; serving cached data",
                )
            else:
                self._terminal(
                    conn,
                    job_id=job["id"],
                    entry_id=entry["entry_id"],
                    user_id=userid,
                    resolution_state="resolved",
                    stats_state="failed",
                    refresh_state="failed",
                    error="stats unavailable after retries",
                )

    def _quota_exhausted(self, conn, job, entry, userid: int, old_stat) -> None:
        """配额用尽：有缓存就照常给缓存（标 refresh_failed），没有就判失败。

        不调 mark_failure —— 不是这名玩家的问题，不该让他进抓取退避。
        """
        if old_stat is not None:
            self._terminal(
                conn,
                job_id=job["id"],
                entry_id=entry["entry_id"],
                user_id=userid,
                resolution_state="resolved",
                stats_state=(
                    "ready" if int(old_stat.get("sessions") or 0) > 0 else "no_stats"
                ),
                refresh_state="refresh_failed",
                error=f"{auth.FETCH_QUOTA_EXHAUSTED}; serving cached data",
            )
        else:
            self._terminal(
                conn,
                job_id=job["id"],
                entry_id=entry["entry_id"],
                user_id=userid,
                resolution_state="resolved",
                stats_state="failed",
                refresh_state="failed",
                error=auth.FETCH_QUOTA_EXHAUSTED,
            )

    def _process_job_turn(self, job_id: str) -> bool:
        """Process at most one entry transition, then yield to another job.

        Returning true asks the queue loop to schedule this job again.  This
        round-robin boundary keeps one slow 64-entry batch from blocking every
        other client behind it.
        """

        conn = connect(self.db_path)
        try:
            try:
                job = service._job_row(conn, job_id)
            except service.LookupJobNotFound:
                return False
            if job["expires_at"] <= service.now_text():
                fingerprints = service.cleanup_expired_jobs(conn)
                for fingerprint in fingerprints:
                    self.on_job_terminal(fingerprint)
                return False
            entries = conn.execute(
                """SELECT * FROM lookup_entry
                   WHERE job_id = ? ORDER BY ordinal""",
                (job_id,),
            ).fetchall()
            resolution_pending = any(
                not service._is_terminal(entry)
                and entry["user_id"] is None
                for entry in entries
            )
            by_name: dict[str, object] = {}
            by_userid: dict[int, object] = {}
            for entry in entries:
                if service._is_terminal(entry):
                    by_name[nickname_key(entry["nickname"])] = entry
                    if entry["user_id"] is not None:
                        by_userid[int(entry["user_id"])] = entry
                    continue
                userid = (
                    int(entry["user_id"]) if entry["user_id"] is not None else None
                )
                prior = by_name.get(nickname_key(entry["nickname"]))
                resolved_now = False
                if prior is not None and service._is_terminal(prior):
                    service.set_entry(
                        conn,
                        job_id=job["id"],
                        entry_id=entry["entry_id"],
                        user_id=prior["user_id"],
                        resolution_state=prior["resolution_state"],
                        stats_state=prior["stats_state"],
                        refresh_state=prior["refresh_state"],
                        last_error=prior["last_error"],
                    )
                    userid = (
                        int(prior["user_id"])
                        if prior["user_id"] is not None
                        else None
                    )
                elif (
                    prior is not None
                    and prior["resolution_state"] == "resolved"
                    and prior["user_id"] is not None
                ):
                    userid = int(prior["user_id"])
                    service.set_entry(
                        conn,
                        job_id=job["id"],
                        entry_id=entry["entry_id"],
                        user_id=userid,
                        resolution_state="resolved",
                        stats_state="pending",
                        refresh_state="queued",
                    )
                    resolved_now = True
                elif userid is None:
                    userid = self._resolve_entry(conn, job, entry)
                    resolved_now = userid is not None
                if userid is not None and not resolved_now:
                    # Resolve every nickname before starting slower stat
                    # downloads.  This lets the client show player IDs quickly
                    # instead of waiting for one full profile per preceding row.
                    if resolution_pending:
                        by_name[nickname_key(entry["nickname"])] = entry
                        by_userid[userid] = entry
                        continue
                    prior_user = by_userid.get(userid)
                    if prior_user is not None and service._is_terminal(prior_user):
                        service.set_entry(
                            conn,
                            job_id=job["id"],
                            entry_id=entry["entry_id"],
                            user_id=userid,
                            resolution_state="resolved",
                            stats_state=prior_user["stats_state"],
                            refresh_state=prior_user["refresh_state"],
                            last_error=prior_user["last_error"],
                        )
                    elif prior is None:
                        self._fetch_entry(conn, job, entry, userid)
                state, newly_complete = service.update_job_state(conn, job_id)
                if newly_complete:
                    self.on_job_terminal(job["client_key_fingerprint"])
                return state != "completed"
            # Handles a recovered job whose entries were already terminal.
            state, newly_complete = service.update_job_state(conn, job_id)
            if newly_complete:
                self.on_job_terminal(job["client_key_fingerprint"])
            return state != "completed"
        finally:
            conn.close()

    def _process_job(self, job_id: str) -> None:
        """Drain one job synchronously (primarily for maintenance/tests)."""

        while self._process_job_turn(job_id):
            pass

    def _cleanup_expired(self) -> None:
        conn = connect(self.db_path)
        try:
            fingerprints = service.cleanup_expired_jobs(conn)
        finally:
            conn.close()
        for fingerprint in fingerprints:
            self.on_job_terminal(fingerprint)

    def _run(self) -> None:
        while True:
            try:
                job_id = self.jobs.get(
                    timeout=self.cleanup_interval_seconds
                )
            except queue.Empty:
                self._cleanup_expired()
                continue
            requeue = False
            try:
                if job_id is None:
                    return
                try:
                    requeue = self._process_job_turn(job_id)
                except Exception as exc:  # noqa: BLE001
                    # A client can explicitly delete a job while an upstream
                    # request is in flight. That must not terminate the worker.
                    logger.warning(
                        "lookup job processing stopped job=%s error=%s",
                        job_id,
                        type(exc).__name__,
                    )
            finally:
                if job_id is not None:
                    with self._lock:
                        if requeue and not self._stop_requested.is_set():
                            self.jobs.put_nowait(job_id)
                        else:
                            self._queued.discard(job_id)
                self.jobs.task_done()


_worker: LookupWorker | None = None
_worker_lock = threading.Lock()


def get_lookup_worker() -> LookupWorker:
    global _worker
    with _worker_lock:
        if _worker is None:
            max_jobs = int(os.environ.get("WT_LOOKUP_MAX_QUEUED_JOBS", "256"))
            _worker = LookupWorker(max_queued_jobs=max_jobs)
        return _worker


def start_lookup_worker() -> None:
    get_lookup_worker().start()


def queue_lookup_job(job_id: str) -> bool:
    worker = get_lookup_worker()
    return worker._started and worker.enqueue(job_id)


def stop_lookup_worker() -> None:
    if _worker is not None:
        _worker.stop()

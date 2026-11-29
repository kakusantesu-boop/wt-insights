"""进程内后台刷新。

替代原项目的 Redis + Celery + beat 三件套 —— 那套在 1~3 GB 的小 VPS 上
光常驻内存就要一两百 MB，而这里要做的只是「定期把过期玩家重抓一遍」。
一个守护线程足够，且和网站共享同一个号池实例（限速状态必须共享，
否则各限各的等于没限）。
"""

from __future__ import annotations

import logging
import os
import threading
import time

from .db import (
    BACKOFF_ELAPSED_SQL,
    DEFAULT_TTL_HOURS,
    backoff_sql_params,
    connect,
    ensure_schema,
    freshness,
    mark_failure,
)

logger = logging.getLogger(__name__)

#: 扫描间隔。TTL 是 6 小时，每 30 分钟扫一次足够及时。
SCAN_INTERVAL_SECONDS = 30 * 60

#: 单轮最多刷新多少个玩家，避免一次性把号池打满
MAX_PER_ROUND = 40

#: 对局保留期。结束（或最后一次心跳）超过这么久就连同名单一起删掉。
LIVE_RETENTION_DAYS = int(os.environ.get("WT_LIVE_RETENTION_DAYS", "7"))

_thread: threading.Thread | None = None


def _stale_userids(conn, limit: int) -> list[int]:
    """该刷新的玩家：数据已过 TTL，且不在失败退避期内。

    以前只按 datetime 取最旧的 N 个：一直失败的玩家（封号、注销）datetime 永远
    不更新，永远排在队头，每轮都被重试，正常玩家一个名额都轮不到。现在
    退避期内的直接不选，并且先按连续失败次数、再按数据新旧排序 ——
    正常玩家永远排在反复失败的玩家前面。
    """
    rows = conn.execute(
        f"""SELECT id FROM user
            WHERE datetime IS NOT NULL
              AND datetime <= datetime('now', ?)
              AND {BACKOFF_ELAPSED_SQL}
            ORDER BY fetch_fail_count, datetime
            LIMIT ?""",
        (f"-{DEFAULT_TTL_HOURS} hours", *backoff_sql_params(), limit),
    ).fetchall()
    return [row[0] for row in rows]


def refresh_round(limit: int = MAX_PER_ROUND) -> dict:
    """刷新一轮过期玩家。返回统计，方便测试和排查。"""
    from .accounts.pool import NoAccountAvailable
    from .ingest.extract import extract
    from .ingest.store import Store
    from .web.site import get_client

    conn = connect()
    try:
        ensure_schema(conn)
        userids = _stale_userids(conn, limit)
        if not userids:
            return {"scanned": 0, "refreshed": 0, "failed": 0}

        client = get_client()
        store = Store(conn)
        refreshed = failed = 0
        for userid in userids:
            # 双重检查：网站可能在扫描后、轮到它之前刚好抓过
            if not freshness(conn, userid)["stale"]:
                continue
            try:
                store.save(extract(client.fetch_userstat(userid)))
                refreshed += 1
            except NoAccountAvailable as exc:
                # 号池整体不可用（全部隔离/冷却中）：后面的玩家同样抓不了，
                # 而且这不是玩家的问题 —— 不记失败，本轮直接收工。
                logger.warning("号池暂无可用账号，本轮后台刷新提前结束：%s", exc)
                break
            except Exception as exc:  # noqa: BLE001
                logger.warning("后台刷新 userid=%s 失败：%s", userid, exc)
                mark_failure(conn, userid, str(exc))
                failed += 1
        return {"scanned": len(userids), "refreshed": refreshed, "failed": failed}
    finally:
        conn.close()


def purge_live_round() -> int:
    """清一轮过期对局。返回删除条数，方便测试和排查。"""
    from .live.service import purge_old_sessions

    conn = connect()
    try:
        removed = purge_old_sessions(conn, retention_days=LIVE_RETENTION_DAYS)
        if removed:
            logger.info("对局清理：删除 %d 局（保留 %d 天）",
                        removed, LIVE_RETENTION_DAYS)
        return removed
    finally:
        conn.close()


def _loop() -> None:
    while True:
        try:
            result = refresh_round()
            if result["scanned"]:
                logger.info("后台刷新：%s", result)
        except Exception:  # noqa: BLE001
            logger.exception("后台刷新轮次异常，继续下一轮")
        try:
            purge_live_round()
        except Exception:  # noqa: BLE001
            logger.exception("对局清理轮次异常，继续下一轮")
        time.sleep(SCAN_INTERVAL_SECONDS)


def start_background_refresh() -> None:
    """启动守护线程。重复调用是安全的。"""
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _thread = threading.Thread(target=_loop, name="wt-refresh", daemon=True)
    _thread.start()
    logger.info("后台刷新线程已启动（每 %d 分钟扫一次，TTL %s 小时）",
                SCAN_INTERVAL_SECONDS // 60, DEFAULT_TTL_HOURS)

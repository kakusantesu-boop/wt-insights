"""Celery 任务：抓取入库 + 定时刷新。

沿用原项目的任务划分，去掉了他写死的内网 broker 地址和单账号 token 轮询
（token 现在由号池按需惰性刷新，不需要每 120 秒定时拉一次）。
"""

from __future__ import annotations

import logging

from celery import Celery
from celery.schedules import crontab

from ..accounts.pool import AccountPool, load_accounts
from ..config import connect, settings
from ..gaijin.client import CharClient
from ..ingest.extract import extract
from ..ingest.store import Store

logger = logging.getLogger(__name__)

app = Celery("wt_insights", broker=settings.redis_url)
app.conf.timezone = "Asia/Shanghai"
app.conf.task_default_queue = "default"

_pool: AccountPool | None = None


def get_pool() -> AccountPool:
    """号池是进程级单例 —— 限速状态必须共享，否则每个任务各限各的等于没限。"""
    global _pool
    if _pool is None:
        _pool = AccountPool(load_accounts(settings.accounts_file))
    return _pool


@app.task(name="default.ingest_user", bind=True, max_retries=2)
def ingest_user(self, userid: int) -> dict:
    """抓一个玩家并入库。"""
    client = CharClient(get_pool())
    try:
        root = client.fetch_userstat(userid)
    except Exception as exc:
        logger.warning("userid=%s 抓取失败：%s", userid, exc)
        raise self.retry(exc=exc, countdown=60) from exc

    data = extract(root)
    conn = connect()
    try:
        return Store(conn).save(data)
    finally:
        conn.close()


@app.task(name="periodic.refresh_stale_users")
def refresh_stale_users(max_users: int = 200) -> str:
    """刷新超过 14 天没更新的玩家。对应原项目的 auto_user_refresh。"""
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute(
            """SELECT id FROM `user`
               WHERE datetime IS NULL OR datetime < DATE_SUB(NOW(), INTERVAL 14 DAY)
               ORDER BY datetime IS NOT NULL, datetime
               LIMIT %s""",
            (max_users,),
        )
        userids = [row[0] for row in cur.fetchall()]
        cur.close()
    finally:
        conn.close()

    for userid in userids:
        ingest_user.delay(userid)
    return f"已排队 {len(userids)} 个玩家"


@app.on_after_configure.connect
def setup_periodic_tasks(sender, **_kwargs):
    sender.add_periodic_task(
        crontab(hour=4, minute=0),
        refresh_stale_users.s(),
        name="每天凌晨 4 点刷新过期玩家",
    )

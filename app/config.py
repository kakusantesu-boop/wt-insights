"""集中读环境变量。原项目把 DB 密码硬编码散在 4 个文件里，这里收拢成一处。"""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    db_host: str = os.environ.get("DB_HOST", "127.0.0.1")
    db_port: int = int(os.environ.get("DB_PORT", "3307"))
    db_name: str = os.environ.get("DB_NAME", "war_thunder_stats_v1")
    db_user: str = os.environ.get("DB_USER", "wt")
    db_password: str = os.environ.get("DB_PASSWORD", "wtinsights")
    redis_url: str = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0")
    accounts_file: str = os.environ.get("ACCOUNTS_FILE", "accounts.yaml")


settings = Settings()


def connect():
    """建 MariaDB 连接。驱动缺失时给出可操作的提示。"""
    try:
        import mariadb
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "缺少 mariadb 驱动。容器内已装；本机跑请先 pip install mariadb"
        ) from exc

    return mariadb.connect(
        host=settings.db_host,
        port=settings.db_port,
        database=settings.db_name,
        user=settings.db_user,
        password=settings.db_password,
    )

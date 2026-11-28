"""运行期配置（集中读取环境变量）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlparse


@dataclass(frozen=True)
class Settings:
    accounts_file: str = os.environ.get("ACCOUNTS_FILE", "accounts.yaml")


settings = Settings()


def public_base_url(request) -> str:
    """解析对外站点根地址。

    优先使用显式配置的 ``WT_PUBLIC_BASE_URL``（适用于多层反代或 Docker 网桥场景），
    未配置时回退到请求本身的 ``request.base_url``。
    """

    configured = os.environ.get("WT_PUBLIC_BASE_URL", "").strip().rstrip("/")
    if configured:
        parsed = urlparse(configured)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
    return str(request.base_url).rstrip("/")

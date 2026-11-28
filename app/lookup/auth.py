from __future__ import annotations

import hashlib
import hmac
import os
import re
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass


class LookupAuthUnavailable(RuntimeError):
    pass


class LookupUnauthorized(PermissionError):
    pass


class LookupRateLimited(RuntimeError):
    def __init__(self, retry_after: int) -> None:
        super().__init__("lookup request limit exceeded")
        self.retry_after = max(1, int(retry_after))


@dataclass(frozen=True)
class LookupPrincipal:
    """调用方身份。fingerprint 用于隔离配额。

    两种来源：
      - 设备令牌（wtd_ 前缀）→ fingerprint 按用户派生，配额自然按人隔离
      - 共享 API key → fingerprint 按 key 派生，同一 key 的所有客户端共享配额
    优先设备令牌；共享 key 保留是为了兼容尚未迁移的部署。
    """

    fingerprint: str
    user_id: int | None = None
    username: str | None = None

    @property
    def is_device(self) -> bool:
        return self.user_id is not None


def _split_keys(value: str) -> list[str]:
    return [
        item.strip()
        for item in re.split(r"[,\r\n]+", value)
        if item.strip()
    ]


def configured_lookup_keys() -> list[str]:
    configured = _split_keys(os.environ.get("WT_LOOKUP_API_KEYS", ""))
    if not configured:
        fallback = os.environ.get("WT_LIVE_API_KEY", "").strip()
        configured = [fallback] if fallback else []
    # Preserve configuration order while avoiding duplicate comparisons.
    return list(dict.fromkeys(configured))


def validate_lookup_auth_config() -> None:
    """启动期检查。

    设备令牌上线后共享 key 不再是必需项，所以这里【不再抛异常】——
    之前缺一个环境变量会让整个进程起不来，连不需要鉴权的公开查询页
    都一起挂掉（线上因此宕机过一次）。缺配置只记一条日志，
    真正的拒绝发生在请求到达时。
    """
    if not configured_lookup_keys():
        import logging
        logging.getLogger(__name__).info(
            "未配置 WT_LOOKUP_API_KEYS —— 仅接受设备令牌（wtd_ 前缀）"
        )


def token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:20]


DEVICE_TOKEN_PREFIX = "wtd_"


def _authenticate_device(token: str) -> LookupPrincipal | None:
    """设备令牌校验。库不可用时返回 None，让调用方回退到共享 key。"""
    from ..auth import device_user
    from ..db import connect

    conn = connect()
    try:
        user = device_user(conn, token)
    finally:
        conn.close()
    if user is None:
        return None
    # 指纹按用户派生：同一用户的多台设备共享配额，不同用户互不影响
    return LookupPrincipal(
        fingerprint=hashlib.sha256(f"user:{user.id}".encode()).hexdigest()[:20],
        user_id=user.id,
        username=user.username,
    )


def authenticate_lookup(authorization: str | None) -> LookupPrincipal:
    prefix = "Bearer "
    raw = (
        authorization[len(prefix):]
        if authorization and authorization.startswith(prefix)
        else ""
    )
    if raw.startswith(DEVICE_TOKEN_PREFIX):
        principal = _authenticate_device(raw)
        if principal is None:
            raise LookupUnauthorized("invalid or revoked device token")
        return principal

    keys = configured_lookup_keys()
    if not keys:
        raise LookupAuthUnavailable(
            "no shared API key configured; use a device token (wtd_ prefix)"
        )
    supplied = (
        authorization[len(prefix) :]
        if authorization and authorization.startswith(prefix)
        else ""
    )
    matched_key: str | None = None
    # Compare every configured key so key position does not create an early exit.
    for expected in keys:
        matched = hmac.compare_digest(supplied, expected)
        if matched:
            matched_key = expected
    if not supplied or matched_key is None:
        raise LookupUnauthorized("invalid lookup bearer token")
    return LookupPrincipal(fingerprint=token_fingerprint(matched_key))


class LookupQuota:
    """In-memory request-rate and active-job limits, isolated by key hash."""

    def __init__(self, *, clock=time.monotonic) -> None:
        self.clock = clock
        self._requests: dict[str, deque[float]] = defaultdict(deque)
        self._active: dict[str, int] = defaultdict(int)
        self._lock = threading.Lock()

    @staticmethod
    def _positive_env(name: str, default: int) -> int:
        try:
            return max(1, int(os.environ.get(name, str(default))))
        except ValueError:
            return default

    def check_request(self, fingerprint: str) -> None:
        limit = self._positive_env("WT_LOOKUP_RATE_LIMIT_REQUESTS", 120)
        window = self._positive_env("WT_LOOKUP_RATE_WINDOW_SECONDS", 60)
        now = self.clock()
        with self._lock:
            recent = self._requests[fingerprint]
            while recent and recent[0] <= now - window:
                recent.popleft()
            if len(recent) >= limit:
                retry_after = int(max(1, window - (now - recent[0])))
                raise LookupRateLimited(retry_after)
            recent.append(now)

    def reserve_job(self, fingerprint: str) -> None:
        limit = self._positive_env("WT_LOOKUP_MAX_ACTIVE_JOBS_PER_KEY", 4)
        with self._lock:
            if self._active[fingerprint] >= limit:
                raise LookupRateLimited(2)
            self._active[fingerprint] += 1

    def release_job(self, fingerprint: str) -> None:
        with self._lock:
            if self._active.get(fingerprint, 0) <= 1:
                self._active.pop(fingerprint, None)
            else:
                self._active[fingerprint] -= 1

    def seed_active(self, counts: dict[str, int]) -> None:
        with self._lock:
            self._active = defaultdict(
                int, {key: max(0, int(value)) for key, value in counts.items()}
            )

    def reset(self) -> None:
        with self._lock:
            self._requests.clear()
            self._active.clear()


_quota = LookupQuota()


def get_lookup_quota() -> LookupQuota:
    return _quota


def reset_lookup_quota() -> None:
    _quota.reset()

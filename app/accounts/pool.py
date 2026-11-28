"""号池：多账号轮换、限速、失败隔离。

替代原项目的单行 AccessToken 表。设计要点：

- **轮换**：在「可用且已冷却」的账号里挑 last_used 最早的（LRU），避免总用同一个号。
- **限速**：每号一个令牌桶，另加一道全局闸门。默认值保守 —— Gaijin 大概率按 IP 限速
  而非按账号，多号走同一出口未必能提速，号池的真实价值是**容错和 token 冗余**
  （一个号挂了不断流），不是提速。
- **隔离**：登录失败或调用被拒的账号自动停用一段时间，不影响其他号。
- **token 惰性刷新**：快到期才换，不搞定时轮询。

时钟和登录函数都可注入，所以限速/隔离逻辑能用假时钟测，不必真的等待。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from .login import LoginError, Token, login as real_login

logger = logging.getLogger(__name__)

#: token 剩余不足这么多秒就提前换，避免用到一半过期
REFRESH_MARGIN_SECONDS = 120.0


class NoAccountAvailable(RuntimeError):
    """所有账号都被隔离或停用。"""


@dataclass
class Account:
    label: str
    email: str
    password: str
    enabled: bool = True

    token: Token | None = None
    last_used: float = 0.0
    disabled_until: float = 0.0
    disabled_reason: str | None = None
    consecutive_failures: int = 0
    _refreshing: bool = False

    def available_at(self, min_interval: float) -> float:
        """下一次可用的时间点。"""
        return max(self.last_used + min_interval, self.disabled_until)


@dataclass
class PoolConfig:
    #: 单个账号两次请求的最小间隔（秒）
    per_account_interval: float = 2.5
    #: 全局最小间隔（秒）。不管几个号，总速率不超过这个。
    global_interval: float = 1.0
    #: 账号被隔离的时长（秒）
    quarantine_seconds: float = 1800.0
    #: 连续失败多少次就隔离
    failures_before_quarantine: int = 2
    #: 等待可用账号的最长时间（秒）
    max_wait_seconds: float = 120.0


@dataclass
class AccountPool:
    accounts: list[Account]
    config: PoolConfig = field(default_factory=PoolConfig)
    #: 可注入，便于测试
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    login_fn: Callable[[str, str], Token] = field(
        default=lambda email, password: real_login(email, password)
    )

    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _last_global_use: float = 0.0

    def __post_init__(self) -> None:
        if not self.accounts:
            raise ValueError("号池为空：accounts.yaml 里至少要有一个 enabled 账号")

    # ------------------------------------------------------------------ 内部

    def _live(self) -> list[Account]:
        return [a for a in self.accounts if a.enabled]

    def _pick(self, exclude: set[str] | None = None) -> tuple[Account, float]:
        """挑最早可用的账号，返回 (账号, 需要等待的秒数)。"""
        now = self.clock()
        live = [a for a in self._live() if not exclude or a.label not in exclude]
        if not live:
            raise NoAccountAvailable("没有可用的账号")

        idle = [a for a in live if not a._refreshing]
        candidates = idle if idle else live
        best = min(candidates, key=lambda a: a.available_at(self.config.per_account_interval))
        ready_at = max(
            best.available_at(self.config.per_account_interval),
            self._last_global_use + self.config.global_interval,
        )
        return best, max(0.0, ready_at - now)

    def _has_fresh_token(self, account: Account) -> Token | None:
        token = account.token
        if token is not None and token.seconds_left > REFRESH_MARGIN_SECONDS:
            return token
        return None

    def _penalise(self, account: Account, reason: str) -> None:
        account.consecutive_failures += 1
        account.token = None
        if account.consecutive_failures >= self.config.failures_before_quarantine:
            account.disabled_until = self.clock() + self.config.quarantine_seconds
            account.disabled_reason = reason
            logger.warning(
                "账号 %s 连续失败 %d 次，隔离 %.0f 秒：%s",
                account.label, account.consecutive_failures,
                self.config.quarantine_seconds, reason,
            )
        else:
            logger.info("账号 %s 失败一次（%s），暂不隔离", account.label, reason)

    # ------------------------------------------------------------------ 对外

    def _checkout(self) -> tuple[Account, Token]:
        """挑号并拿到有效 token。某个号登录失败就换下一个，而不是让整批任务挂掉。

        这是号池存在的主要意义：单账号方案里一次登录失败就断流。
        冷却等待和上游登录请求都在锁外执行，避免单个号登录超时拖住全进程。
        """
        tried: set[str] = set()
        errors: list[str] = []
        started = self.clock()

        while True:
            wait = 0.0
            account: Account | None = None
            need_login = False

            with self._lock:
                try:
                    picked, wait = self._pick(exclude=tried)
                except NoAccountAvailable:
                    detail = "；".join(errors) if errors else "没有 enabled 的账号"
                    raise NoAccountAvailable(f"号池里没有可用账号 —— {detail}") from None

                elapsed = max(0.0, self.clock() - started)
                if wait > self.config.max_wait_seconds or (
                    wait > 0 and elapsed + wait > self.config.max_wait_seconds
                ):
                    raise NoAccountAvailable(
                        f"所有账号都在冷却/隔离中，最快也要等 {wait:.0f} 秒"
                    )

                if wait == 0.0:
                    if picked._refreshing:
                        # 其他线程正在为这个号换 token，让出锁稍候再看
                        wait = 0.1
                    else:
                        token = self._has_fresh_token(picked)
                        if token is not None:
                            now = self.clock()
                            picked.last_used = now
                            self._last_global_use = now
                            return picked, token
                        picked._refreshing = True
                        account = picked
                        need_login = True

            if wait > 0:
                self.sleep(wait)
                continue

            assert account is not None and need_login
            logger.info("账号 %s 换取新 token", account.label)
            try:
                token = self.login_fn(account.email, account.password)
            except LoginError as exc:
                with self._lock:
                    account._refreshing = False
                    self._penalise(account, f"登录失败: {exc}")
                tried.add(account.label)
                errors.append(f"{account.label}: {exc}")
                logger.warning("账号 %s 不可用，换下一个", account.label)
                continue
            except Exception:
                with self._lock:
                    account._refreshing = False
                raise

            with self._lock:
                account._refreshing = False
                account.token = token
                # 注意：这里【不】重置 consecutive_failures。
                # 调用失败会清掉 token，下次就要重新登录；若登录成功即清零计数，
                # 就成了「调用失败 → 重新登录 → 计数归零」的循环，账号永远攒不够
                # 失败次数，隔离机制形同虚设。只有【完整用成功一次】才算恢复健康
                # （见 acquire() 的 else 分支）。
                now = self.clock()
                account.last_used = now
                self._last_global_use = now
                return account, token

    @contextmanager
    def acquire(self) -> Iterator[tuple[Account, Token]]:
        """借一个账号和它的有效 token。

        用法::

            with pool.acquire() as (account, token):
                resp = call_gaijin(token)

        块内抛异常会被记为该账号的一次失败（连续失败到阈值就隔离），异常继续上抛。
        登录失败的账号会被自动跳过，只有【所有】账号都不可用时才抛 NoAccountAvailable。
        """
        account, token = self._checkout()
        try:
            yield account, token
        except Exception as exc:  # noqa: BLE001 — 记账后原样上抛
            with self._lock:
                self._penalise(account, f"{type(exc).__name__}: {exc}")
            raise
        else:
            with self._lock:
                account.consecutive_failures = 0

    def status(self) -> list[dict]:
        """给运维看的快照。"""
        with self._lock:
            now = self.clock()
            return [
                {
                    "label": a.label,
                    "enabled": a.enabled,
                    "quarantined": a.disabled_until > now,
                    "quarantine_left": max(0.0, a.disabled_until - now),
                    "reason": a.disabled_reason,
                    "token_seconds_left": a.token.seconds_left if a.token else 0.0,
                    "failures": a.consecutive_failures,
                }
                for a in self.accounts
            ]


_shared_pool: AccountPool | None = None
_shared_pool_lock = threading.Lock()


def get_shared_pool(path: str | "os.PathLike[str]") -> AccountPool:  # noqa: F821
    """返回进程级共享号池，保证网页/实时/批量查询共用同一份限速与隔离状态。"""
    global _shared_pool
    if _shared_pool is None:
        with _shared_pool_lock:
            if _shared_pool is None:
                _shared_pool = AccountPool(load_accounts(path))
    return _shared_pool


def reset_shared_pool() -> None:
    """仅供测试重置进程级共享号池。"""
    global _shared_pool
    with _shared_pool_lock:
        _shared_pool = None


def load_accounts(path: str | "os.PathLike[str]") -> list[Account]:  # noqa: F821
    """从 accounts.yaml 读号池。只取 enabled 的。"""
    import os  # noqa: F401  (仅为类型注解)

    import yaml

    with open(path, encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}

    accounts = []
    for entry in data.get("accounts", []):
        if not entry.get("enabled", True):
            continue
        missing = {"label", "email", "password"} - set(entry)
        if missing:
            raise ValueError(f"accounts.yaml 条目缺字段 {missing}: {entry.get('label')}")
        accounts.append(
            Account(
                label=str(entry["label"]),
                email=str(entry["email"]),
                password=str(entry["password"]),
            )
        )
    if not accounts:
        raise ValueError(f"{path} 里没有 enabled 的账号")
    return accounts

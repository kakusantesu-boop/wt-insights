"""号池的轮换、限速、隔离、故障转移。

全部用假时钟 —— 限速逻辑不该靠 sleep 真等来测。
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.accounts.login import LoginError, Token  # noqa: E402
from app.accounts.pool import (  # noqa: E402
    Account,
    AccountPool,
    NoAccountAvailable,
    PoolConfig,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def make_token(seconds_left: float = 3600.0) -> Token:
    return Token(
        token="jwt",
        uid_hint=1,
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=seconds_left),
    )


def make_pool(labels: list[str], login_fn=None, **cfg) -> tuple[AccountPool, FakeClock]:
    clock = FakeClock()
    pool = AccountPool(
        accounts=[Account(label=l, email=f"{l}@x", password="p") for l in labels],
        config=PoolConfig(**cfg),
        clock=clock,
        sleep=clock.sleep,
        login_fn=login_fn or (lambda email, password: make_token()),
    )
    return pool, clock


def test_rotates_round_robin() -> None:
    """连续取号应该轮着来，而不是把一个号用到冷却。"""
    pool, _ = make_pool(["a", "b", "c"])
    used = []
    for _ in range(6):
        with pool.acquire() as (account, _token):
            used.append(account.label)
    assert used == ["a", "b", "c", "a", "b", "c"], used


def test_per_account_interval_enforced() -> None:
    """同一个号两次使用之间必须隔够时间。"""
    pool, clock = make_pool(["solo"], per_account_interval=2.5, global_interval=0)
    with pool.acquire():
        pass
    first = clock.now
    with pool.acquire():
        pass
    assert clock.now - first >= 2.5


def test_global_interval_caps_total_rate() -> None:
    """号再多也不能突破全局速率。"""
    pool, clock = make_pool(
        ["a", "b", "c", "d"], per_account_interval=0, global_interval=1.0
    )
    start = clock.now
    for _ in range(4):
        with pool.acquire():
            pass
    # 4 次调用至少跨越 3 个全局间隔
    assert clock.now - start >= 3.0


def test_login_failure_falls_through_to_next_account() -> None:
    """一个号登录失败必须自动换下一个，而不是让整批任务挂掉。

    这是号池存在的主要意义；曾经就是因为没做这个，一个坏号直接中断了抓取。
    """
    def login_fn(email: str, password: str) -> Token:
        if email.startswith("bad"):
            raise LoginError("Authentication failed")
        return make_token()

    pool, _ = make_pool(["bad", "good"], login_fn=login_fn)
    with pool.acquire() as (account, _token):
        assert account.label == "good"


def test_all_accounts_bad_raises_with_detail() -> None:
    def login_fn(email: str, password: str) -> Token:
        raise LoginError("Authentication failed")

    pool, _ = make_pool(["a", "b"], login_fn=login_fn)
    with pytest.raises(NoAccountAvailable) as excinfo:
        with pool.acquire():
            pass
    assert "Authentication failed" in str(excinfo.value)


def test_failures_quarantine_the_account() -> None:
    """调用连续失败到阈值就被隔离。"""
    pool, clock = make_pool(
        ["solo"], failures_before_quarantine=2, quarantine_seconds=600,
        per_account_interval=0, global_interval=0,
    )
    for _ in range(2):
        with pytest.raises(RuntimeError):
            with pool.acquire():
                raise RuntimeError("boom")

    account = pool.accounts[0]
    assert account.disabled_until > clock.now, "连续失败两次后应该被隔离"
    assert "boom" in (account.disabled_reason or "")


def test_quarantined_account_is_skipped() -> None:
    """被隔离的账号不再被选中，流量全走健康的号。"""
    pool, clock = make_pool(
        ["sick", "healthy"], per_account_interval=0, global_interval=0
    )
    sick = next(a for a in pool.accounts if a.label == "sick")
    sick.disabled_until = clock.now + 600

    for _ in range(4):
        with pool.acquire() as (account, _t):
            assert account.label == "healthy"


def test_quarantine_expires() -> None:
    """隔离到期后账号自动回到轮换里。"""
    pool, clock = make_pool(
        ["a", "b"], per_account_interval=0, global_interval=0
    )
    a = next(x for x in pool.accounts if x.label == "a")
    a.disabled_until = clock.now + 300

    with pool.acquire() as (account, _t):
        assert account.label == "b"

    clock.now += 301
    used = set()
    for _ in range(4):
        with pool.acquire() as (account, _t):
            used.add(account.label)
    assert used == {"a", "b"}, f"隔离到期后 a 应该回来，实际 {used}"


def test_success_resets_failure_counter() -> None:
    pool, _ = make_pool(["a"], failures_before_quarantine=3,
                        per_account_interval=0, global_interval=0)
    with pytest.raises(RuntimeError):
        with pool.acquire():
            raise RuntimeError("transient")
    assert pool.accounts[0].consecutive_failures == 1
    with pool.acquire():
        pass
    assert pool.accounts[0].consecutive_failures == 0


def test_token_reused_until_near_expiry() -> None:
    """token 没快过期就不该重新登录。"""
    calls = []

    def login_fn(email: str, password: str) -> Token:
        calls.append(email)
        return make_token(seconds_left=3600)

    pool, _ = make_pool(["a"], login_fn=login_fn,
                        per_account_interval=0, global_interval=0)
    for _ in range(5):
        with pool.acquire():
            pass
    assert len(calls) == 1, f"应只登录一次，实际 {len(calls)} 次"


def test_expiring_token_triggers_refresh() -> None:
    calls = []

    def login_fn(email: str, password: str) -> Token:
        calls.append(email)
        return make_token(seconds_left=10)   # 低于 REFRESH_MARGIN_SECONDS

    pool, _ = make_pool(["a"], login_fn=login_fn,
                        per_account_interval=0, global_interval=0)
    for _ in range(3):
        with pool.acquire():
            pass
    assert len(calls) == 3, "快过期的 token 每次都该换新"


def test_empty_pool_rejected() -> None:
    with pytest.raises(ValueError):
        AccountPool(accounts=[])


def test_slow_login_does_not_block_other_accounts() -> None:
    """一个账号登录卡住时，其他线程仍应能拿到另一个可用账号。"""
    import threading

    slow_entered = threading.Event()
    release_slow = threading.Event()

    def login_fn(email: str, _password: str) -> Token:
        if email.startswith("slow"):
            slow_entered.set()
            assert release_slow.wait(timeout=3.0)
        return make_token()

    pool = AccountPool(
        accounts=[
            Account(label="slow", email="slow@x", password="p"),
            Account(label="fast", email="fast@x", password="p"),
        ],
        config=PoolConfig(per_account_interval=0.0, global_interval=0.0),
        login_fn=login_fn,
    )
    first_result: list[str] = []

    def run_slow() -> None:
        with pool.acquire() as (account, _token):
            first_result.append(account.label)

    worker = threading.Thread(target=run_slow)
    worker.start()
    try:
        assert slow_entered.wait(timeout=2.0)
        with pool.acquire() as (account, _token):
            assert account.label == "fast"
    finally:
        release_slow.set()
        worker.join(timeout=3.0)
    assert first_result == ["slow"]

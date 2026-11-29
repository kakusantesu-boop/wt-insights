"""登录/注册的资源防护：argon2 并发上限、按 IP 限速、注册先预检再哈希。

argon2-cffi 默认每次哈希/校验占 64 MiB 内存。旧实现既不限并发也不限速，
注册时还先哈希再看邀请码 —— 几个并行的匿名请求就能让 MemoryMax=400M 的服务 OOM。
"""

from __future__ import annotations

import threading
import time

import pytest
from argon2.exceptions import VerifyMismatchError
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.db as db_module
from app import auth
from app.db import connect, init_schema
from app.ratelimit import SlidingWindowLimiter
from app.web import accounts_routes


class CountingHasher:
    """快速、可计数的假 argon2，顺便记录同时进行的运算数。"""

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.calls = 0
        self.active = 0
        self.peak = 0
        self._lock = threading.Lock()

    def _run(self):
        with self._lock:
            self.calls += 1
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(self.delay)
        with self._lock:
            self.active -= 1

    def hash(self, password: str) -> str:
        self._run()
        return "$fake$" + password

    def verify(self, stored: str, supplied: str) -> bool:
        self._run()
        if stored != "$fake$" + supplied:
            raise VerifyMismatchError("mismatch")
        return True


@pytest.fixture
def hasher(monkeypatch) -> CountingHasher:
    fake = CountingHasher()
    monkeypatch.setattr(auth, "_hasher", lambda: fake)
    return fake


@pytest.fixture
def conn(tmp_path, monkeypatch):
    path = tmp_path / "hardening.sqlite3"
    connection = connect(path)
    init_schema(connection)
    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", str(path))
    yield connection
    connection.close()


@pytest.fixture
def client(conn) -> TestClient:
    api = FastAPI()
    api.include_router(accounts_routes.router)
    return TestClient(api)


# ---------------------------------------------------------------- 注册先预检

def test_registration_with_an_unusable_invite_never_hashes(conn, hasher) -> None:
    used = auth.create_invite(conn)
    auth.register(conn, "first", "long-enough-pw", used)
    expired = auth.create_invite(conn, valid_days=-1)
    hasher.calls = 0
    for invite, message in (("does-not-exist", "不存在"), (used, "已被使用"), (expired, "已过期")):
        with pytest.raises(auth.AuthError, match=message):
            auth.register(conn, "second", "long-enough-pw", invite)
    assert hasher.calls == 0


def test_registration_with_a_taken_username_never_hashes(conn, hasher) -> None:
    auth.register(conn, "taken", "long-enough-pw", auth.create_invite(conn))
    hasher.calls = 0
    with pytest.raises(auth.AuthError, match="已被占用"):
        auth.register(conn, "TAKEN", "long-enough-pw", auth.create_invite(conn))
    assert hasher.calls == 0


# ---------------------------------------------------------------- 并发上限

def test_concurrent_password_checks_are_capped(hasher) -> None:
    hasher.delay = 0.05
    threads = [threading.Thread(target=auth.verify_password, args=("$fake$x", "y"))
               for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert hasher.calls == 8
    assert hasher.peak <= auth.HASH_CONCURRENCY


def test_saturated_hashing_reports_busy_instead_of_queueing_forever(hasher, monkeypatch) -> None:
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(auth, "_hash_slots", slots)
    monkeypatch.setattr(auth, "HASH_WAIT_SECONDS", 0.05)
    slots.acquire()                               # 名额被别的请求占满
    try:
        with pytest.raises(auth.AuthBusy):
            auth.verify_password("$fake$x", "x")
    finally:
        slots.release()
    assert hasher.calls == 0


def test_busy_login_answers_503_with_retry_after(client, monkeypatch) -> None:
    def busy(*_args, **_kwargs):
        raise auth.AuthBusy("服务器繁忙，请稍后再试")

    monkeypatch.setattr(auth, "authenticate", busy)
    res = client.post("/login", data={"username": "a", "password": "b"})
    assert res.status_code == 503
    assert int(res.headers["Retry-After"]) >= 1


# ---------------------------------------------------------------- 按 IP 限速

def test_login_attempts_are_rate_limited_per_ip(conn, client, hasher) -> None:
    auth.register(conn, "victim", "long-enough-pw", auth.create_invite(conn))
    limit = accounts_routes.AUTH_ATTEMPTS.limit
    for _ in range(limit):
        res = client.post("/login", data={"username": "victim", "password": "guess"},
                          follow_redirects=False)
        assert res.status_code == 401
    before = hasher.calls
    res = client.post("/login", data={"username": "victim", "password": "long-enough-pw"},
                      follow_redirects=False)
    assert res.status_code == 429
    assert int(res.headers["Retry-After"]) >= 1
    assert hasher.calls == before                 # 被限速的请求不再触发 argon2

    accounts_routes.reset_auth_rate_limits()
    res = client.post("/login", data={"username": "victim", "password": "long-enough-pw"},
                      follow_redirects=False)
    assert res.status_code == 303


def test_registration_shares_the_same_per_ip_budget(client, hasher) -> None:
    for _ in range(accounts_routes.AUTH_ATTEMPTS.limit):
        client.post("/register", data={"username": "x_user", "password": "long-enough-pw",
                                       "invite": "nope"})
    res = client.post("/register", data={"username": "x_user", "password": "long-enough-pw",
                                         "invite": "nope"})
    assert res.status_code == 429
    assert hasher.calls == 0                      # 假邀请码从头到尾都没触发哈希


def test_throttle_message_is_translated(client, monkeypatch) -> None:
    monkeypatch.setattr(accounts_routes, "AUTH_ATTEMPTS", SlidingWindowLimiter(1, 300))
    client.post("/login", data={"username": "a", "password": "b"})
    res = client.post("/login?lang=en", data={"username": "a", "password": "b"})
    assert res.status_code == 429
    assert "Too many attempts" in res.text


# ---------------------------------------------------------------- 限速器本身

def test_sliding_window_forgets_old_hits() -> None:
    now = [0.0]
    limiter = SlidingWindowLimiter(2, 10, clock=lambda: now[0])
    assert limiter.hit("ip") is None
    assert limiter.hit("ip") is None
    assert limiter.hit("ip") == pytest.approx(10)
    now[0] = 10.5
    assert limiter.hit("ip") is None
    assert limiter.hit("other-ip") is None


def test_sliding_window_memory_is_bounded() -> None:
    limiter = SlidingWindowLimiter(5, 60, clock=lambda: 0.0, max_keys=100)
    for n in range(1_000):
        limiter.hit(f"10.0.{n // 256}.{n % 256}")
    assert len(limiter) <= 100

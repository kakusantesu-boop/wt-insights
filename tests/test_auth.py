"""用户体系：注册、登录、会话、配额、设备令牌。

安全相关的行为都单独测，尤其是「默认拒绝」那几条 —— 这类逻辑一旦被
无意改成默认放行，功能照常работает，只有攻击者会发现。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

pytest.importorskip("argon2", reason="需要 argon2-cffi")

from app import auth  # noqa: E402
from app.db import connect, init_schema  # noqa: E402


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "auth.sqlite3")
    init_schema(c)
    yield c
    c.close()


@pytest.fixture
def user(conn):
    code = auth.create_invite(conn)
    return auth.register(conn, "alice", "correct-horse", code)


# ---------------------------------------------------------------- 注册

def test_register_consumes_invite(conn):
    code = auth.create_invite(conn)
    auth.register(conn, "bob", "hunter2-long", code)
    with pytest.raises(auth.AuthError, match="已被使用"):
        auth.register(conn, "carol", "hunter2-long", code)


def test_register_rejects_unknown_invite(conn):
    with pytest.raises(auth.AuthError, match="不存在"):
        auth.register(conn, "bob", "hunter2-long", "nope")


def test_register_rejects_duplicate_username(conn):
    auth.register(conn, "bob", "hunter2-long", auth.create_invite(conn))
    with pytest.raises(auth.AuthError, match="已被占用"):
        auth.register(conn, "BOB", "hunter2-long", auth.create_invite(conn))


def test_register_rejects_weak_password(conn):
    with pytest.raises(auth.AuthError, match="至少"):
        auth.register(conn, "bob", "short", auth.create_invite(conn))


def test_failed_registration_does_not_burn_invite(conn):
    """密码不合格时邀请码必须还能用 —— 否则一次手滑就废掉一个码。"""
    code = auth.create_invite(conn)
    with pytest.raises(auth.AuthError):
        auth.register(conn, "bob", "short", code)
    auth.register(conn, "bob", "long-enough-pw", code)


def test_password_is_not_stored_in_plaintext(conn, user):
    row = conn.execute("SELECT password_hash FROM account_user WHERE id=?",
                       (user.id,)).fetchone()
    assert "correct-horse" not in row["password_hash"]
    assert row["password_hash"].startswith("$argon2")


# ---------------------------------------------------------------- 登录

def test_authenticate_roundtrip(conn, user):
    got = auth.authenticate(conn, "alice", "correct-horse")
    assert got.id == user.id


def test_authenticate_rejects_wrong_password(conn, user):
    with pytest.raises(auth.AuthError):
        auth.authenticate(conn, "alice", "wrong")


def test_authenticate_rejects_unknown_user(conn):
    with pytest.raises(auth.AuthError):
        auth.authenticate(conn, "ghost", "whatever")


def test_disabled_account_cannot_log_in(conn, user):
    conn.execute("UPDATE account_user SET disabled=1 WHERE id=?", (user.id,))
    with pytest.raises(auth.AuthError, match="停用"):
        auth.authenticate(conn, "alice", "correct-horse")


# ---------------------------------------------------------------- 会话

def test_session_roundtrip(conn, user):
    token = auth.start_session(conn, user)
    assert auth.session_user(conn, token).id == user.id


def test_session_token_stored_only_as_hash(conn, user):
    token = auth.start_session(conn, user)
    rows = [r["id"] for r in conn.execute("SELECT id FROM user_session")]
    assert token not in rows, "会话 token 明文进了数据库"


def test_logout_invalidates_session(conn, user):
    token = auth.start_session(conn, user)
    auth.end_session(conn, token)
    assert auth.session_user(conn, token) is None


def test_unknown_and_empty_tokens_rejected(conn):
    assert auth.session_user(conn, None) is None
    assert auth.session_user(conn, "") is None
    assert auth.session_user(conn, "forged") is None


def test_expired_session_rejected(conn, user):
    token = auth.start_session(conn, user)
    conn.execute("UPDATE user_session SET expires_at='2000-01-01 00:00:00'")
    assert auth.session_user(conn, token) is None


def test_disabling_user_kills_existing_sessions(conn, user):
    token = auth.start_session(conn, user)
    conn.execute("UPDATE account_user SET disabled=1 WHERE id=?", (user.id,))
    assert auth.session_user(conn, token) is None


# ---------------------------------------------------------------- 配额

def test_quota_counts_up(conn, user):
    assert auth.quota_state(conn, user)["used"] == 0
    auth.consume_quota(conn, user)
    auth.consume_quota(conn, user)
    assert auth.quota_state(conn, user)["used"] == 2


def test_quota_blocks_past_limit(conn):
    code = auth.create_invite(conn)
    small = auth.register(conn, "dave", "long-enough-pw", code)
    conn.execute("UPDATE account_user SET daily_quota=2 WHERE id=?", (small.id,))
    small = auth.authenticate(conn, "dave", "long-enough-pw")

    auth.consume_quota(conn, small)
    auth.consume_quota(conn, small)
    with pytest.raises(auth.QuotaExceeded):
        auth.consume_quota(conn, small)


def test_rejected_request_does_not_consume_quota(conn):
    """超限那次不能把计数继续推高，否则次日统计会虚高。"""
    code = auth.create_invite(conn)
    u = auth.register(conn, "erin", "long-enough-pw", code)
    conn.execute("UPDATE account_user SET daily_quota=1 WHERE id=?", (u.id,))
    u = auth.authenticate(conn, "erin", "long-enough-pw")

    auth.consume_quota(conn, u)
    with pytest.raises(auth.QuotaExceeded):
        auth.consume_quota(conn, u)
    assert auth.quota_state(conn, u)["used"] == 1


def test_admin_bypasses_quota(conn):
    code = auth.create_invite(conn)
    u = auth.register(conn, "root", "long-enough-pw", code)
    conn.execute("UPDATE account_user SET role='admin', daily_quota=0 WHERE id=?",
                 (u.id,))
    u = auth.authenticate(conn, "root", "long-enough-pw")
    for _ in range(5):
        auth.consume_quota(conn, u)


# ---------------------------------------------------------------- 设备令牌

def test_device_token_roundtrip(conn, user):
    token = auth.issue_device_token(conn, user, "笔记本")
    assert auth.device_user(conn, token).id == user.id


def test_device_token_stored_only_as_hash(conn, user):
    token = auth.issue_device_token(conn, user)
    rows = [r["token_hash"] for r in conn.execute("SELECT token_hash FROM device_token")]
    assert token not in rows


def test_revoked_device_token_rejected(conn, user):
    token = auth.issue_device_token(conn, user)
    tid = auth.list_device_tokens(conn, user)[0]["id"]
    assert auth.revoke_device_token(conn, user, tid)
    assert auth.device_user(conn, token) is None


def test_cannot_revoke_another_users_token(conn, user):
    other = auth.register(conn, "mallory", "long-enough-pw", auth.create_invite(conn))
    auth.issue_device_token(conn, user)
    tid = auth.list_device_tokens(conn, user)[0]["id"]
    assert auth.revoke_device_token(conn, other, tid) is False
    assert auth.list_device_tokens(conn, user)[0]["revoked_at"] is None


def test_device_token_and_session_are_separate_credentials(conn, user):
    """设备令牌不能当会话用，反之亦然 —— 一边泄露不该波及另一边。"""
    session = auth.start_session(conn, user)
    device = auth.issue_device_token(conn, user)
    assert auth.device_user(conn, session) is None
    assert auth.session_user(conn, device) is None

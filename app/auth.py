"""用户体系：邀请码注册、会话、抓取配额、设备令牌。

## 为什么需要它

抓取会消耗号池里的真实战雷账号去打 Gaijin 接口。上线初期 `/p/{userid}`
无需登录就能触发抓取，等于开放了一个 Gaijin API 代理 —— 任何人写个
`for i in range(1, 99999999)` 就能烧光配额并让那几个账号因高频枚举被封。
所以这套体系的核心目的不是「认人」，是**把触发抓取的权限收回来**。

## 几个刻意的选择

**服务端会话，不用 JWT。** 这里有登出、封禁、按日配额，JWT 的撤销问题是
纯负担；SQLite 存 session 表完全够用。

**只存哈希，不存明文。** 会话 token 与设备令牌都只在库里留 sha256，
明文仅存在于用户的 Cookie / 客户端配置里。库被读走也无法直接冒充。

**密码用 argon2id。** 且与号池的战雷账号密码完全隔离 —— 后者是明文存的
（Gaijin 登录需要原文），两者绝不能同源。

**配额按 (用户, 日期) 计数。** 天然按天重置，不需要任何定时清零任务。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

SESSION_COOKIE = "wt_session"
SESSION_DAYS = 30
USERNAME_RE = re.compile(r"^[A-Za-z0-9_\-]{3,32}$")
MIN_PASSWORD_LEN = 8

#: 新用户默认每日抓取次数。
#: 设得很高是有意的：邀请制本身已经把门槛前移到「拿到邀请码」这一步，
#: 配额留着是为了在某个账号被盗用或脚本化时有个止损上限，
#: 而不是限制正常使用。真出问题时把单个用户的 daily_quota 调低即可。
DEFAULT_DAILY_QUOTA = int(os.environ.get("WT_DAILY_QUOTA", "99999"))

#: 同时进行的 argon2 运算上限。argon2-cffi 默认参数每次要 64 MiB 内存：实测 8 个
#: 并发校验峰值多吃约 450 MiB，而 systemd 单元给的是 MemoryMax=400M —— 几个并发的
#: 匿名登录请求就能让服务被 OOM 杀掉。超出名额的请求排队，等太久就请用户稍后再试。
HASH_CONCURRENCY = 2
HASH_WAIT_SECONDS = 5.0
_hash_slots = threading.BoundedSemaphore(HASH_CONCURRENCY)


class AuthError(Exception):
    """凭据或输入不合法。消息可直接展示给用户。"""


class AuthBusy(AuthError):
    """密码哈希名额已满，等待超时。调用方应返回 503 而不是「密码错误」。"""


class QuotaExceeded(Exception):
    """今日抓取配额已用尽。"""


@dataclass(frozen=True)
class User:
    id: int
    username: str
    role: str
    daily_quota: int

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


# ---------------------------------------------------------------- 密码

def _hasher():
    try:
        from argon2 import PasswordHasher
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("缺少 argon2-cffi，先 pip install argon2-cffi") from exc
    return PasswordHasher()


@contextmanager
def _hash_slot():
    if not _hash_slots.acquire(timeout=HASH_WAIT_SECONDS):
        raise AuthBusy("服务器繁忙，请稍后再试")
    try:
        yield
    finally:
        _hash_slots.release()


def _check_password_strength(password: str) -> None:
    if len(password) < MIN_PASSWORD_LEN:
        raise AuthError(f"密码至少 {MIN_PASSWORD_LEN} 位")


def hash_password(password: str) -> str:
    _check_password_strength(password)
    with _hash_slot():
        return _hasher().hash(password)


def verify_password(stored: str, supplied: str) -> bool:
    from argon2.exceptions import VerifyMismatchError, VerificationError
    with _hash_slot():
        try:
            return _hasher().verify(stored, supplied)
        except (VerifyMismatchError, VerificationError):
            return False


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _text(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- 邀请码

def create_invite(conn: sqlite3.Connection, created_by: int | None = None,
                  valid_days: int = 30) -> str:
    code = secrets.token_urlsafe(9)
    conn.execute(
        "INSERT INTO invite_code (code, created_by, expires_at) VALUES (?,?,?)",
        (code, created_by, _text(_now() + timedelta(days=valid_days))),
    )
    return code


def _check_invite(conn: sqlite3.Connection, code: str) -> None:
    row = conn.execute(
        "SELECT used_by, expires_at FROM invite_code WHERE code = ?", (code,)
    ).fetchone()
    if row is None:
        raise AuthError("邀请码不存在")
    if row["used_by"] is not None:
        raise AuthError("邀请码已被使用")
    if row["expires_at"] and row["expires_at"] < _text(_now()):
        raise AuthError("邀请码已过期")


def _claim_invite(conn: sqlite3.Connection, code: str, user_id: int) -> None:
    _check_invite(conn, code)
    cur = conn.execute(
        """UPDATE invite_code SET used_by = ?, used_at = ?
           WHERE code = ? AND used_by IS NULL""",
        (user_id, _text(_now()), code),
    )
    if cur.rowcount != 1:
        raise AuthError("邀请码已被使用")


# ---------------------------------------------------------------- 注册登录

def register(conn: sqlite3.Connection, username: str, password: str,
             invite: str) -> User:
    username = username.strip()
    invite = invite.strip()
    if not USERNAME_RE.match(username):
        raise AuthError("用户名只能是 3–32 位字母、数字、下划线或连字符")
    _check_password_strength(password)   # 先校验密码强度再占用邀请码

    # 哈希之前先做只读预检：argon2 每次要 64 MiB 内存，不能让拿着假邀请码、
    # 或用户名已被占用的匿名请求白白触发它。正式检查仍在下面的事务里，防并发。
    if conn.execute(
        "SELECT 1 FROM account_user WHERE username = ?", (username,)
    ).fetchone():
        raise AuthError("用户名已被占用")
    _check_invite(conn, invite)

    digest = hash_password(password)

    conn.execute("BEGIN IMMEDIATE")
    try:
        exists = conn.execute(
            "SELECT 1 FROM account_user WHERE username = ?", (username,)
        ).fetchone()
        if exists:
            raise AuthError("用户名已被占用")

        cur = conn.execute(
            """INSERT INTO account_user (username, password_hash, daily_quota)
               VALUES (?,?,?)""",
            (username, digest, DEFAULT_DAILY_QUOTA),
        )
        user_id = cur.lastrowid
        _claim_invite(conn, invite, user_id)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    logger.info("新用户注册：%s (id=%s)", username, user_id)
    return User(id=user_id, username=username, role="user",
                daily_quota=DEFAULT_DAILY_QUOTA)


def authenticate(conn: sqlite3.Connection, username: str, password: str) -> User:
    row = conn.execute(
        """SELECT id, username, password_hash, role, daily_quota, disabled
           FROM account_user WHERE username = ?""",
        (username.strip(),),
    ).fetchone()

    # 用户不存在时也走一次哈希校验，避免用响应时间差探测用户名是否存在
    stored = row["password_hash"] if row else (
        "$argon2id$v=19$m=65536,t=3,p=4$" + "A" * 22 + "$" + "B" * 43
    )
    ok = verify_password(stored, password)

    if not row or not ok:
        raise AuthError("用户名或密码错误")
    if row["disabled"]:
        raise AuthError("账号已被停用")

    conn.execute("UPDATE account_user SET last_login_at = ? WHERE id = ?",
                 (_text(_now()), row["id"]))
    return User(id=row["id"], username=row["username"],
                role=row["role"], daily_quota=row["daily_quota"])


# ---------------------------------------------------------------- 会话

def start_session(conn: sqlite3.Connection, user: User, *,
                  user_agent: str = "", ip: str = "") -> str:
    """返回明文 token（写进 Cookie）。库里只留哈希。"""
    token = secrets.token_urlsafe(32)
    conn.execute(
        """INSERT INTO user_session (id, user_id, expires_at, user_agent, ip)
           VALUES (?,?,?,?,?)""",
        (_sha256(token), user.id, _text(_now() + timedelta(days=SESSION_DAYS)),
         user_agent[:200], ip[:64]),
    )
    return token


def session_user(conn: sqlite3.Connection, token: str | None) -> User | None:
    if not token:
        return None
    row = conn.execute(
        """SELECT u.id, u.username, u.role, u.daily_quota
           FROM user_session s JOIN account_user u ON u.id = s.user_id
           WHERE s.id = ? AND s.expires_at > ? AND u.disabled = 0""",
        (_sha256(token), _text(_now())),
    ).fetchone()
    if row is None:
        return None
    return User(id=row["id"], username=row["username"],
                role=row["role"], daily_quota=row["daily_quota"])


def end_session(conn: sqlite3.Connection, token: str | None) -> None:
    if token:
        conn.execute("DELETE FROM user_session WHERE id = ?", (_sha256(token),))


def purge_expired_sessions(conn: sqlite3.Connection) -> int:
    cur = conn.execute("DELETE FROM user_session WHERE expires_at <= ?",
                       (_text(_now()),))
    return cur.rowcount


# ---------------------------------------------------------------- 配额

def quota_state(conn: sqlite3.Connection, user: User) -> dict:
    day = _now().strftime("%Y-%m-%d")
    row = conn.execute(
        "SELECT used FROM fetch_quota WHERE user_id = ? AND day = ?",
        (user.id, day),
    ).fetchone()
    used = row["used"] if row else 0
    return {"used": used, "limit": user.daily_quota,
            "left": max(0, user.daily_quota - used), "day": day}


def consume_quota(conn: sqlite3.Connection, user: User, cost: int = 1) -> dict:
    """扣配额。管理员不计数，但仍返回状态便于展示。"""
    if user.is_admin:
        return {**quota_state(conn, user), "unlimited": True}

    day = _now().strftime("%Y-%m-%d")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT used FROM fetch_quota WHERE user_id = ? AND day = ?",
            (user.id, day),
        ).fetchone()
        used = row["used"] if row else 0
        if used + cost > user.daily_quota:
            raise QuotaExceeded(
                f"今日抓取配额已用尽（{user.daily_quota} 次/天），明日 00:00 UTC 重置"
            )
        conn.execute(
            """INSERT INTO fetch_quota (user_id, day, used) VALUES (?,?,?)
               ON CONFLICT(user_id, day) DO UPDATE SET used = used + excluded.used""",
            (user.id, day, cost),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    new_used = used + cost
    return {"used": new_used, "limit": user.daily_quota,
            "left": max(0, user.daily_quota - new_used), "day": day}


#: 实时/批量查询条目因配额用尽而未抓取时写进 last_error 的说明（这两套 API 的消息是英文）
FETCH_QUOTA_EXHAUSTED = "daily fetch quota exhausted"


def user_by_id(conn: sqlite3.Connection, user_id: int) -> User | None:
    """按 id 取启用中的站点用户；不存在或已停用返回 None。"""
    row = conn.execute(
        """SELECT id, username, role, daily_quota FROM account_user
           WHERE id = ? AND disabled = 0""",
        (user_id,),
    ).fetchone()
    if row is None:
        return None
    return User(id=row["id"], username=row["username"], role=row["role"],
                daily_quota=row["daily_quota"])


def has_fetch_quota(conn: sqlite3.Connection, user_id: int) -> bool:
    """这个用户现在还能否触发上游请求。和网页搜索一样只看「还有没有」，不扣次。"""
    user = user_by_id(conn, user_id)
    if user is None:
        return False
    return user.is_admin or quota_state(conn, user)["left"] > 0


def charge_fetch(conn: sqlite3.Connection, user_id: int) -> None:
    """设备令牌触发的一次上游抓取，扣其所属用户 1 次配额。

    网页路径一直在计配额，但实时对局和批量查询这两条设备令牌 API 不计 ——
    配额为 0 的用户照样能经它们无限触发抓取，号池被烧、被封的风险正是这套
    用户体系要防的。用尽、或用户已停用时抛 QuotaExceeded；管理员不计数。
    """
    user = user_by_id(conn, user_id)
    if user is None:
        raise QuotaExceeded("账号不存在或已停用")
    consume_quota(conn, user)


# ---------------------------------------------------------------- 设备令牌

def issue_device_token(conn: sqlite3.Connection, user: User,
                       label: str = "") -> str:
    """给配套客户端签发令牌。明文只在此刻返回一次。"""
    token = f"wtd_{secrets.token_urlsafe(30)}"
    conn.execute(
        "INSERT INTO device_token (user_id, token_hash, label) VALUES (?,?,?)",
        (user.id, _sha256(token), label[:64]),
    )
    return token


def device_user(conn: sqlite3.Connection, token: str | None) -> User | None:
    if not token:
        return None
    row = conn.execute(
        """SELECT u.id, u.username, u.role, u.daily_quota, d.id AS device_id
           FROM device_token d JOIN account_user u ON u.id = d.user_id
           WHERE d.token_hash = ? AND d.revoked_at IS NULL AND u.disabled = 0""",
        (_sha256(token),),
    ).fetchone()
    if row is None:
        return None
    conn.execute("UPDATE device_token SET last_used_at = ? WHERE id = ?",
                 (_text(_now()), row["device_id"]))
    return User(id=row["id"], username=row["username"],
                role=row["role"], daily_quota=row["daily_quota"])


def revoke_device_token(conn: sqlite3.Connection, user: User, token_id: int) -> bool:
    cur = conn.execute(
        """UPDATE device_token SET revoked_at = ?
           WHERE id = ? AND user_id = ? AND revoked_at IS NULL""",
        (_text(_now()), token_id, user.id),
    )
    return cur.rowcount > 0


def list_device_tokens(conn: sqlite3.Connection, user: User) -> list[dict]:
    return [dict(r) for r in conn.execute(
        """SELECT id, label, created_at, last_used_at, revoked_at
           FROM device_token WHERE user_id = ? ORDER BY created_at DESC""",
        (user.id,),
    )]


# ---------------------------------------------------------------- 引导

def ensure_admin(conn: sqlite3.Connection) -> str | None:
    """首次启动时按环境变量创建管理员。已存在则不动。

    返回新建时使用的用户名，便于日志提示；未创建返回 None。
    """
    username = os.environ.get("WT_ADMIN_USER", "").strip()
    password = os.environ.get("WT_ADMIN_PASSWORD", "")
    if not username or not password:
        return None
    exists = conn.execute(
        "SELECT 1 FROM account_user WHERE username = ?", (username,)
    ).fetchone()
    if exists:
        return None
    conn.execute(
        """INSERT INTO account_user (username, password_hash, role, daily_quota)
           VALUES (?,?,'admin',100000)""",
        (username, hash_password(password)),
    )
    logger.info("已创建管理员账号 %s", username)
    return username

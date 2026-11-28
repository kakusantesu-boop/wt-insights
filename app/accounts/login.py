"""Use the verified Gaijin login endpoint to issue an API token."""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import requests

logger = logging.getLogger(__name__)

LOGIN_URL = "https://login.gaijin.net/login.php"

# 游戏客户端标识，取自原项目
CLIENT_GUID = "win_72ba0e93-a10f-421b-8a6b-16dc182652d5"
GAPP_ID = "79"

class LoginError(RuntimeError):
    """登录失败。调用方据此把账号隔离。"""


@dataclass(frozen=True)
class Token:
    token: str
    uid_hint: int
    expires_at: datetime

    @property
    def seconds_left(self) -> float:
        return (self.expires_at - datetime.now(timezone.utc)).total_seconds()


def _decode_jwt_claims(token: str) -> dict:
    """只读 payload，不验签 —— 我们只关心 exp。"""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        logger.warning("JWT payload 解不开，将使用保守的默认有效期")
        return {}


def _expiry_from(token: str, response_ttl: int | None, fallback_seconds: int) -> datetime:
    """取 JWT exp 与响应体 token_exp 中【较早】的那个。

    实测登录响应里 token_exp=3600（1 小时），而 JWT 的 exp 是 30 天后 —— 两者差 720 倍。
    JWT 是身份凭证的有效期，能否继续调用 char 服务器由前者决定，所以必须取小值，
    否则号池会以为 token 还能用一个月，实际早就被拒了。
    """
    now = datetime.now(timezone.utc)
    candidates: list[datetime] = []

    claims = _decode_jwt_claims(token)
    exp = claims.get("exp")
    if isinstance(exp, (int, float)):
        candidates.append(datetime.fromtimestamp(exp, tz=timezone.utc))

    if isinstance(response_ttl, (int, float)) and response_ttl > 0:
        candidates.append(now + timedelta(seconds=response_ttl))

    if not candidates:
        return now + timedelta(seconds=fallback_seconds)
    return min(candidates)


def login(
    email: str,
    password: str,
    *,
    timeout: int = 30,
    fallback_ttl_seconds: int = 600,
) -> Token:
    """Exchange credentials for a token over verified HTTPS."""
    payload = {
        "client": CLIENT_GUID,
        "game": "wt",
        "gapp_id": GAPP_ID,
        "login": email,
        "meta": "1",
        "password": password,
        "v": "2",
    }
    headers = {"User-Agent": "wt"}

    try:
        response = requests.post(
            LOGIN_URL, data=payload, headers=headers, timeout=timeout,
            verify=True, allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise LoginError("Could not connect to the Gaijin login endpoint") from exc

    status = response.status_code
    try:
        data = response.json()
    except ValueError as exc:
        raise LoginError(f"Gaijin login returned invalid JSON (HTTP {status})") from exc
    if not isinstance(data, dict):
        raise LoginError(f"Gaijin login returned an unexpected response (HTTP {status})")
    token = data.get("jwt")
    if not isinstance(token, str) or not token or status != 200:
        raise LoginError(f"Gaijin login did not issue a token (HTTP {status})")
    try:
        uid_hint = int(data["user_id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise LoginError("Gaijin login did not return a valid user ID") from exc
    return Token(
        token=token,
        uid_hint=uid_hint,
        expires_at=_expiry_from(token, data.get("token_exp"), fallback_ttl_seconds),
    )

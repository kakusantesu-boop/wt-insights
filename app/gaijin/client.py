"""char 服务器客户端：查玩家公开战绩、批量档案、按昵称搜 userid。

协议取自原项目（djandDK/thunderinsights），header 里用 `action` 区分接口。
返回体是 FAT BLK 二进制，交给 app.decode.charblk 解析。
"""

from __future__ import annotations

import logging
import random
from dataclasses import dataclass

import requests

from nickname_text import nickname_key, normalize_nickname

from ..accounts.pool import AccountPool
from ..decode.charblk import Block, is_error, parse

logger = logging.getLogger(__name__)

CHAR_HOSTS = (
    "https://char-lw-nl-005-2.warthunder.com/char",
    "https://char-lw-nl-005-3.warthunder.com/char",
    "https://char-lw-nl-005-4.warthunder.com/char",
    "https://char-lw-nl-005-5.warthunder.com/char",
)
CONTACT_HOSTS = (
    "https://contact-proxy-01.gaijin.net/json",
    "https://contact-proxy-02.gaijin.net/json",
)
CONTACT_URL = CONTACT_HOSTS[1]
WAR_THUNDER_APP_ID = 1067

ACTION_USERSTAT = "ano_get_public_userstat"
ACTION_TERSE = "cln_get_users_terse_info"
ACTION_SEARCH = "cln_find_users_by_nick_prefix_json"

_LATIN_TO_CYRILLIC_CONFUSABLE = str.maketrans(
    {
        "A": "А",
        "B": "В",
        "C": "С",
        "E": "Е",
        "H": "Н",
        "K": "К",
        "M": "М",
        "O": "О",
        "P": "Р",
        "T": "Т",
        "X": "Х",
        "a": "а",
        "c": "с",
        "e": "е",
        "o": "о",
        "p": "р",
        "x": "х",
    }
)
_CYRILLIC_TO_LATIN_CONFUSABLE = str.maketrans(
    {value: key for key, value in _LATIN_TO_CYRILLIC_CONFUSABLE.items()}
)


class CharError(RuntimeError):
    """char 服务器返回了业务错误，如 TOKEN_REQUIRED / BAD_ACTION。"""


class _TokenRejectedError(CharError):
    """内部标记：当前账号的 token 被拒，供外层换号重试。"""


class NoDataError(CharError):
    """该 userid 没有公开数据（不存在、或从未上过场）。"""


class AmbiguousUserError(CharError):
    """Prefix search returned more than one exact normalized nickname."""


@dataclass(frozen=True)
class UserSearchResult:
    userid: int
    nickname: str


def _is_latin(char: str) -> bool:
    codepoint = ord(char)
    return (
        0x0041 <= codepoint <= 0x005A
        or 0x0061 <= codepoint <= 0x007A
        or 0x00C0 <= codepoint <= 0x024F
    )


def _is_cyrillic(char: str) -> bool:
    codepoint = ord(char)
    return (
        0x0400 <= codepoint <= 0x052F
        or 0x2DE0 <= codepoint <= 0x2DFF
        or 0xA640 <= codepoint <= 0xA69F
    )


def nickname_query_candidates(nickname: str) -> tuple[str, ...]:
    """Return conservative exact-query variants based on the main script.

    OCR cannot distinguish a few visually identical Latin/Cyrillic letters.
    Cyrillic-dominant names prefer a Cyrillic candidate; Latin-dominant names
    prefer a Latin candidate. Japanese kana and simplified/traditional Han
    characters are never rewritten.
    """

    normalized = normalize_nickname(nickname)
    latin_count = sum(_is_latin(char) for char in normalized)
    cyrillic_count = sum(_is_cyrillic(char) for char in normalized)
    if not latin_count or not cyrillic_count:
        return (normalized,)

    candidates: list[str] = []
    if cyrillic_count > latin_count:
        candidates.append(
            normalized.translate(_LATIN_TO_CYRILLIC_CONFUSABLE)
        )
    else:
        candidates.append(
            normalized.translate(_CYRILLIC_TO_LATIN_CONFUSABLE)
        )
    candidates.append(normalized)
    return tuple(dict.fromkeys(candidates))


class CharClient:
    """从号池借 token 调 char 服务器。"""

    def __init__(
        self,
        pool: AccountPool,
        *,
        timeout: int = 30,
        host_retries: int = 3,
        session: requests.Session | None = None,
    ) -> None:
        self.pool = pool
        self.timeout = timeout
        self.host_retries = host_retries
        self.session = session or requests.Session()

    # ------------------------------------------------------------------ 底层

    def _call(self, action: str, extra_headers: dict[str, str]) -> bytes:
        """带号池轮换和换主机重试的一次调用。"""
        last_error: Exception | None = None

        for attempt in range(self.host_retries):
            host = random.choice(CHAR_HOSTS)
            business_error: str | None = None
            try:
                with self.pool.acquire() as (account, token):
                    headers = {
                        "token": token.token,
                        "action": action,
                        "User-Agent": "wt",
                        "uidHint": str(token.uid_hint),
                        **extra_headers,
                    }
                    try:
                        resp = self.session.post(
                            host, headers=headers, timeout=self.timeout
                        )
                        if resp.status_code in (401, 403):
                            raise _TokenRejectedError(
                                f"{action}: HTTP {resp.status_code}"
                            )
                        resp.raise_for_status()
                    except requests.RequestException as exc:
                        logger.warning(
                            "第 %d 次尝试失败（账号 %s / %s）：%s",
                            attempt + 1, account.label, host.split("//")[1][:18], exc,
                        )
                        last_error = exc
                        continue

                    raw = resp.content
                    err = is_error(raw)
                    if err is None:
                        return raw

                    # TOKEN_REQUIRED 说明这个号的 token 废了 —— 抛给号池记账清掉 token，
                    # 外层捕获后换下一个号继续重试。
                    if "TOKEN" in err:
                        raise _TokenRejectedError(f"{action}: {err}")
                    # 其余业务错误与当前账号健康度无关，不惩罚账号，退块后直接上抛。
                    business_error = err
            except _TokenRejectedError as exc:
                logger.warning(
                    "第 %d 次尝试 token 被拒（%s），换号重试",
                    attempt + 1, exc,
                )
                last_error = CharError(str(exc))
                continue

            if business_error is not None:
                raise CharError(f"{action}: {business_error}")

        raise CharError(f"{action} 连续 {self.host_retries} 次失败: {last_error}")

    # ------------------------------------------------------------------ 对外

    def fetch_userstat_raw(self, userid: int | str) -> bytes:
        """拿某玩家的公开战绩原始字节。"""
        raw = self._call(ACTION_USERSTAT, {"userid": str(userid)})
        if len(raw) < 4:
            raise NoDataError(f"userid={userid} 没有数据（响应仅 {len(raw)} 字节）")
        return raw

    def fetch_userstat(self, userid: int | str) -> Block:
        """拿某玩家的公开战绩并解析成块树。"""
        return parse(self.fetch_userstat_raw(userid))

    def search_by_nick(self, prefix: str, limit: int = 20) -> list[dict]:
        """按昵称前缀搜玩家。

        走 contact-proxy 而不是 char 服务器，且这个 action 带 `_json` 后缀，
        直接返回 JSON，不用解 BLK。响应形如 {"12345678": "ExamplePilot", ...}。

        注意是**前缀**匹配，不是模糊包含 —— 搜 "LION" 找不到 "ExamplePilot"。
        """
        prefix = prefix.strip()
        if not prefix:
            return []

        payload = {
            "ignoreCase": True,
            "maxCount": max(1, min(limit, 50)),
            "nick": prefix,
            # 1067 = 战争雷霆。不传会搜到 Gaijin 其他游戏的账号。
            "specificAppId": 1067,
        }

        with self.pool.acquire() as (account, token):
            headers = {
                "token": token.token,
                "action": ACTION_SEARCH,
                "User-Agent": "wt",
                "uidHint": str(token.uid_hint),
            }
            try:
                resp = self.session.post(
                    CONTACT_URL, headers=headers, json=payload, timeout=self.timeout
                )
                resp.raise_for_status()
                data = resp.json()
            except requests.RequestException as exc:
                raise CharError(f"昵称搜索失败（账号 {account.label}）：{exc}") from exc
            except ValueError as exc:
                raise CharError(f"昵称搜索返回了非 JSON：{resp.content[:120]!r}") from exc

        if isinstance(data, dict) and data.get("error"):
            raise CharError(f"昵称搜索被拒：{data['error']}")

        # 正常响应是 {userid: nick}；异常时可能是 {"result": {...}}
        entries = data.get("result", data) if isinstance(data, dict) else {}
        out = []
        for userid, nick in entries.items():
            if str(userid).isdigit():
                out.append({"userid": int(userid),
                            "nick": nick if isinstance(nick, str) else str(nick)})
        # 前缀命中通常等长，按昵称排序比按 id 排更符合直觉
        out.sort(key=lambda x: x["nick"].lower())
        return out

    def search_users_by_prefix(
        self, nickname: str, *, max_count: int = 20
    ) -> list[UserSearchResult]:
        """Resolve public nicknames through Gaijin's contact proxy.

        This is a prefix endpoint.  Callers must still perform an exact
        normalized match before assigning a userid.
        """

        nickname = normalize_nickname(nickname)
        if not 1 <= len(nickname) <= 64:
            raise ValueError("nickname must contain 1 to 64 characters")
        if not 1 <= max_count <= 20:
            raise ValueError("max_count must be between 1 and 20")

        last_error: Exception | None = None
        for attempt in range(self.host_retries):
            with self.pool.acquire() as (account, token):
                headers = {
                    "token": token.token,
                    "action": ACTION_SEARCH,
                    "User-Agent": "wt",
                }
                body = {
                    "maxCount": max_count,
                    "ignoreCase": True,
                    "specificAppId": WAR_THUNDER_APP_ID,
                    "nick": nickname,
                }
                host = random.choice(CONTACT_HOSTS)
                try:
                    response = self.session.post(
                        host,
                        headers=headers,
                        json=body,
                        timeout=self.timeout,
                    )
                    response.raise_for_status()
                    payload = response.json()
                except (requests.RequestException, ValueError) as exc:
                    logger.warning(
                        "昵称搜索第 %d 次失败（账号 %s）：%s",
                        attempt + 1,
                        account.label,
                        exc,
                    )
                    last_error = exc
                    continue

                if not isinstance(payload, dict):
                    raise CharError("昵称搜索返回了非对象 JSON")
                wrapped = payload.get("result")
                if isinstance(wrapped, dict) and wrapped.get("success") is False:
                    raise CharError(
                        f"昵称搜索失败: {wrapped.get('error') or 'unknown error'}"
                    )

                results: list[UserSearchResult] = []
                for raw_userid, raw_nickname in payload.items():
                    if (
                        isinstance(raw_userid, str)
                        and raw_userid.isdecimal()
                        and int(raw_userid) > 0
                        and isinstance(raw_nickname, str)
                    ):
                        results.append(
                            UserSearchResult(int(raw_userid), raw_nickname)
                        )
                results.sort(key=lambda item: item.userid)
                return results

        raise CharError(f"昵称搜索连续 {self.host_retries} 次失败: {last_error}")

    def find_exact_user(self, nickname: str) -> UserSearchResult | None:
        matches: dict[int, UserSearchResult] = {}
        for candidate in nickname_query_candidates(nickname):
            target = nickname_key(candidate)
            exact = [
                item
                for item in self.search_users_by_prefix(candidate)
                if nickname_key(item.nickname) == target
            ]
            unique = {item.userid: item for item in exact}
            if len(unique) > 1:
                raise AmbiguousUserError(
                    f"nickname={candidate!r} matched multiple userids"
                )
            matches.update(unique)
        if len(matches) > 1:
            raise AmbiguousUserError(
                f"nickname={nickname!r} matched multiple exact-script variants"
            )
        return next(iter(matches.values())) if matches else None

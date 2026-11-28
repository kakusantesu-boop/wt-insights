from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from app.gaijin.client import (
    ACTION_SEARCH,
    AmbiguousUserError,
    CharClient,
    CharError,
    nickname_query_candidates,
)


class FakePool:
    @contextmanager
    def acquire(self):
        yield (
            SimpleNamespace(label="test-account"),
            SimpleNamespace(token="test-token"),
        )


class FakeResponse:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse(self.payload)


class NicknameSession:
    def __init__(self, payloads):
        self.payloads = payloads
        self.calls = []

    def post(self, url, **kwargs):
        nickname = kwargs["json"]["nick"]
        self.calls.append((url, kwargs))
        return FakeResponse(self.payloads.get(nickname, {}))


def test_contact_search_wire_contract_and_response_parser() -> None:
    session = FakeSession({"456": "Other", "123": "ExactName", "bad": 7})
    client = CharClient(FakePool(), session=session)
    results = client.search_users_by_prefix("Exact", max_count=10)

    assert [(item.userid, item.nickname) for item in results] == [
        (123, "ExactName"),
        (456, "Other"),
    ]
    url, call = session.calls[0]
    assert url.endswith(".gaijin.net/json")
    assert call["headers"] == {
        "token": "test-token",
        "action": ACTION_SEARCH,
        "User-Agent": "wt",
    }
    assert call["json"] == {
        "maxCount": 10,
        "ignoreCase": True,
        "specificAppId": 1067,
        "nick": "Exact",
    }
    assert "uidHint" not in call["headers"]


def test_exact_match_is_normalized_and_never_takes_first_prefix_result() -> None:
    session = FakeSession({"10": "ÉclairExtra", "20": "E\u0301clair"})
    client = CharClient(FakePool(), session=session)
    match = client.find_exact_user("éCLAIR")
    assert match is not None
    assert match.userid == 20

    client = CharClient(FakePool(), session=FakeSession({"10": "ÉclairExtra"}))
    assert client.find_exact_user("éclair") is None

    client = CharClient(
        FakePool(), session=FakeSession({"10": "Éclair", "20": "E\u0301clair"})
    )
    with pytest.raises(AmbiguousUserError):
        client.find_exact_user("éclair")


def test_contact_wrapped_error_is_rejected() -> None:
    client = CharClient(
        FakePool(),
        session=FakeSession(
            {
                "result": {
                    "success": False,
                    "error": "AUTH_ERROR",
                    "errorDetails": None,
                }
            }
        ),
    )
    with pytest.raises(CharError, match="AUTH_ERROR"):
        client.search_users_by_prefix("Player")


def test_cyrillic_dominant_name_prefers_cyrillic_candidate() -> None:
    latin_a = "ТЕСТОВAЯПТИЦА#1"
    cyrillic_a = "ТЕСТОВАЯПТИЦА#1"
    assert nickname_query_candidates(latin_a) == (cyrillic_a, latin_a)

    fallback_session = NicknameSession(
        {cyrillic_a: {"202": cyrillic_a}}
    )
    match = CharClient(FakePool(), session=fallback_session).find_exact_user(
        latin_a
    )
    assert match is not None
    assert match.userid == 202
    assert [call[1]["json"]["nick"] for call in fallback_session.calls] == [
        cyrillic_a,
        latin_a,
    ]


def test_latin_dominant_name_prefers_latin_but_cross_variant_hits_are_ambiguous() -> None:
    mixed = "Plаyer"
    latin = "Player"
    assert nickname_query_candidates(mixed)[0] == latin

    session = NicknameSession(
        {
            latin: {"101": latin},
            mixed: {"202": mixed},
        }
    )
    with pytest.raises(AmbiguousUserError, match="script variants"):
        CharClient(FakePool(), session=session).find_exact_user(mixed)


@pytest.mark.parametrize(
    "nickname",
    [
        "プレイヤーA",
        "玩家简体",
        "玩家繁體",
    ],
)
def test_kana_simplified_and_traditional_names_are_not_rewritten(
    nickname: str,
) -> None:
    assert nickname_query_candidates(nickname) == (nickname,)


def test_char_call_rotates_account_on_token_required_and_preserves_healthy_on_business_error() -> None:
    from datetime import datetime, timedelta, timezone
    from app.accounts.login import Token
    from app.accounts.pool import Account, AccountPool, PoolConfig

    class RawResponse:
        def __init__(self, content: bytes, status_code: int = 200) -> None:
            self.content = content
            self.status_code = status_code

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                import requests
                raise requests.HTTPError(f"HTTP {self.status_code}")

    class SequenceSession:
        def __init__(self, responses: list[RawResponse]) -> None:
            self.responses = list(responses)
            self.tokens: list[str] = []

        def post(self, _url: str, **kwargs):
            self.tokens.append(kwargs["headers"]["token"])
            return self.responses.pop(0)

    def make_token(label: str) -> Token:
        return Token(
            token=f"tok-{label}",
            uid_hint=1,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )

    pool = AccountPool(
        accounts=[
            Account(label="a", email="a@x", password="p", token=make_token("a")),
            Account(label="b", email="b@x", password="p", token=make_token("b")),
        ],
        config=PoolConfig(per_account_interval=0.0, global_interval=0.0),
        login_fn=lambda email, _pw: make_token(email.split("@")[0] + "-new"),
    )
    session = SequenceSession(
        [
            RawResponse(b"!ERROR:TOKEN_REQUIRED"),
            RawResponse(b"\x01ok-payload"),
        ]
    )
    client = CharClient(pool, host_retries=3, session=session)
    assert client.fetch_userstat_raw(12345) == b"\x01ok-payload"
    assert session.tokens == ["tok-a", "tok-b"]
    assert pool.accounts[0].consecutive_failures == 1
    assert pool.accounts[0].token is None
    assert pool.accounts[1].consecutive_failures == 0

    # 非 TOKEN 业务错误不应惩罚健康账号，也不应盲目重试
    biz_session = SequenceSession([RawResponse(b"!ERROR:BAD_ACTION")])
    biz_client = CharClient(pool, host_retries=3, session=biz_session)
    with pytest.raises(CharError, match="BAD_ACTION"):
        biz_client.fetch_userstat_raw(12345)
    assert len(biz_session.tokens) == 1
    assert pool.accounts[1].consecutive_failures == 0

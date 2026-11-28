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

"""畸形输入要得到 4xx 或正常页面，不能变成 500。

回归场景：
- ``str.isdigit()`` 放行 '²' 这类上标数字，``int()`` 解析不了 → /compare?a=² 500；
- 超过 2**63-1 的 userid 绑定成 SQLite 参数时 OverflowError →
  /p/<超大数>、/api/players/<超大数> 及 /history 500。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import app.db as db_module
from app.db import MAX_DB_INT, connect, init_schema, parse_userid
from app.live.schemas import RosterPlayer, RosterRequest

HUGE = str(MAX_DB_INT + 1)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("123", 123),
        (" 42 ", 42),
        ("0042", 42),
        (str(MAX_DB_INT), MAX_DB_INT),
        ("0" * 40 + "7", 7),
        ("0", None),
        ("", None),
        ("-5", None),
        ("+5", None),
        ("1e3", None),
        ("²", None),               # 上标 2：isdigit() 为真，int() 却会抛错
        ("١٢٣", None),   # 阿拉伯-印度数字：只认 ASCII
        (HUGE, None),
        ("9" * 5000, None),             # 不能撞上 Python 的 int 转换位数上限
    ],
)
def test_parse_userid(text, expected) -> None:
    assert parse_userid(text) == expected


@pytest.fixture
def client(tmp_path, monkeypatch) -> TestClient:
    path = tmp_path / "bounds.sqlite3"
    conn = connect(path)
    init_schema(conn)
    conn.close()
    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", str(path))
    from app.api.main import app

    return TestClient(app)          # 不进 with：不触发 lifespan，后台线程不会启动


@pytest.mark.parametrize(
    "url",
    [
        f"/p/{HUGE}",
        "/p/0",
        f"/api/players/{HUGE}",
        f"/api/players/{HUGE}/history",
        f"/leaderboard?min_spawns={HUGE}",
        "/leaderboard?min_spawns=-1",
    ],
)
def test_out_of_range_numbers_are_rejected_not_crashing(client, url) -> None:
    assert client.get(url).status_code == 422


def test_compare_with_non_ascii_digits_shows_the_form_error(client) -> None:
    res = client.get("/compare", params={"a": "²", "b": "1"})
    assert res.status_code == 200
    assert "两边都要填 userid" in res.text


def test_search_redirects_only_for_valid_userids(client) -> None:
    res = client.get("/search", params={"q": "0042"}, follow_redirects=False)
    assert (res.status_code, res.headers["location"]) == (303, "/p/42")
    for term in ("²", HUGE):
        res = client.get("/search", params={"q": term}, follow_redirects=False)
        assert res.status_code == 200, term       # 当成昵称搜索，不再 500


def test_revoking_an_out_of_range_device_token_id_is_rejected(client) -> None:
    assert client.post(f"/account/device/{HUGE}/revoke").status_code == 422


def test_live_roster_numbers_are_bounded() -> None:
    with pytest.raises(ValidationError):
        RosterPlayer(row=0, raw_name="pilot", userid=MAX_DB_INT + 1)
    with pytest.raises(ValidationError):
        RosterRequest(revision=MAX_DB_INT + 1, teams={"friendly": [], "enemy": []})
    assert RosterPlayer(row=0, raw_name="pilot", userid=MAX_DB_INT).userid == MAX_DB_INT

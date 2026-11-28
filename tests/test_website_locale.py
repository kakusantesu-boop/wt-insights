from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import auth, db
from app.api.main import app
from app.catalog import apply
from app.ingest.store import Store
from app.live.service import create_session
from tests.fictional_wt import sample_stats


@pytest.mark.parametrize(
    "locale, search, vehicle",
    [
        ("zh-CN", "逐车战绩查询", "虚构载具"),
        ("en", "Player and vehicle statistics", "Example Vehicle"),
        ("ru", "Статистика игроков и техники", "Учебная машина"),
    ],
)
def test_language_selection_applies_to_navigation_and_vehicle_names(tmp_path, monkeypatch,
                                                                  locale, search, vehicle):
    monkeypatch.setattr(db, "DEFAULT_DB_PATH", str(tmp_path / "locale.sqlite3"))
    with db.session() as conn:
        db.init_schema(conn)
        Store(conn).save(sample_stats())
        apply(conn, {"il_demo": {
            "zh": "虚构载具", "en": "Example Vehicle", "ru": "Учебная машина",
            "type": "aircraft", "type_zh": "空中", "cls": "type_fighter", "cls_zh": "战斗机",
            "country": "country_ussr", "country_zh": "苏联", "tree": "country_ussr",
            "rank": 2, "br_historical": 3.0, "er_historical": 6,
        }})
        player = conn.execute("SELECT id FROM user WHERE nickname = 'ExamplePilotAlpha'").fetchone()[0]

    client = TestClient(app)
    start = client.get("/", params={"lang": locale})
    assert start.status_code == 200
    assert start.headers["content-language"] == locale
    assert start.cookies["wt_lang"] == locale
    assert f'<html lang="{locale}">' in start.text
    assert search in start.text

    profile = client.get(f"/p/{player}", headers={"accept-language": "en"})
    ranking = client.get("/leaderboard?min_spawns=0")
    assert profile.status_code == ranking.status_code == 200
    assert profile.headers["content-language"] == locale
    assert profile.text.count(vehicle) >= 2
    assert vehicle in ranking.text


def test_russian_browser_preference_applies_to_authenticated_match_and_login_error(tmp_path,
                                                                              monkeypatch):
    monkeypatch.setattr(db, "DEFAULT_DB_PATH", str(tmp_path / "live-locale.sqlite3"))
    with db.session() as conn:
        db.init_schema(conn)
        user = auth.register(conn, "fixture-user", "fictional-password", auth.create_invite(conn))
        live, _ = create_session(conn, client_session_id="fictional-session",
                                 domain="ground", mode="historical", owner_user_id=user.id)

    client = TestClient(app, base_url="https://testserver",
                        headers={"accept-language": "en;q=0.5, ru-RU;q=0.9"})
    bad_login = client.post("/login", data={"username": "not-a-user", "password": "unused"})
    assert bad_login.status_code == 401
    assert "Неверное имя пользователя или пароль." in bad_login.text

    client.post("/login", data={"username": "fixture-user", "password": "fictional-password"})
    matches = client.get("/live")
    match = client.get(f"/live/{live['session_id']}")
    assert matches.status_code == match.status_code == 200
    assert "Наземные бои" in matches.text
    assert "ru" == match.headers["content-language"]
    assert "id=\"website-messages\"" in match.text

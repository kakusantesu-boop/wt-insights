"""回归测试：配额计费、开放重定向、反代根地址与 IP 头信任边界。"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from app import auth, catalog, db
from app.api import lookup as lookup_api
from app.api import main
from app.ingest.store import Store
from app.lookup.auth import reset_lookup_quota
from app.web import site
from companion.diagnostics import safe_viewer_url
from tests.fictional_wt import sample_stats


def _setup_user_app(tmp_path, monkeypatch, *, daily_quota: int = 5):
    db_path = tmp_path / "hardening.sqlite3"
    monkeypatch.setattr(db, "DEFAULT_DB_PATH", str(db_path))
    monkeypatch.setattr("app.web.accounts_routes.SECURE_COOKIES", False)
    conn = db.connect(db_path)
    db.init_schema(conn)
    catalog.ensure_columns(conn)
    try:
        user = auth.register(
            conn, "pilot_user", "correct-horse-battery", auth.create_invite(conn)
        )
        conn.execute(
            "UPDATE account_user SET daily_quota = ? WHERE id = ?",
            (daily_quota, user.id),
        )
    finally:
        conn.close()
    client = TestClient(main.app)
    res = client.post(
        "/login",
        data={"username": "pilot_user", "password": "correct-horse-battery"},
        follow_redirects=False,
    )
    assert res.status_code == 303
    return client, db_path, user


def test_cached_profile_and_backoff_do_not_consume_quota(tmp_path, monkeypatch) -> None:
    client, db_path, user = _setup_user_app(tmp_path, monkeypatch, daily_quota=5)
    alpha = sample_stats("alpha")
    bravo = sample_stats("bravo")
    conn = db.connect(db_path)
    try:
        Store(conn).save(alpha)
        db.mark_failure(conn, 999999, "NO_DATA")
    finally:
        conn.close()

    # 查看已缓存且新鲜的玩家不扣配额
    assert client.get(f"/p/{alpha.user.userid}").status_code == 200
    # 查看失败退避期的玩家也不扣配额
    assert client.get("/p/999999").status_code == 404

    conn = db.connect(db_path)
    try:
        assert auth.quota_state(conn, user)["used"] == 0
    finally:
        conn.close()

    # 真正触发上游抓取时才扣 1 次；紧接着再看缓存不再扣
    fetches: list[int] = []

    class FakeClient:
        def fetch_userstat(self, userid: int):
            fetches.append(userid)
            return SimpleNamespace(userid=userid)

    monkeypatch.setattr(site, "get_client", lambda: FakeClient())
    monkeypatch.setattr(site, "extract", lambda _root: bravo)

    assert client.get(f"/p/{bravo.user.userid}").status_code == 200
    assert client.get(f"/p/{bravo.user.userid}").status_code == 200
    assert fetches == [bravo.user.userid]

    conn = db.connect(db_path)
    try:
        assert auth.quota_state(conn, user)["used"] == 1
    finally:
        conn.close()


def test_compare_and_player_json_refresh_meter_quota_correctly(tmp_path, monkeypatch) -> None:
    client, db_path, user = _setup_user_app(tmp_path, monkeypatch, daily_quota=5)
    alpha = sample_stats("alpha")
    bravo = sample_stats("bravo")
    charlie = sample_stats("charlie")
    by_id = {
        alpha.user.userid: alpha,
        bravo.user.userid: bravo,
        charlie.user.userid: charlie,
    }
    fetches: list[int] = []

    class FakeClient:
        def fetch_userstat(self, userid: int):
            fetches.append(userid)
            return by_id[userid]

    monkeypatch.setattr(site, "get_client", lambda: FakeClient())
    monkeypatch.setattr(site, "extract", lambda root: root)

    # /compare 抓取两名未入库玩家应扣 2 次；再次访问命中缓存扣 0 次
    res = client.get(f"/compare?a={alpha.user.userid}&b={bravo.user.userid}")
    assert res.status_code == 200
    assert client.get(f"/compare?a={alpha.user.userid}&b={bravo.user.userid}").status_code == 200
    assert fetches == [alpha.user.userid, bravo.user.userid]

    # /api/players/{userid} 默认不刷上游；匿名 refresh=true 被拦截；已登录 refresh=true 可抓取并计 1 次
    anon = TestClient(main.app)
    assert anon.get(f"/api/players/{alpha.user.userid}").status_code == 200
    assert "fetch_blocked" not in anon.get(f"/api/players/{alpha.user.userid}").json()["freshness"]
    assert anon.get(f"/api/players/{charlie.user.userid}?refresh=true").status_code == 404
    assert fetches == [alpha.user.userid, bravo.user.userid]

    refreshed = client.get(f"/api/players/{charlie.user.userid}?refresh=true")
    assert refreshed.status_code == 200
    assert refreshed.json()["freshness"]["fetched"] is True
    assert fetches == [alpha.user.userid, bravo.user.userid, charlie.user.userid]

    conn = db.connect(db_path)
    try:
        assert auth.quota_state(conn, user)["used"] == 3
    finally:
        conn.close()


def test_login_get_and_post_block_open_redirects(tmp_path, monkeypatch) -> None:
    client, _db_path, _user = _setup_user_app(tmp_path, monkeypatch)

    for unsafe in ("https://evil.example/phish", "//evil.example", "/\\evil.example"):
        resp = client.get(
            "/login", params={"next": unsafe}, follow_redirects=False
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/"

    valid = client.get(
        "/login", params={"next": "/live/m_valid12345"}, follow_redirects=False
    )
    assert valid.status_code == 303
    assert valid.headers["location"] == "/live/m_valid12345"

    fresh = TestClient(main.app)
    post_resp = fresh.post(
        "/login",
        data={
            "username": "pilot_user",
            "password": "correct-horse-battery",
            "next": "/\\evil.example",
        },
        follow_redirects=False,
    )
    assert post_resp.status_code == 303
    assert post_resp.headers["location"] == "/"


def test_public_base_url_overrides_viewer_poll_and_locale_cookie_security(
    tmp_path, monkeypatch
) -> None:
    client, db_path, user = _setup_user_app(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    try:
        device_token = auth.issue_device_token(conn, user, "pc")
    finally:
        conn.close()

    monkeypatch.setenv("WT_PUBLIC_BASE_URL", "https://stats.example.com/")
    monkeypatch.setenv("WT_LOOKUP_API_KEYS", "lookup-key-1")
    monkeypatch.setattr(lookup_api, "queue_lookup_job", lambda _job_id: True)
    reset_lookup_quota()

    # 即使后端通过内部 HTTP 收到请求，返回的 viewer_url 也与 Companion 期望的 HTTPS 同源
    live_resp = client.post(
        "/api/v1/live/sessions",
        headers={"Authorization": f"Bearer {device_token}"},
        json={
            "client_session_id": "proxy-test-session",
            "battle": {"domain": "ground", "mode": "historical"},
        },
    )
    assert live_resp.status_code == 201
    viewer_url = live_resp.json()["viewer_url"]
    assert viewer_url.startswith("https://stats.example.com/live/m_")
    assert safe_viewer_url(viewer_url, "https://stats.example.com") == viewer_url

    lookup_resp = client.post(
        "/api/v1/lookup/jobs",
        headers={"Authorization": "Bearer lookup-key-1"},
        json={
            "client_request_id": "req-proxy-1",
            "scope": "tank_realistic",
            "entries": [{"entry_id": "e1", "nickname": "PilotOne"}],
        },
    )
    assert lookup_resp.status_code == 202
    assert lookup_resp.json()["poll_url"].startswith(
        "https://stats.example.com/api/v1/lookup/jobs/"
    )

    locale_resp = client.get("/?lang=en")
    set_cookie = locale_resp.headers.get("set-cookie", "")
    assert "wt_lang=en" in set_cookie
    assert "Secure" in set_cookie


def test_cf_connecting_ip_is_ignored_unless_explicitly_trusted(
    tmp_path, monkeypatch
) -> None:
    _client, db_path, _user = _setup_user_app(tmp_path, monkeypatch)
    monkeypatch.delenv("WT_TRUST_CF_IP", raising=False)

    c1 = TestClient(main.app)
    c1.post(
        "/login",
        data={"username": "pilot_user", "password": "correct-horse-battery"},
        headers={"CF-Connecting-IP": "203.0.113.99"},
        follow_redirects=False,
    )
    conn = db.connect(db_path)
    try:
        ips = [r["ip"] for r in conn.execute("SELECT ip FROM user_session")]
    finally:
        conn.close()
    assert "203.0.113.99" not in ips

    monkeypatch.setenv("WT_TRUST_CF_IP", "1")
    c2 = TestClient(main.app)
    c2.post(
        "/login",
        data={"username": "pilot_user", "password": "correct-horse-battery"},
        headers={"CF-Connecting-IP": "203.0.113.99"},
        follow_redirects=False,
    )
    conn = db.connect(db_path)
    try:
        ips = [r["ip"] for r in conn.execute("SELECT ip FROM user_session")]
    finally:
        conn.close()
    assert "203.0.113.99" in ips

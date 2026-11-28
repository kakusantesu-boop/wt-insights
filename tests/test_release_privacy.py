from __future__ import annotations

import re
from types import SimpleNamespace

from fastapi.testclient import TestClient
from requests import Response
from requests.exceptions import SSLError

from app import auth, db
from app.accounts import login as upstream
from app.api import main


def test_login_keeps_credentials_at_verified_host(monkeypatch):
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs["verify"], kwargs["allow_redirects"]))
        raise SSLError("simulated certificate error")

    monkeypatch.setattr(upstream.requests, "post", post)
    try:
        upstream.login("pilot@example.test", "local-fixture")
    except upstream.LoginError as error:
        assert "Gaijin" in str(error)
    else:
        raise AssertionError("Expected the failed TLS connection to abort sign-in")
    assert calls == [(upstream.LOGIN_URL, True, False)]


def test_login_does_not_report_upstream_response_body(monkeypatch):
    import pytest

    response = Response()
    response.status_code = 400
    response._content = b'{"message":"upstream-private-detail"}'
    monkeypatch.setattr(upstream.requests, "post", lambda *args, **kwargs: response)
    with pytest.raises(upstream.LoginError) as raised:
        upstream.login("pilot@example.test", "local-fixture")
    assert "HTTP 400" in str(raised.value)
    assert "upstream-private-detail" not in str(raised.value)


def test_pool_status_requires_admin_session(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DEFAULT_DB_PATH", str(tmp_path / "status.sqlite3"))
    monkeypatch.setenv("WT_ADMIN_USER", "release-admin")
    monkeypatch.setenv("WT_ADMIN_PASSWORD", "release-fixture-password")
    monkeypatch.setattr(main, "get_client", lambda: SimpleNamespace(
        pool=SimpleNamespace(status=lambda: [{"label": "fixture"}]),
    ))
    conn = db.connect()
    db.init_schema(conn)
    try:
        auth.ensure_admin(conn)
        auth.register(conn, "release-user", "release-fixture-password", auth.create_invite(conn))
    finally:
        conn.close()

    client = TestClient(main.app, base_url="https://testserver")
    assert client.get("/api/pool").status_code == 401
    client.post("/login", data={"username": "release-user", "password": "release-fixture-password"})
    assert client.get("/api/pool").status_code == 403
    client.post("/login", data={"username": "release-admin", "password": "release-fixture-password"})
    assert client.get("/api/pool").json() == [{"label": "fixture"}]


def test_device_token_issue_keeps_token_out_of_urls(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DEFAULT_DB_PATH", str(tmp_path / "device.sqlite3"))
    monkeypatch.setenv("WT_ADMIN_USER", "release-admin")
    monkeypatch.setenv("WT_ADMIN_PASSWORD", "release-fixture-password")
    conn = db.connect()
    db.init_schema(conn)
    try:
        auth.ensure_admin(conn)
    finally:
        conn.close()

    client = TestClient(main.app, base_url="https://testserver")
    client.post("/login", data={"username": "release-admin", "password": "release-fixture-password"})
    response = client.post("/account/device", data={"label": "Test device"})
    assert response.status_code == 200
    assert "location" not in response.headers
    assert "no-store" in response.headers["cache-control"]
    token = re.search(r"wtd_[A-Za-z0-9_-]{20,}", response.text)
    assert token is not None
    account = client.get("/account")
    assert token.group() not in account.text

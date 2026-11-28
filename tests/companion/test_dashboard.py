from __future__ import annotations

import re

import pytest
import requests

from companion.dashboard import COOKIE_NAME, LocalDashboardServer


def test_loopback_dashboard_exchanges_one_time_token_for_safe_cookie() -> None:
    opened: list[str] = []
    saved: list[dict] = []

    def settings_snapshot():
        return {
            "values": {
                "resolution": "auto",
                "ui_scale": "auto",
                "monitor": "auto",
                "scoreboard_key": "tab",
            },
            "restart_required": bool(saved),
            "applies": "next_start",
        }

    def save_settings(value):
        saved.append(value)
        return settings_snapshot()

    dashboard = LocalDashboardServer(
        lambda: {
            "schema": "wt-companion-diagnostics.v1",
            "telemetry": {"state": "active", "accessible": True},
            "roster": {"recognized": 7},
            "upload": {"state": "ok", "session_id": "m_abcdefghijk"},
            "companion": {"scoreboard_key": "Tab"},
        },
        remote_base_url="https://wt.example/untrusted/path",
        ports=(0,),
        browser_open=opened.append,
        access_token="one-time-secret",
        settings_provider=settings_snapshot,
        settings_updater=save_settings,
    )
    try:
        bootstrap = dashboard.start(open_browser=True)
        base = dashboard.base_url
        assert base is not None
        assert base.startswith("http://127.0.0.1:")
        assert bootstrap == f"{base}/bootstrap?token=one-time-secret"
        assert opened == [bootstrap]

        unauthenticated = requests.Session()
        root = unauthenticated.get(base + "/")
        assert root.status_code == 401
        assert root.headers["Cache-Control"] == "no-store"
        assert "Access-Control-Allow-Origin" not in root.headers

        bad = unauthenticated.get(
            base + "/bootstrap?token=wrong",
            allow_redirects=False,
        )
        assert bad.status_code == 403
        hostile_host = unauthenticated.get(
            base + "/",
            headers={"Host": "evil.example"},
        )
        assert hostile_host.status_code == 403

        session = requests.Session()
        exchange = session.get(opened[0], allow_redirects=False)
        assert exchange.status_code == 303
        assert exchange.headers["Location"] == "/"
        cookie = exchange.headers["Set-Cookie"]
        assert f"{COOKIE_NAME}=" in cookie
        assert "HttpOnly" in cookie
        assert "SameSite=Strict" in cookie

        replay = requests.Session().get(
            opened[0],
            allow_redirects=False,
        )
        assert replay.status_code == 403

        page = session.get(base + "/")
        assert page.status_code == 200
        assert 'data-diagnostics-endpoint="/api/diagnostics"' in page.text
        assert (
            'data-remote-base-url="https://wt.example"'
            in page.text
        )
        assert "当前 OCR 识别配置" in page.text
        assert "保存后重启 Companion 生效" in page.text
        assert 'id="local-settings-form"' in page.text
        assert 'data-settings-endpoint="/api/settings"' in page.text
        assert "one-time-secret" not in page.text
        # 降级成设置/诊断台后，对局数据只在服务端看：本页不能再有名单表、
        # 威胁列或 AI 简报的任何残留
        for gone in ("live-team", "threat-badge", "live-analysis", "data-sort"):
            assert gone not in page.text
        assert 'id="viewer-link"' in page.text
        assert all(
            target.startswith("/")
            for target in re.findall(
                r'(?:src|href)="([^"]+)"',
                page.text,
            )
        )
        assert "default-src 'self'" in page.headers[
            "Content-Security-Policy"
        ]
        assert "frame-ancestors 'none'" in page.headers[
            "Content-Security-Policy"
        ]
        assert page.headers["X-Frame-Options"] == "DENY"
        assert page.headers["X-Content-Type-Options"] == "nosniff"
        assert "Access-Control-Allow-Origin" not in page.headers

        diagnostics = session.get(base + "/api/diagnostics")
        assert diagnostics.status_code == 200
        assert diagnostics.json()["roster"]["recognized"] == 7
        assert diagnostics.headers["Cache-Control"] == "no-store"
        # 旧的对局快照端点必须真的消失，而不是留着没人用
        assert session.get(base + "/api/snapshot").status_code == 404

        settings = session.get(base + "/api/settings")
        assert settings.status_code == 200
        assert settings.json()["values"]["monitor"] == "auto"
        body = {
            "resolution": [2560, 1440],
            "ui_scale": 75,
            "monitor": 1,
            "scoreboard_key": "tab",
        }
        missing_origin = session.put(
            base + "/api/settings",
            json=body,
        )
        assert missing_origin.status_code == 403
        updated = session.put(
            base + "/api/settings",
            json=body,
            headers={"Origin": base},
        )
        assert updated.status_code == 200
        assert updated.json()["restart_required"] is True
        assert saved == [body]

        static = session.get(base + "/static/companion.js?v=ignored")
        assert static.status_code == 200
        assert static.headers["Content-Type"] in {
            "application/javascript",
            "text/javascript",
        }
        blocked_origin = session.get(
            base + "/api/diagnostics",
            headers={"Origin": "https://evil.example"},
        )
        assert blocked_origin.status_code == 403
    finally:
        dashboard.stop()


def test_dashboard_never_binds_non_loopback_and_rejects_insecure_vps() -> None:
    try:
        LocalDashboardServer(
            lambda: {},
            remote_base_url="http://wt.example",
            ports=(0,),
        )
    except ValueError as exc:
        assert "HTTPS" in str(exc)
    else:
        raise AssertionError("insecure non-loopback VPS URL was accepted")


def test_dashboard_localizes_html_and_remembers_explicit_language(monkeypatch) -> None:
    monkeypatch.delenv("WT_COMPANION_LANG", raising=False)
    dashboard = LocalDashboardServer(
        lambda: {},
        remote_base_url="https://wt.example",
        ports=(0,),
    )
    try:
        session = requests.Session()
        url = dashboard.start(open_browser=False)
        page = session.get(url, headers={"Accept-Language": "de, ru-RU;q=0.9, en;q=0.8"})
        assert page.headers["Content-Language"] == "ru"
        assert '<html lang="ru">' in page.text
        assert "Сбор данных и настройки" in page.text
        assert "Подключение к локальному Companion" in page.text

        base = dashboard.base_url
        english = session.get(f"{base}/?lang=en")
        assert english.headers["Content-Language"] == "en"
        assert 'aria-current="page">English' in english.text
        assert "Capture and settings" in english.text
        assert session.get(base).headers["Content-Language"] == "en"
        chinese = session.get(f"{base}/?lang=zh-CN")
        assert chinese.headers["Content-Language"] == "zh-CN"
        assert "采集与设置" in chinese.text
        assert session.get(f"{base}/?lang=unknown").headers["Content-Language"] == "zh-CN"
    finally:
        dashboard.stop()


@pytest.mark.parametrize("mode", ["disabled", "false", "exception"])
def test_dashboard_always_exposes_one_time_fallback(
    mode,
    caplog,
) -> None:
    def browser_open(_url):
        if mode == "exception":
            raise RuntimeError("no browser")
        return False

    dashboard = LocalDashboardServer(
        lambda: {},
        remote_base_url="https://wt.example",
        ports=(0,),
        browser_open=browser_open,
        access_token="fallback-secret",
    )
    try:
        bootstrap = dashboard.start(open_browser=mode != "disabled")
        assert bootstrap == dashboard.bootstrap_url
        assert bootstrap.endswith(
            "/bootstrap?token=fallback-secret"
        )
        assert bootstrap in caplog.text
        assert "一次性授权链接" in caplog.text
    finally:
        dashboard.stop()


def test_dashboard_refuses_nonstandard_nan_json() -> None:
    dashboard = LocalDashboardServer(
        lambda: {"bad": float("nan")},
        remote_base_url="https://wt.example",
        ports=(0,),
        access_token="nan-secret",
    )
    try:
        bootstrap = dashboard.start(open_browser=False)
        session = requests.Session()
        exchange = session.get(bootstrap, allow_redirects=False)
        assert exchange.status_code == 303
        base = dashboard.base_url
        assert base is not None
        response = session.get(base + "/api/diagnostics")
        assert response.status_code == 503
        assert response.json() == {"detail": "diagnostics unavailable"}
        assert "NaN" not in response.text
    finally:
        dashboard.stop()

from __future__ import annotations

import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.web.accounts_routes import router as accounts_router  # noqa: E402
from app.web.site import router  # noqa: E402
from app.web.i18n import _CLIENT_MESSAGES, translate  # noqa: E402


def _login_web(app, username, password):
    session = TestClient(app)
    session.post("/login", data={"username": username, "password": password})
    return session


def test_public_site_does_not_create_per_user_live_pages(
    tmp_path, monkeypatch
) -> None:
    """站点不给任意 id 凭空造页 —— 登录与否不该改变这个结论。"""
    monkeypatch.setattr("app.web.accounts_routes.SECURE_COOKIES", False)

    import app.db as db_module
    from app import auth as user_auth
    from app.db import connect, init_schema

    path = tmp_path / "web-404.sqlite3"
    conn = connect(path)
    init_schema(conn)
    user_auth.register(conn, "webuser1", "pw-webuser-12345",
                       user_auth.create_invite(conn))
    conn.close()
    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", str(path))

    app = FastAPI()
    app.include_router(accounts_router)
    app.include_router(router)
    client = _login_web(app, "webuser1", "pw-webuser-12345")
    response = client.get("/live/m_abcdefghijk")

    assert response.status_code == 404


def test_public_site_has_no_legacy_live_route(tmp_path, monkeypatch) -> None:
    """形状不合法 —— 登录与否同样不该改变这个结论。"""
    monkeypatch.setattr("app.web.accounts_routes.SECURE_COOKIES", False)

    import app.db as db_module
    from app import auth as user_auth
    from app.db import connect, init_schema

    path = tmp_path / "web-shape.sqlite3"
    conn = connect(path)
    init_schema(conn)
    user_auth.register(conn, "webuser2", "pw-webuser-12345",
                       user_auth.create_invite(conn))
    conn.close()
    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", str(path))

    app = FastAPI()
    app.include_router(accounts_router)
    app.include_router(router)
    client = _login_web(app, "webuser2", "pw-webuser-12345")
    assert client.get("/live/not-a-session").status_code == 404


def test_anonymous_live_page_redirects_to_login() -> None:
    app = FastAPI()
    app.include_router(router)
    response = TestClient(app).get("/live/m_abcdefghijk",
                                   follow_redirects=False)
    assert response.status_code == 303
    assert "/login?next=/live/m_abcdefghijk" in response.headers["location"]


def test_public_site_serves_the_page_for_an_existing_session(
    tmp_path, monkeypatch
) -> None:
    """会话存在才出页面 —— 上面两条 404 用例覆盖的是不存在/形状不合法。"""
    monkeypatch.setattr("app.web.accounts_routes.SECURE_COOKIES", False)

    import app.db as db_module
    from app import auth as user_auth
    from app.db import connect, init_schema
    from app.live import service

    path = tmp_path / "live.sqlite3"
    conn = connect(path)
    init_schema(conn)
    user = user_auth.register(conn, "webowner", "pw-webowner-12345",
                              user_auth.create_invite(conn))
    created, _ = service.create_session(
        conn,
        client_session_id="client-session-web-01",
        domain="ground",
        mode="historical",
        owner_user_id=user.id,
    )
    conn.close()
    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", str(path))

    app = FastAPI()
    app.include_router(accounts_router)
    app.include_router(router)
    client = _login_web(app, "webowner", "pw-webowner-12345")
    response = client.get(f"/live/{created['session_id']}")

    assert response.status_code == 200
    # 观战页不是本机控制台：不能带上 companion 专属的端点或本机分支
    assert 'data-session-id="' + created["session_id"] + '"' in response.text
    assert "data-settings-endpoint" not in response.text
    assert "data-local-dashboard" not in response.text


def test_live_script_distinguishes_writer_and_terminal_player_states() -> None:
    script = (
        Path(__file__).resolve().parents[1]
        / "app"
        / "web"
        / "static"
        / "live.js"
    ).read_text(encoding="utf-8")

    for key in (
        "uploadOffline", "uploadDelayed", "playerNotFound", "ambiguous", "failed",
        "refreshFailed", "noStats", "keyVehicles", "warning", "streamPolling",
    ):
        assert f"websiteText('{key}'" in script
        assert all(translate(locale, _CLIENT_MESSAGES[key]) != _CLIENT_MESSAGES[key]
                   for locale in ("en", "ru"))
    assert "window.open(row.dataset.detailUrl, '_blank', 'noopener,noreferrer')" in script
    assert "name.target = '_blank'" in script
    assert "name.rel = 'noopener noreferrer'" in script
    assert "row.tabIndex" not in script
    assert "new AbortController()" in script
    assert "generation !== snapshotGeneration || streamOnline" in script
    assert "cancelSnapshotRequest();" in script
    assert "aria-sort" in script


def test_live_dashboard_has_all_required_sort_metrics_and_responsive_styles() -> None:
    root = Path(__file__).resolve().parents[1]
    template = (root / "app" / "web" / "templates" / "live.html").read_text(
        encoding="utf-8"
    )
    stylesheet = (root / "app" / "web" / "static" / "live.css").read_text(
        encoding="utf-8"
    )

    for metric in ("threat_score", "winrate", "kd", "kr", "average_score"):
        assert f'data-sort="{metric}"' in template

    assert 'tabindex="0"' in template
    assert "@media (max-width: 1080px)" in stylesheet
    assert "@media (max-width: 480px)" in stylesheet
    assert "@media (prefers-reduced-motion: reduce)" in stylesheet
    assert ".live-player[data-detail-url]" in stylesheet


def test_dashboard_stylesheet_participates_in_the_asset_fingerprint() -> None:
    """本机控制台自带样式表，且要进它自己的资源指纹。

    面板降级成设置/诊断台后不再复用站点的 live.css —— 但「服务的每个静态文件
    都参与指纹」这条约束照旧，否则改了 CSS 浏览器还拿旧的。
    """

    dashboard_source = (
        Path(__file__).resolve().parents[1]
        / "companion"
        / "dashboard.py"
    ).read_text(encoding="utf-8")

    assert '"/static/companion.css"' in dashboard_source
    assert '"/static/live.css"' not in dashboard_source


def test_mission_and_spawn_labels_use_the_same_formula_contract() -> None:
    root = Path(__file__).resolve().parents[1]
    player_template = (
        root / "app" / "web" / "templates" / "player.html"
    ).read_text(encoding="utf-8")
    live_template = (
        root / "app" / "web" / "templates" / "live.html"
    ).read_text(encoding="utf-8")
    app_script = (
        root / "app" / "web" / "static" / "app.js"
    ).read_text(encoding="utf-8")

    assert 'data-kr="{{ cell.kr' in player_template
    assert "data-kps=" not in player_template
    assert "websiteText('heatWinrate')" in app_script
    assert "websiteText('heatKr')" in app_script
    assert "总胜场 ÷ 总任务数" in _CLIENT_MESSAGES["heatWinrate"]
    assert "格内总击杀 ÷ 总出击" in _CLIENT_MESSAGES["heatKr"]
    assert "战斗任务数，不是载具出击次数" in live_template


def test_narrow_screens_get_card_layout_not_a_wide_table() -> None:
    """窄屏把表格转成卡片，靠 live.js 早就写好的 data-label。"""
    stylesheet = (
        Path(__file__).resolve().parents[1]
        / "app" / "web" / "static" / "live.css"
    ).read_text(encoding="utf-8")

    assert "@media (max-width: 640px)" in stylesheet
    assert "attr(data-label)" in stylesheet
    # 面板降级后这些选择器已无对应 DOM，不该继续留在站点样式里
    for dead in ("live-local-settings", "live-settings-form",
                 "live-resolution-fields"):
        assert dead not in stylesheet

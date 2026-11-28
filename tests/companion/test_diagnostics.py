from __future__ import annotations

import pytest

from companion.diagnostics import (
    MAX_REASON_LENGTH,
    CompanionDiagnostics,
    safe_viewer_url,
)

SERVER = "https://wt.example.com"


class _Sample:
    def __init__(self, accessible: bool, signals=(), errors=None) -> None:
        self.accessible = accessible
        self.signals = signals
        self.errors = errors or {}


class _Roster:
    def __init__(self, friendly: int, enemy: int, revision: int = 3) -> None:
        self.teams = {
            "friendly": [{"row": i} for i in range(friendly)],
            "enemy": [{"row": i} for i in range(enemy)],
        }
        self.revision = revision


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "javascript:alert(1)",
        "https://evil.example/live/m_abcdefghijk",
        "http://wt.example.com/live/m_abcdefghijk",  # 降级到 http
        "https://wt.example.com/p/123",  # 不是对局页
        "https://wt.example.com/live/notasession",
        "https://wt.example.com/live/m_abc?next=//evil.example",
        "https://wt.example.com/live/m_abc#frag",
        "https://user:pw@wt.example.com/live/m_abc",
    ],
)
def test_only_a_same_origin_live_link_survives_validation(value) -> None:
    """按钮是从服务器返回值渲染的，不能因为响应被改写就把点击送去别处。"""

    assert safe_viewer_url(value, SERVER) is None


def test_the_configured_origin_live_link_is_accepted() -> None:
    url = f"{SERVER}/live/m_abcdefghijk"
    assert safe_viewer_url(url, SERVER) == url


def test_unsafe_viewer_url_still_records_the_session_id() -> None:
    """链接不可信不等于会话不存在 —— 诊断台该说「有会话但链接可疑」。"""

    diagnostics = CompanionDiagnostics(server_base_url=SERVER)
    diagnostics.note_session("m_abcdefghijk", "https://evil.example/live/m_x")

    upload = diagnostics.snapshot()["upload"]
    assert upload["session_id"] == "m_abcdefghijk"
    assert upload["viewer_url"] is None


def test_snapshot_tracks_telemetry_roster_and_upload_transitions() -> None:
    diagnostics = CompanionDiagnostics(server_base_url=SERVER)

    first = diagnostics.snapshot()
    assert first["telemetry"]["accessible"] is False
    assert first["roster"]["recognized"] == 0
    assert first["upload"]["state"] == "idle"

    diagnostics.note_telemetry(
        _Sample(False, errors={"state": "ConnectionError: refused"}),
        "offline",
    )
    offline = diagnostics.snapshot()["telemetry"]
    assert offline["accessible"] is False
    assert offline["last_ok_at"] is None
    assert "ConnectionError" in offline["last_error"]

    diagnostics.note_telemetry(_Sample(True, signals=("state_valid",)), "active")
    online = diagnostics.snapshot()["telemetry"]
    assert online == {
        "state": "active",
        "accessible": True,
        "signals": ["state_valid"],
        "last_ok_at": online["last_ok_at"],
        "last_error": None,
    }
    assert online["last_ok_at"] is not None

    diagnostics.note_roster(_Roster(friendly=8, enemy=7))
    roster = diagnostics.snapshot()["roster"]
    assert (roster["recognized"], roster["friendly"], roster["enemy"]) == (15, 8, 7)
    assert roster["revision"] == 3

    diagnostics.note_upload_retrying("roster: 503")
    assert diagnostics.snapshot()["upload"]["state"] == "retrying"
    diagnostics.note_upload_ok()
    recovered = diagnostics.snapshot()["upload"]
    assert recovered["state"] == "ok"
    assert recovered["last_error"] is None

    diagnostics.reset_roster()
    assert diagnostics.snapshot()["roster"]["recognized"] == 0


def test_reported_reasons_are_bounded() -> None:
    """诊断台是状态条，不是日志窗口；一条上游报错不能把整页撑爆。"""

    diagnostics = CompanionDiagnostics(server_base_url=SERVER)
    diagnostics.note_upload_failed("x" * 5000)

    assert len(diagnostics.snapshot()["upload"]["last_error"]) == MAX_REASON_LENGTH


def test_snapshot_does_not_alias_mutable_state() -> None:
    """快照会被 json 序列化，采集线程同时还在写 —— 不能共享同一个列表。"""

    diagnostics = CompanionDiagnostics(server_base_url=SERVER)
    diagnostics.note_telemetry(_Sample(True, signals=("state_valid",)), "active")
    diagnostics.set_companion_info(display_resolution=[2560, 1440])

    snapshot = diagnostics.snapshot()
    snapshot["telemetry"]["signals"].append("forged")
    snapshot["companion"]["display_resolution"].append(999)

    fresh = diagnostics.snapshot()
    assert fresh["telemetry"]["signals"] == ["state_valid"]
    assert fresh["companion"]["display_resolution"] == [2560, 1440]


def test_set_companion_info_ignores_unknown_keys() -> None:
    diagnostics = CompanionDiagnostics(server_base_url=SERVER)
    diagnostics.set_companion_info(scoreboard_key="F3", token="never-store-this")

    companion = diagnostics.snapshot()["companion"]
    assert companion["scoreboard_key"] == "F3"
    assert "token" not in companion

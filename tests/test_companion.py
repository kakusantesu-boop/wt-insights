from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from companion.api_client import CompanionApiClient, CompanionApiError
from companion.config import CompanionSettings
from companion.detector import BattleDetector, DetectorSettings
from companion.models import DetectionState, ProbeSample
from companion.roster import FileRosterProvider, canonical_roster
from companion.service import CompanionService, RemoteSessionWorker
from companion.state import LocalState
from companion.wt8111 import Wt8111Client


def sample(*signals: str, accessible: bool = True, map_ready: bool = False):
    return ProbeSample(
        accessible=accessible,
        signals=signals,
        auxiliary_signals=("map_ready",) if map_ready else (),
    )


def test_detector_requires_confirmations_and_map_is_only_auxiliary() -> None:
    detector = BattleDetector(DetectorSettings(start_confirmations=3))
    assert detector.feed(sample(map_ready=True), 0).state == DetectionState.IDLE
    assert detector.feed(sample("mission_running"), 1).state == DetectionState.CANDIDATE
    assert detector.feed(sample("state_valid"), 2).state == DetectionState.CANDIDATE
    update = detector.feed(sample("indicators_valid"), 3)
    assert update.state == DetectionState.ACTIVE
    assert update.started is True
    assert detector.feed(sample("state_valid"), 4).started is False


def test_detector_tolerates_respawn_and_uses_separate_offline_grace() -> None:
    detector = BattleDetector(
        DetectorSettings(
            start_confirmations=1,
            inactive_end_grace_seconds=10,
            offline_end_grace_seconds=20,
        )
    )
    assert detector.feed(sample("state_valid"), 0).started
    assert detector.feed(sample(), 1).state == DetectionState.ENDING
    assert detector.feed(sample("mission_running"), 9).state == DetectionState.ACTIVE
    assert detector.feed(sample(), 10).state == DetectionState.ENDING
    assert detector.feed(sample(), 19.9).ended is False
    update = detector.feed(sample(), 20)
    assert update.ended is True
    assert update.state == DetectionState.IDLE

    detector.resume_active()
    assert detector.feed(sample(accessible=False), 30).state == DetectionState.ENDING
    assert detector.feed(sample(accessible=False), 49.9).ended is False
    update = detector.feed(sample(accessible=False), 50)
    assert update.ended is True
    assert update.state == DetectionState.OFFLINE


def _write_roster(path: Path, *, mode: str = "historical") -> None:
    path.write_text(
        json.dumps(
            {
                "battle": {"domain": "ground", "mode": mode},
                "teams": {
                    "friendly": [
                        {
                            "row": 1,
                            "raw_name": " Ｔｅｓｔ ",
                            "confidence": 0.98765,
                            "userid": 123,
                        }
                    ],
                    "enemy": ["Enemy"],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_file_roster_is_validated_hashed_and_revisioned(tmp_path) -> None:
    path = tmp_path / "roster.json"
    _write_roster(path)
    provider = FileRosterProvider(path)
    first = provider.poll()
    assert first is not None
    assert first.revision == 1
    assert first.teams["friendly"][0]["raw_name"] == "Test"
    expected = hashlib.sha256(
        canonical_roster(first.teams).encode("utf-8")
    ).hexdigest()
    assert first.content_hash == expected
    assert provider.poll() is None

    # Battle context changes are meaningful even if both nickname lists do not.
    _write_roster(path, mode="arcade")
    second = provider.poll()
    assert second is not None
    assert second.revision == 2
    assert second.battle["mode"] == "arcade"

    provider.begin_battle(ignore_existing=True)
    assert provider.poll() is None
    _write_roster(path, mode="simulation")
    fresh_battle = provider.poll()
    assert fresh_battle is not None
    assert fresh_battle.revision == 1
    assert fresh_battle.battle["mode"] == "simulation"


class FakeResponse:
    def __init__(self, status: int, body: dict | None = None, text: str = "") -> None:
        self.status_code = status
        self._body = body or {}
        self.text = text
        self.headers: dict[str, str] = {}

    def json(self):
        return self._body


class FakeHttpSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.trust_env = True

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responses.pop(0)


def test_api_client_retries_server_error_and_never_retries_401() -> None:
    sleeps = []
    http = FakeHttpSession(
        [FakeResponse(500), FakeResponse(200, {"session_id": "m_ok"})]
    )
    client = CompanionApiClient(
        "https://wt.example",
        "secret",
        session=http,
        sleeper=sleeps.append,
    )
    assert client.create_session({"client_session_id": "client-001"}) == {
        "session_id": "m_ok"
    }
    assert len(http.calls) == 2
    assert sleeps == [1]
    assert http.calls[0][2]["headers"]["Authorization"] == "Bearer secret"

    unauthorized = FakeHttpSession([FakeResponse(401, text="no")])
    client = CompanionApiClient("https://wt.example", None, session=unauthorized)
    with pytest.raises(CompanionApiError) as raised:
        client.heartbeat("m_test")
    assert raised.value.status_code == 401
    assert len(unauthorized.calls) == 1

    unavailable = FakeHttpSession([FakeResponse(503)])
    client = CompanionApiClient(
        "https://wt.example", None, session=unavailable, max_attempts=1
    )
    with pytest.raises(CompanionApiError) as raised:
        client.heartbeat("m_test")
    assert raised.value.status_code == 503


class EndpointResponse(FakeResponse):
    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class EndpointSession:
    def __init__(self):
        self.trust_env = True

    def get(self, url, **kwargs):
        if url.endswith("mission.json"):
            return EndpointResponse(200, {"status": "running"})
        if url.endswith("/state"):
            return EndpointResponse(200, {"valid": False})
        if url.endswith("/indicators"):
            return EndpointResponse(200, {"valid": True})
        return EndpointResponse(200, {"map_generation": 4})


def test_8111_client_disables_proxy_and_classifies_signals() -> None:
    http = EndpointSession()
    client = Wt8111Client("http://127.0.0.1:8111", session=http)
    result = client.poll()
    assert http.trust_env is False
    assert result.accessible is True
    assert result.signals == ("mission_running", "indicators_valid")
    assert result.auxiliary_signals == ("map_ready",)
    with pytest.raises(ValueError):
        Wt8111Client("http://example.com:8111")


class FakeTelemetry:
    def __init__(self):
        self.samples = [
            sample("mission_running"),
            sample("state_valid"),
            sample(),
            sample(),
            sample(),
        ]

    def poll(self):
        return self.samples.pop(0)


class FakeProvider:
    def __init__(self):
        self.reset_count = 0
        self.sent = False

    def reset(self):
        self.reset_count += 1
        self.sent = False

    def begin_battle(
        self,
        *,
        revision=0,
        minimum_mtime=None,
        last_content_hash=None,
    ):
        self.reset()

    def poll(self):
        if self.sent:
            return None
        self.sent = True
        path_teams = {
            "friendly": [{"row": 0, "raw_name": "Player", "confidence": 1.0, "userid": None}],
            "enemy": [],
        }
        from companion.roster import RosterSnapshot, roster_hash

        return RosterSnapshot(
            revision=1,
            content_hash=roster_hash(path_teams),
            battle={"domain": "ground", "mode": "historical", "map_name": None},
            teams=path_teams,
            captured_at="2026-08-07T00:00:00Z",
        )


class FakeApi:
    base_url = "https://wt.example"

    def __init__(self):
        self.events = []

    def create_session(self, payload):
        self.events.append(("create", payload))
        return {
            "session_id": "m_abcdefghijk",
            "viewer_url": "https://wt.example/live/m_abcdefghijk",
        }

    def submit_roster(self, session_id, payload):
        self.events.append(("roster", session_id, payload))
        return {}

    def heartbeat(self, session_id):
        self.events.append(("heartbeat", session_id))
        return {}

    def end_session(self, session_id):
        self.events.append(("end", session_id))
        return {}


class FakeClock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


def test_remote_worker_retains_roster_until_transient_failure_recovers(
    tmp_path,
) -> None:
    class FlakyApi(FakeApi):
        def __init__(self):
            super().__init__()
            self.roster_attempts = 0

        def submit_roster(self, session_id, payload):
            self.roster_attempts += 1
            if self.roster_attempts == 1:
                raise CompanionApiError("temporary", status_code=503)
            return super().submit_roster(session_id, payload)

    api = FlakyApi()
    worker = RemoteSessionWorker(
        api,
        LocalState(tmp_path / "state"),
        retry_seconds=0.01,
    )
    worker.start()
    worker.submit_start(
        {
            "client_session_id": "retry-client-001",
            "battle": {"domain": "unknown", "mode": "unknown"},
        }
    )
    provider = FakeProvider()
    snapshot = provider.poll()
    assert snapshot is not None
    worker.submit_roster(snapshot)
    worker.commands.join()
    assert api.roster_attempts == 2
    assert [event[0] for event in api.events] == ["create", "roster"]
    assert LocalState(tmp_path / "state").load_session().roster_revision == 1
    worker.submit_end()
    worker.commands.join()
    worker.stop()


def test_rejected_roster_does_not_block_heartbeat_or_end(tmp_path) -> None:
    class RejectingRosterApi(FakeApi):
        def submit_roster(self, session_id, payload):
            self.events.append(("roster409", session_id))
            raise CompanionApiError("conflict", status_code=409)

    api = RejectingRosterApi()
    state = LocalState(tmp_path / "state")
    worker = RemoteSessionWorker(
        api, state, retry_seconds=0.01
    )
    worker.start()
    worker.submit_start(
        {
            "client_session_id": "conflict-client-001",
            "battle": {"domain": "unknown", "mode": "unknown"},
        }
    )
    snapshot = FakeProvider().poll()
    assert snapshot is not None
    worker.submit_roster(snapshot)
    worker.submit_heartbeat()
    worker.submit_end()
    worker.commands.join()
    worker.stop()
    assert [event[0] for event in api.events] == [
        "create",
        "roster409",
        "heartbeat",
        "end",
    ]
    assert state.load_session() is None


def test_a_404_means_the_session_is_gone_and_the_client_starts_over(
    tmp_path,
) -> None:
    """服务器说这局不存在，就不该再抱着它不放。

    保留期清理会删对局，账号/设备换绑也会让旧会话不再属于自己 —— 客户端
    必须能自己走出来，而不是等人删 state.json。
    """

    class GoneApi(FakeApi):
        def heartbeat(self, session_id):
            raise CompanionApiError("not found", status_code=404)

    state = LocalState(tmp_path / "state")
    worker = RemoteSessionWorker(GoneApi(), state, retry_seconds=0.01)
    worker.start()
    worker.submit_start(
        {
            "client_session_id": "gone-client-001",
            "battle": {"domain": "unknown", "mode": "unknown"},
        }
    )
    worker.commands.join()
    assert worker.stored is not None          # 先确实建起来了

    worker.submit_heartbeat()
    worker.commands.join()

    # 404 之后：本地会话被丢弃，磁盘上也不再留着
    assert worker.stored is None
    assert state.load_session() is None
    worker.stop()


def test_companion_runs_detection_and_remote_upload_on_separate_worker(tmp_path) -> None:
    clock = FakeClock()
    api = FakeApi()
    provider = FakeProvider()
    settings = CompanionSettings(
        server_base_url="https://wt.example",
        token_env="WT_TEST_UNUSED",
        wt8111_base_url="http://127.0.0.1:8111",
        roster_file=tmp_path / "roster.json",
        data_dir=tmp_path / "state",
        open_viewer=True,
        idle_interval_seconds=1,
        active_interval_seconds=1,
        request_timeout_seconds=0.1,
        heartbeat_interval_seconds=2,
        detector=DetectorSettings(
            start_confirmations=2,
            inactive_end_grace_seconds=2,
            offline_end_grace_seconds=3,
        ),
    )
    opened = []
    service = CompanionService(
        settings,
        telemetry=FakeTelemetry(),
        provider=provider,
        api=api,
        clock=clock,
        sleeper=clock.sleep,
        browser_open=opened.append,
    )
    service.run(max_polls=5)

    assert [event[0] for event in api.events] == [
        "create",
        "roster",
        "heartbeat",
        "end",
    ]
    # open_viewer 现在开的是本机控制台，不是对局面板：控制台常驻一个标签页，
    # 对局面板从上面的按钮进；否则每开一局就弹一个新标签。
    assert len(opened) == 1
    assert opened[0].startswith("http://127.0.0.1:")
    assert "/bootstrap?token=" in opened[0]
    assert not any(url.startswith("https://wt.example") for url in opened)
    assert not (settings.data_dir / "active_session.json").exists()

    # 控制台读的就是这份诊断：识别了几人、上报到哪一步，全在本机算出来
    diagnostics = service.diagnostics.snapshot()
    assert diagnostics["upload"]["state"] == "ok"
    assert diagnostics["upload"]["session_id"] is None  # 本局已 end
    assert diagnostics["telemetry"]["accessible"] is True
    assert diagnostics["companion"]["scoreboard_key"] == "Tab"

    create_payload = api.events[0][1]
    assert create_payload["battle"] == {"domain": "unknown", "mode": "unknown"}
    assert create_payload["detection"]["source"] == "localhost:8111"

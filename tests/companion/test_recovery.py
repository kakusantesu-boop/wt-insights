from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from companion.config import CompanionSettings
from companion.detector import DetectorSettings
from companion.models import DetectionState, ProbeSample
from companion.roster import FileRosterProvider
from companion.service import CompanionService, RemoteSessionWorker
from companion.state import LocalState, StoredSession


def _timestamp(delta: timedelta = timedelta()) -> str:
    return (
        (datetime.now(timezone.utc) + delta)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _stored(*, saved_at: str, revision: int = 0, roster_hash: str | None = None):
    return StoredSession(
        client_session_id="recovery-client-001",
        session_id="m_recovery001",
        viewer_url="https://wt.example/live/m_recovery001",
        saved_at=saved_at,
        roster_revision=revision,
        roster_hash=roster_hash,
    )


def _settings(root: Path, *, confirmations: int = 1) -> CompanionSettings:
    return CompanionSettings(
        server_base_url="https://wt.example",
        token_env="WT_TEST_UNUSED",
        wt8111_base_url="http://127.0.0.1:8111",
        roster_file=root / "roster.json",
        data_dir=root / "state",
        open_viewer=False,
        idle_interval_seconds=1,
        active_interval_seconds=1,
        request_timeout_seconds=0.1,
        heartbeat_interval_seconds=10,
        detector=DetectorSettings(
            start_confirmations=confirmations,
            inactive_end_grace_seconds=2,
            offline_end_grace_seconds=3,
        ),
    )


class RecordingApi:
    base_url = "https://wt.example"

    def __init__(self) -> None:
        self.events: list[tuple] = []

    def create_session(self, payload):
        self.events.append(("create", payload))
        return {
            "session_id": "m_recovery001",
            "viewer_url": "https://wt.example/live/m_recovery001",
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


class FixedClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def sleep(self, seconds: float) -> None:
        self.value += seconds


class Samples:
    def __init__(self, values: list[ProbeSample]) -> None:
        self.values = values

    def poll(self) -> ProbeSample:
        return self.values.pop(0)


def _positive() -> ProbeSample:
    return ProbeSample(accessible=True, signals=("mission_running",))


def _offline() -> ProbeSample:
    return ProbeSample(accessible=False)


class ScreenProviderSpy:
    requires_live_confirmation = True

    def __init__(self) -> None:
        self.begin_calls: list[dict] = []
        self.polls = 0
        self.resets = 0

    def begin_battle(self, **kwargs) -> None:
        self.begin_calls.append(kwargs)

    def poll(self):
        self.polls += 1
        return None

    def reset(self) -> None:
        self.resets += 1


def _write_roster(path: Path, enemy: str, *, modified_at: float) -> None:
    path.write_text(
        json.dumps(
            {
                "battle": {"domain": "ground", "mode": "historical"},
                "teams": {
                    "friendly": ["LocalPlayer"],
                    "enemy": [enemy],
                },
            }
        ),
        encoding="utf-8",
    )
    os.utime(path, (modified_at, modified_at))


def test_only_fresh_active_session_is_resumed(tmp_path: Path) -> None:
    stale_root = tmp_path / "stale"
    stale_state = LocalState(stale_root / "state")
    stale_state.save_session(_stored(saved_at=_timestamp(timedelta(seconds=-61))))
    stale_service = CompanionService(
        _settings(stale_root),
        telemetry=Samples([]),
        api=RecordingApi(),
    )
    assert stale_service.session_attached is False
    assert stale_service.detector.state == DetectionState.OFFLINE

    fresh_root = tmp_path / "fresh"
    fresh_state = LocalState(fresh_root / "state")
    fresh_state.save_session(_stored(saved_at=_timestamp(timedelta(seconds=-10))))
    fresh_service = CompanionService(
        _settings(fresh_root),
        telemetry=Samples([]),
        api=RecordingApi(),
    )
    assert fresh_service.session_attached is True
    assert fresh_service.detector.state == DetectionState.ACTIVE


def test_successful_heartbeat_refreshes_local_session_timestamp(
    tmp_path: Path, monkeypatch
) -> None:
    state = LocalState(tmp_path / "state")
    state.save_session(_stored(saved_at=_timestamp(timedelta(seconds=-10))))
    refreshed_at = _timestamp()
    monkeypatch.setattr("companion.service.utc_now", lambda: refreshed_at)
    worker = RemoteSessionWorker(RecordingApi(), state)

    worker._execute("heartbeat", None)

    recovered = state.load_session(max_age=timedelta(days=3650))
    assert recovered is not None
    assert recovered.saved_at == refreshed_at


def test_recovered_screen_provider_never_polls_while_8111_is_offline(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, confirmations=2)
    LocalState(settings.data_dir).save_session(
        _stored(saved_at=_timestamp(timedelta(seconds=-5)))
    )
    provider = ScreenProviderSpy()
    clock = FixedClock()
    service = CompanionService(
        settings,
        telemetry=Samples([_offline()]),
        provider=provider,
        api=RecordingApi(),
        clock=clock,
        sleeper=clock.sleep,
    )

    service.run(max_polls=1)

    assert len(provider.begin_calls) == 1
    assert provider.polls == 0


def test_recovered_screen_provider_requires_consecutive_positive_probes(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, confirmations=2)
    LocalState(settings.data_dir).save_session(
        _stored(saved_at=_timestamp(timedelta(seconds=-5)))
    )
    provider = ScreenProviderSpy()
    clock = FixedClock()
    service = CompanionService(
        settings,
        telemetry=Samples([_positive(), _offline(), _positive(), _positive()]),
        provider=provider,
        api=RecordingApi(),
        clock=clock,
        sleeper=clock.sleep,
    )

    service.run(max_polls=4)

    assert provider.polls == 1


def test_file_roster_ignores_only_files_older_than_candidate(
    tmp_path: Path,
) -> None:
    path = tmp_path / "roster.json"
    _write_roster(path, "PreviousBattle", modified_at=90.0)
    provider = FileRosterProvider(path)
    provider.begin_battle(minimum_mtime=100.0)

    assert provider.poll() is None

    _write_roster(path, "CurrentBattle", modified_at=101.0)
    snapshot = provider.poll()
    assert snapshot is not None
    assert snapshot.revision == 1
    assert snapshot.teams["enemy"][0]["raw_name"] == "CurrentBattle"


def test_roster_written_during_candidate_is_uploaded_when_battle_starts(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, confirmations=2)
    _write_roster(settings.roster_file, "PreviousBattle", modified_at=90.0)

    class CandidateTelemetry:
        def __init__(self) -> None:
            self.calls = 0

        def poll(self) -> ProbeSample:
            self.calls += 1
            if self.calls == 2:
                _write_roster(
                    settings.roster_file,
                    "CurrentBattle",
                    modified_at=101.0,
                )
            return _positive()

    clock = FixedClock()
    api = RecordingApi()
    service = CompanionService(
        settings,
        telemetry=CandidateTelemetry(),
        api=api,
        clock=clock,
        wall_clock=lambda: 100.0,
        sleeper=clock.sleep,
    )
    service.run(max_polls=2)

    roster_events = [event for event in api.events if event[0] == "roster"]
    assert len(roster_events) == 1
    assert roster_events[0][2]["revision"] == 1
    assert roster_events[0][2]["teams"]["enemy"][0]["raw_name"] == "CurrentBattle"


def test_acknowledged_revision_and_hash_resume_at_next_revision(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    _write_roster(settings.roster_file, "FirstRoster", modified_at=100.0)
    first_provider = FileRosterProvider(settings.roster_file)
    first_provider.begin_battle(minimum_mtime=0.0)
    first_snapshot = first_provider.poll()
    assert first_snapshot is not None
    assert first_snapshot.revision == 1

    first_api = RecordingApi()
    first_worker = RemoteSessionWorker(
        first_api, LocalState(settings.data_dir)
    )
    first_worker._execute(
        "start",
        {
            "client_session_id": "recovery-client-001",
            "battle": {"domain": "unknown", "mode": "unknown"},
        },
    )
    first_worker._execute("roster", first_snapshot)
    stored = LocalState(settings.data_dir).load_session()
    assert stored is not None
    assert stored.roster_revision == 1
    assert stored.roster_hash == first_snapshot.content_hash

    _write_roster(settings.roster_file, "SecondRoster", modified_at=101.0)
    restarted_api = RecordingApi()
    restarted_clock = FixedClock()
    restarted = CompanionService(
        settings,
        telemetry=Samples([_positive()]),
        provider=FileRosterProvider(settings.roster_file),
        api=restarted_api,
        clock=restarted_clock,
        sleeper=restarted_clock.sleep,
    )
    assert restarted.session_attached is True
    restarted.run(max_polls=1)

    roster_events = [
        event for event in restarted_api.events if event[0] == "roster"
    ]
    assert len(roster_events) == 1
    assert roster_events[0][2]["revision"] == 2
    assert (
        roster_events[0][2]["teams"]["enemy"][0]["raw_name"]
        == "SecondRoster"
    )

from __future__ import annotations

import json

import pytest

from companion import ocr
from companion.config import CompanionSettings, OcrRuntimeSettings
from companion.detector import DetectorSettings
from companion.local_settings import (
    LocalSettingsStore,
    apply_local_override,
    override_path,
    validate_dashboard_settings,
)
from companion.provider_factory import build_roster_provider


def calibration(
    tmp_path,
    *,
    profile: str,
    scale: int,
):
    path = tmp_path / f"{profile}.yaml"
    path.write_text(
        f"""
version: 1
calibrated: true
profile_name: {profile}
expected_width: 2560
expected_height: 1440
ui_scale_percent: {scale}
scaling:
  mode: exact
  anchor: top_left
  min_factor: 1
  max_factor: 1
left_side: friendly
right_side: enemy
left_slots:
  - {{left: 0.10, top: 0.20, right: 0.30, bottom: 0.23}}
right_slots:
  - {{left: 0.60, top: 0.20, right: 0.80, bottom: 0.23}}
""",
        encoding="utf-8",
    )
    return path


def settings(
    tmp_path,
    *,
    provider: str = "file",
    calibration_files=(),
) -> CompanionSettings:
    return CompanionSettings(
        server_base_url="https://wt.example",
        token_env="WT_TEST_TOKEN",
        wt8111_base_url="http://127.0.0.1:8111",
        roster_file=tmp_path / "roster.json",
        data_dir=tmp_path / "state",
        open_viewer=True,
        idle_interval_seconds=2,
        active_interval_seconds=1,
        request_timeout_seconds=0.75,
        heartbeat_interval_seconds=10,
        detector=DetectorSettings(),
        server_request_timeout_seconds=10,
        roster_provider=provider,
        ocr=OcrRuntimeSettings(
            calibration_files=tuple(calibration_files),
        ),
    )


def test_local_settings_are_atomic_and_apply_only_on_next_load(
    tmp_path,
) -> None:
    original = settings(tmp_path)
    store = LocalSettingsStore(original)

    result = store.update(
        {
            "resolution": {"width": 2560, "height": 1440},
            "ui_scale": 75,
            "monitor": 2,
            "scoreboard_key": "xbutton1",
        }
    )

    assert result["restart_required"] is True
    assert result["applies"] == "next_start"
    assert original.ocr.resolution == "auto"
    path = override_path(original)
    persisted = json.loads(path.read_text(encoding="utf-8"))
    assert persisted == {
        "version": 1,
        "resolution": [2560, 1440],
        "ui_scale": 75,
        "monitor": 2,
        "scoreboard_key": "mouse4",
        # 提交里没写这一项，落盘时补成默认关 —— 老的覆盖文件也走这条路
        "scoreboard_shows_userid": False,
    }
    assert not list(path.parent.glob("*.tmp"))
    assert "token" not in path.read_text(encoding="utf-8").casefold()

    restarted = apply_local_override(original)
    assert restarted.ocr.resolution == (2560, 1440)
    assert restarted.ocr.ui_scale == 75
    assert restarted.ocr.monitor == 2
    assert restarted.ocr.scoreboard_key == "mouse4"
    assert restarted.ocr.scoreboard_virtual_key == 0x05


def test_local_settings_reject_resolution_without_calibration_candidate(
    tmp_path,
) -> None:
    ui75 = calibration(tmp_path, profile="ui75", scale=75)
    current = settings(
        tmp_path,
        provider="ocr",
        calibration_files=(ui75,),
    )
    store = LocalSettingsStore(
        current,
        monitor_provider=lambda: ((1, 1920, 1080),),
    )

    with pytest.raises(ValueError, match="无法派生 1920x1080"):
        store.update(
            {
                "resolution": [1920, 1080],
                "ui_scale": 75,
                "monitor": 1,
                "scoreboard_key": "tab",
            }
        )
    assert not override_path(current).exists()


def test_local_settings_reject_nonexistent_monitor(tmp_path) -> None:
    ui75 = calibration(tmp_path, profile="ui75", scale=75)
    current = settings(
        tmp_path,
        provider="ocr",
        calibration_files=(ui75,),
    )
    store = LocalSettingsStore(
        current,
        monitor_provider=lambda: ((1, 2560, 1440),),
    )

    with pytest.raises(ValueError, match="显示器 2 不存在"):
        store.update(
            {
                "resolution": [2560, 1440],
                "ui_scale": 75,
                "monitor": 2,
                "scoreboard_key": "tab",
            }
        )
    assert not override_path(current).exists()


@pytest.mark.parametrize(
    "resolution,ui_scale,monitor",
    [
        ("auto", "auto", "auto"),
        ([2560, 1440], 75, 1),
        ([2560, 1440], 100, "auto"),
        ("auto", 75, 1),
        ("auto", 100, "auto"),
    ],
)
def test_every_accepted_ocr_override_builds_provider_without_grab(
    tmp_path,
    monkeypatch,
    resolution,
    ui_scale,
    monitor,
) -> None:
    ui75 = calibration(tmp_path, profile="ui75", scale=75)
    ui100 = calibration(tmp_path, profile="ui100", scale=100)
    current = settings(
        tmp_path,
        provider="ocr",
        calibration_files=(ui75, ui100),
    )
    store = LocalSettingsStore(
        current,
        monitor_provider=lambda: ((1, 2560, 1440),),
    )
    store.update(
        {
            "resolution": resolution,
            "ui_scale": ui_scale,
            "monitor": monitor,
            "scoreboard_key": "tab",
        }
    )
    restarted = apply_local_override(current)

    instances = []

    class FakeMss:
        monitors = [
            {"left": 0, "top": 0, "width": 2560, "height": 1440},
            {"left": 0, "top": 0, "width": 2560, "height": 1440},
        ]

        def __init__(self):
            self.grabs = 0
            instances.append(self)

        def grab(self, _region):
            self.grabs += 1
            raise AssertionError("provider construction must not grab")

        def close(self):
            return None

    class FakeRecognizer:
        @staticmethod
        def recognize(_frame, _slot):
            return None

    monkeypatch.setattr(
        ocr.importlib,
        "import_module",
        lambda name: type("MssModule", (), {"MSS": FakeMss})
        if name == "mss"
        else __import__(name),
    )
    monkeypatch.setattr(
        ocr,
        "MultiScriptRecognitionBackend",
        FakeRecognizer,
    )

    provider = build_roster_provider(restarted)

    assert instances and instances[-1].grabs == 0
    provider.capture_backend.close()


@pytest.mark.parametrize(
    "patch, message",
    [
        ({"ui_scale": 90}, "比例档"),
        ({"monitor": 0}, "显示器编号"),
        ({"resolution": [320, 200]}, "分辨率宽度"),
        ({"scoreboard_key": "mouse99"}, "unsupported"),
        ({"unexpected": True}, "不支持"),
    ],
)
def test_local_settings_reject_unsafe_values(patch, message) -> None:
    payload = {
        "resolution": "auto",
        "ui_scale": "auto",
        "monitor": "auto",
        "scoreboard_key": "tab",
    }
    payload.update(patch)
    with pytest.raises(ValueError, match=message):
        validate_dashboard_settings(payload)

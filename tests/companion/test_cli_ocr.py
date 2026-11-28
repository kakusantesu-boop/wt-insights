from __future__ import annotations

import json
import sys
from pathlib import Path

from companion import ocr
from companion import __main__ as companion_main
from companion.__main__ import main
from companion.local_settings import OVERRIDE_FILENAME


def _calibration(profile: str, ui_scale: int) -> str:
    return f"""
version: 1
calibrated: true
profile_name: {profile}
expected_width: 2560
expected_height: 1600
ui_scale_percent: {ui_scale}
scaling:
  mode: uniform_height
  anchor: top_center
  min_factor: 0.5
  max_factor: 2.0
left_side: friendly
right_side: enemy
left_slots:
  - {{left: 0.10, top: 0.20, right: 0.20, bottom: 0.24}}
right_slots:
  - {{left: 0.70, top: 0.20, right: 0.80, bottom: 0.24}}
"""


def test_run_without_vps_token_fails_before_provider_construction(
    tmp_path: Path,
    monkeypatch,
    caplog,
) -> None:
    config = tmp_path / "companion.yaml"
    config.write_text(
        f"""
server:
  token_env: WT_MISSING_FAIL_CLOSED_TOKEN
roster:
  provider: file
local:
  data_dir: {tmp_path.as_posix()}/state
""",
        encoding="utf-8",
    )
    monkeypatch.delenv("WT_MISSING_FAIL_CLOSED_TOKEN", raising=False)
    constructed: list[object] = []
    monkeypatch.setattr(
        companion_main,
        "build_roster_provider",
        lambda settings: constructed.append(settings),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "python -m companion",
            "run",
            "--config",
            str(config),
        ],
    )

    assert main() == 2
    assert constructed == []
    assert "WT_MISSING_FAIL_CLOSED_TOKEN" in caplog.text


def test_run_uses_the_uploading_companion_service(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config = tmp_path / "companion.yaml"
    config.write_text(
        f"""
server:
  token_env: WT_LOCAL_RUN_TOKEN
roster:
  provider: file
local:
  data_dir: {tmp_path.as_posix()}/state
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("WT_LOCAL_RUN_TOKEN", "secret")
    provider = object()
    calls = []
    monkeypatch.setattr(
        companion_main,
        "build_roster_provider",
        lambda _settings: provider,
    )

    class Service:
        def __init__(self, settings, *, provider):
            calls.append(("init", settings, provider))

        def run(self):
            calls.append(("run",))

    monkeypatch.setattr(
        companion_main,
        "CompanionService",
        Service,
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "python -m companion",
            "run",
            "--config",
            str(config),
        ],
    )

    assert main() == 0
    assert calls[0][0] == "init"
    assert calls[0][2] is provider
    assert calls[1] == ("run",)


def test_reset_local_settings_deletes_only_exact_override(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    data_dir = tmp_path / "state"
    data_dir.mkdir()
    override = data_dir / OVERRIDE_FILENAME
    override.write_text("{broken", encoding="utf-8")
    backup = data_dir / f"{OVERRIDE_FILENAME}.backup"
    backup.write_text("keep", encoding="utf-8")
    unrelated = data_dir / "other.json"
    unrelated.write_text("keep", encoding="utf-8")
    config = tmp_path / "companion.yaml"
    config.write_text(
        f"""
roster:
  provider: file
local:
  data_dir: {data_dir.as_posix()}
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "python -m companion",
            "reset-local-settings",
            "--config",
            str(config),
        ],
    )

    assert main() == 0
    assert not override.exists()
    assert backup.read_text(encoding="utf-8") == "keep"
    assert unrelated.read_text(encoding="utf-8") == "keep"
    output = capsys.readouterr().out
    assert "已删除本机设置" in output
    assert str(override.absolute()) in output


def test_validate_ocr_reports_all_auto_profiles_without_capture_or_network(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    calibration_dir = tmp_path / "calibrations"
    calibration_dir.mkdir()
    (calibration_dir / "ui75.yaml").write_text(
        _calibration("ui75", 75),
        encoding="utf-8",
    )
    (calibration_dir / "ui100.yaml").write_text(
        _calibration("ui100", 100),
        encoding="utf-8",
    )
    config = tmp_path / "companion.yaml"
    config.write_text(
        """
roster:
  provider: ocr
  ocr:
    calibration_dir: calibrations
    ui_profile: auto
    monitor: auto
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        ocr,
        "physical_monitor_resolutions",
        lambda: ((1, 1920, 1080),),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "python -m companion",
            "validate-ocr",
            "--config",
            str(config),
        ],
    )

    assert main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "ok": True,
        "ui_profile": "auto",
        "ui_scale": "auto",
        "resolution": "auto",
        "monitor": "auto",
        "candidate_resolutions": [[1920, 1080]],
        "physical_monitors": [
            {
                "index": 1,
                "actual_resolution": [1920, 1080],
                "candidate_profiles": [
                    {
                        "profile": "ui100@1920x1080",
                        "ui_scale_percent": 100,
                    },
                    {
                        "profile": "ui75@1920x1080",
                        "ui_scale_percent": 75,
                    },
                ],
            }
        ],
        "profiles": [
            {
                "profile": "ui100",
                "reference_resolution": [2560, 1600],
                "ui_scale_percent": 100,
                "scaling": {
                    "mode": "uniform_height",
                    "anchor": "top_center",
                    "min_factor": 0.5,
                    "max_factor": 2.0,
                },
                "left_side": "friendly",
                "left_rows": 1,
                "right_side": "enemy",
                "right_rows": 1,
            },
            {
                "profile": "ui75",
                "reference_resolution": [2560, 1600],
                "ui_scale_percent": 75,
                "scaling": {
                    "mode": "uniform_height",
                    "anchor": "top_center",
                    "min_factor": 0.5,
                    "max_factor": 2.0,
                },
                "left_side": "friendly",
                "left_rows": 1,
                "right_side": "enemy",
                "right_rows": 1,
            },
        ],
        "screen_capture": False,
        "network": False,
    }

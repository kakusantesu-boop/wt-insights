from __future__ import annotations

from pathlib import Path

import pytest

from companion.config import load_settings


def _write_config(root: Path, body: str) -> Path:
    path = root / "companion.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def test_default_roster_provider_remains_file(tmp_path: Path) -> None:
    settings = load_settings(_write_config(tmp_path, "{}"))

    assert settings.roster_provider == "file"
    assert settings.roster_file == tmp_path / "roster.json"
    assert settings.ocr.calibration_file is None
    assert settings.ocr.ui_scale == "auto"
    assert settings.ocr.resolution == "auto"
    assert settings.ocr.monitor == "auto"
    assert settings.ocr.scoreboard_key == "tab"
    assert settings.ocr.scoreboard_virtual_key == 0x09
    assert settings.request_timeout_seconds == pytest.approx(0.75)
    assert settings.server_request_timeout_seconds == pytest.approx(10.0)


def test_server_and_8111_request_timeouts_are_independent(
    tmp_path: Path,
) -> None:
    settings = load_settings(
        _write_config(
            tmp_path,
            """
server:
  request_timeout_seconds: 12.5
poll:
  request_timeout_seconds: 0.2
""",
        )
    )

    assert settings.server_request_timeout_seconds == pytest.approx(12.5)
    assert settings.request_timeout_seconds == pytest.approx(0.2)


def test_ocr_provider_requires_explicit_calibration_file(tmp_path: Path) -> None:
    config = _write_config(
        tmp_path,
        """
roster:
  provider: ocr
""",
    )

    with pytest.raises(ValueError, match="calibration_file is required"):
        load_settings(config)


def test_ocr_runtime_settings_are_validated_and_paths_are_resolved(
    tmp_path: Path,
) -> None:
    config = _write_config(
        tmp_path,
        """
roster:
  provider: ocr
  ocr:
    calibration_file: private/scoreboard.yaml
    monitor: 2
    scoreboard_key: mouse4
    required_consecutive: 3
    similarity_threshold: 0.91
    min_confidence: 0.72
    battle:
      domain: ground
      mode: historical
""",
    )

    settings = load_settings(config)

    assert settings.roster_provider == "ocr"
    assert settings.ocr.calibration_file == tmp_path / "private/scoreboard.yaml"
    assert settings.ocr.monitor == 2
    assert settings.ocr.scoreboard_key == "mouse4"
    assert settings.ocr.scoreboard_virtual_key == 0x05
    assert settings.ocr.required_consecutive == 3
    assert settings.ocr.similarity_threshold == pytest.approx(0.91)
    assert settings.ocr.min_confidence == pytest.approx(0.72)
    assert settings.ocr.battle_domain == "ground"
    assert settings.ocr.battle_mode == "historical"


def test_ocr_monitor_defaults_to_auto_when_omitted(
    tmp_path: Path,
) -> None:
    config = _write_config(
        tmp_path,
        """
roster:
  provider: ocr
  ocr:
    calibration_file: scoreboard.yaml
""",
    )

    assert load_settings(config).ocr.monitor == "auto"


def test_ocr_resolution_and_ui_scale_support_manual_overrides(
    tmp_path: Path,
) -> None:
    config = _write_config(
        tmp_path,
        """
roster:
  provider: ocr
  ocr:
    calibration_file: scoreboard.yaml
    resolution: 1920x1080
    ui_scale: 75%
""",
    )
    settings = load_settings(config)

    assert settings.ocr.resolution == (1920, 1080)
    assert settings.ocr.ui_scale == 75


def test_ocr_auto_profile_accepts_multiple_sources_and_auto_monitor(
    tmp_path: Path,
) -> None:
    config = _write_config(
        tmp_path,
        """
roster:
  provider: ocr
  ocr:
    calibration_files:
      - calibrations/ui75.yaml
      - calibrations/ui100.yaml
    calibration_dir: more-calibrations
    ui_profile: auto
    monitor: auto
    auto_required_consecutive: 3
    auto_min_rows_per_side: 9
    auto_min_score_margin: 5.5
""",
    )

    settings = load_settings(config)

    assert settings.ocr.calibration_file is None
    assert settings.ocr.calibration_files == (
        tmp_path / "calibrations/ui75.yaml",
        tmp_path / "calibrations/ui100.yaml",
    )
    assert settings.ocr.calibration_dir == tmp_path / "more-calibrations"
    assert settings.ocr.ui_profile == "auto"
    assert settings.ocr.monitor == "auto"
    assert settings.ocr.auto_required_consecutive == 3
    assert settings.ocr.auto_min_rows_per_side == 9
    assert settings.ocr.auto_min_score_margin == pytest.approx(5.5)


@pytest.mark.parametrize(
    ("fragment", "message"),
    [
        ("monitor: 0", "roster.ocr.monitor must be at least 1"),
        (
            "required_consecutive: 1",
            "roster.ocr.required_consecutive must be at least 2",
        ),
        (
            "similarity_threshold: 1.1",
            "roster.ocr.similarity_threshold must be between 0 and 1",
        ),
        (
            "min_confidence: -0.1",
            "roster.ocr.min_confidence must be between 0 and 1",
        ),
        (
            "scoreboard_key: mouse99",
            "unsupported scoreboard_key",
        ),
        (
            "auto_required_consecutive: 1",
            "roster.ocr.auto_required_consecutive must be at least 2",
        ),
        (
            "auto_min_rows_per_side: 33",
            "roster.ocr.auto_min_rows_per_side must be at most 32",
        ),
        (
            "auto_min_score_margin: 0",
            "roster.ocr.auto_min_score_margin must be positive",
        ),
        (
            "resolution: 1920-by-1080",
            "roster.ocr.resolution must be",
        ),
        (
            "ui_scale: 0",
            "roster.ocr.ui_scale must be at least 25",
        ),
    ],
)
def test_ocr_runtime_rejects_unsafe_values(
    tmp_path: Path, fragment: str, message: str
) -> None:
    config = _write_config(
        tmp_path,
        f"""
roster:
  provider: ocr
  ocr:
    calibration_file: scoreboard.yaml
    {fragment}
""",
    )

    with pytest.raises(ValueError, match=message):
        load_settings(config)


def test_ocr_calibration_files_must_be_an_array(tmp_path: Path) -> None:
    config = _write_config(
        tmp_path,
        """
roster:
  provider: ocr
  ocr:
    calibration_files: scoreboard.yaml
""",
    )

    with pytest.raises(ValueError, match="must be an array"):
        load_settings(config)

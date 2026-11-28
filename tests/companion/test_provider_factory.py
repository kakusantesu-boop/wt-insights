from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from companion import ocr
from companion.config import CompanionSettings, OcrRuntimeSettings
from companion.detector import DetectorSettings
from companion.provider_factory import (
    build_roster_provider,
    calibration_paths,
    load_scoreboard_layout,
    load_scoreboard_layouts,
)
from companion.ocr import AutoLayoutOcrRosterProvider, OcrRosterProvider
from companion.roster import FileRosterProvider


def _calibration(
    root: Path,
    *,
    calibrated: bool = True,
    filename: str = "scoreboard.yaml",
    profile_name: str = "test-2560x1600",
    width: int = 2560,
    height: int = 1600,
    ui_scale: int = 100,
    scalable: bool = False,
) -> Path:
    path = root / filename
    scaling = (
        """
scaling:
  mode: uniform_height
  anchor: top_center
  min_factor: 0.5
  max_factor: 2.0
"""
        if scalable
        else ""
    )
    path.write_text(
        f"""
version: 1
calibrated: {str(calibrated).lower()}
profile_name: {profile_name}
expected_width: {width}
expected_height: {height}
ui_scale_percent: {ui_scale}
{scaling}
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


def _settings(root: Path, *, provider: str = "file") -> CompanionSettings:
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
        detector=DetectorSettings(),
        roster_provider=provider,
        ocr=OcrRuntimeSettings(
            calibration_file=root / "scoreboard.yaml",
            battle_domain="ground",
            battle_mode="historical",
        ),
    )


def test_file_provider_factory_does_not_require_ocr_calibration(
    tmp_path: Path,
) -> None:
    provider = build_roster_provider(_settings(tmp_path))

    assert isinstance(provider, FileRosterProvider)


def test_calibration_loader_builds_resolution_bound_layout(
    tmp_path: Path,
) -> None:
    layout = load_scoreboard_layout(_calibration(tmp_path))

    assert layout.profile_name == "test-2560x1600"
    assert layout.expected_width == 2560
    assert layout.expected_height == 1600
    assert layout.ui_scale_percent == 100
    assert layout.scaling_mode == "exact"
    assert [(slot.column, slot.side, slot.row) for slot in layout.iter_slots()] == [
        ("left", "friendly", 0),
        ("right", "enemy", 0),
    ]


def test_uncalibrated_layout_fails_before_any_capture_backend_is_built(
    tmp_path: Path,
) -> None:
    calibration = _calibration(tmp_path, calibrated=False)
    settings = _settings(tmp_path, provider="ocr")
    assert settings.ocr.calibration_file == calibration

    with pytest.raises(ValueError, match="not enabled"):
        build_roster_provider(settings)


@pytest.mark.parametrize(
    "replacement",
    [
        "left: -0.01, top: 0.20, right: 0.30, bottom: 0.23",
        "left: 0.30, top: 0.20, right: 0.10, bottom: 0.23",
        "left: 0.10, top: 0.20, right: 1.01, bottom: 0.23",
    ],
)
def test_calibration_loader_rejects_out_of_bounds_rows(
    tmp_path: Path, replacement: str
) -> None:
    path = _calibration(tmp_path)
    source = path.read_text(encoding="utf-8")
    source = source.replace(
        "left: 0.10, top: 0.20, right: 0.30, bottom: 0.23",
        replacement,
    )
    path.write_text(source, encoding="utf-8")

    with pytest.raises(ValueError, match="invalid"):
        load_scoreboard_layout(path)


def test_calibration_directory_is_sorted_deduplicated_and_profile_filterable(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "calibrations"
    directory.mkdir()
    ui100 = _calibration(
        directory,
        filename="b-ui100.yaml",
        profile_name="ui100",
    )
    ui75 = _calibration(
        directory,
        filename="a-ui75.yaml",
        profile_name="ui75",
    )
    (directory / "notes.md").write_text("ignored", encoding="utf-8")
    settings = OcrRuntimeSettings(
        calibration_file=ui75,
        calibration_dir=directory,
        ui_profile="auto",
    )

    assert calibration_paths(settings) == (ui75.resolve(), ui100.resolve())
    assert [
        layout.profile_name
        for layout in load_scoreboard_layouts(settings)
    ] == ["ui75", "ui100"]

    manual = replace(settings, ui_profile="UI100")
    assert [
        layout.profile_name
        for layout in load_scoreboard_layouts(manual)
    ] == ["ui100"]


def test_ui_scale_filter_and_profile_conflict_are_explicit(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "calibrations"
    directory.mkdir()
    _calibration(
        directory,
        filename="ui75.yaml",
        profile_name="ui75",
        ui_scale=75,
    )
    _calibration(
        directory,
        filename="ui100.yaml",
        profile_name="ui100",
        ui_scale=100,
    )

    by_scale = OcrRuntimeSettings(
        calibration_dir=directory,
        ui_profile="auto",
        ui_scale=75,
    )
    assert [
        layout.profile_name
        for layout in load_scoreboard_layouts(by_scale)
    ] == ["ui75"]

    conflict = replace(
        by_scale,
        ui_profile="ui100",
    )
    with pytest.raises(ValueError, match="conflicts with ui_scale"):
        load_scoreboard_layouts(conflict)


def test_factory_builds_auto_or_manual_profile_after_monitor_filter(
    tmp_path: Path,
    monkeypatch,
) -> None:
    ui75 = _calibration(
        tmp_path,
        filename="ui75.yaml",
        profile_name="ui75",
        ui_scale=75,
        scalable=True,
    )
    ui100 = _calibration(
        tmp_path,
        filename="ui100.yaml",
        profile_name="ui100",
        ui_scale=100,
        scalable=True,
    )

    class FakeCaptureBackend:
        instances = []

        def __init__(
            self,
            *,
            monitor,
            capture_regions,
            capture_region_resolver,
            capture_guard,
        ):
            self.monitor = monitor
            self.capture_regions = capture_regions
            self.capture_region_resolver = capture_region_resolver
            self.capture_guard = capture_guard
            self.eligible_dimensions = frozenset(
                {(1920, 1080), (2560, 1600)}
            )
            self.closed = 0
            self.__class__.instances.append(self)

        def close(self):
            self.closed += 1

        def capture(self):
            raise AssertionError("factory must not capture pixels")

    class FakeRecognizer:
        @staticmethod
        def recognize(_frame, _slot):
            return None

    monkeypatch.setattr(ocr, "MssCaptureBackend", FakeCaptureBackend)
    monkeypatch.setattr(
        ocr, "MultiScriptRecognitionBackend", FakeRecognizer
    )
    base = _settings(tmp_path, provider="ocr")
    automatic = replace(
        base,
        ocr=OcrRuntimeSettings(
            calibration_files=(ui75, ui100),
            ui_profile="auto",
            monitor="auto",
            battle_domain="ground",
            battle_mode="historical",
        ),
    )

    auto_provider = build_roster_provider(automatic)

    assert isinstance(auto_provider, AutoLayoutOcrRosterProvider)
    assert [layout.profile_name for layout in auto_provider.layouts] == [
        "ui75@1920x1080",
        "ui100@1920x1080",
        "ui75",
        "ui100",
    ]
    capture = FakeCaptureBackend.instances[-1]
    assert capture.monitor == "auto"
    region = capture.capture_region_resolver(1920, 1080)
    assert 0.0 < region.left < region.right < 1.0
    assert 0.0 < region.top < region.bottom < 1.0

    manual = replace(
        automatic,
        ocr=replace(
            automatic.ocr,
            ui_profile="ui100",
            resolution=(1920, 1080),
            monitor=2,
        ),
    )
    manual_provider = build_roster_provider(manual)
    assert isinstance(manual_provider, OcrRosterProvider)
    assert manual_provider.layout.profile_name == "ui100@1920x1080"


def test_manual_resolution_mismatch_fails_before_any_grab(
    tmp_path: Path,
    monkeypatch,
) -> None:
    calibration = _calibration(
        tmp_path,
        profile_name="ui75",
        ui_scale=75,
        scalable=True,
    )
    instances = []

    class FakeMss:
        monitors = [
            {"left": 0, "top": 0, "width": 1920, "height": 1080},
            {"left": 0, "top": 0, "width": 1920, "height": 1080},
        ]

        def __init__(self):
            self.grabs = 0
            self.closed = False
            instances.append(self)

        def grab(self, _region):
            self.grabs += 1
            raise AssertionError("resolution mismatch must not capture")

        def close(self):
            self.closed = True

    monkeypatch.setattr(
        ocr.importlib,
        "import_module",
        lambda name: type("MssModule", (), {"MSS": FakeMss})
        if name == "mss"
        else __import__(name),
    )
    base = _settings(tmp_path, provider="ocr")
    settings = replace(
        base,
        ocr=replace(
            base.ocr,
            calibration_file=calibration,
            ui_profile="ui75",
            ui_scale=75,
            resolution=(2560, 1440),
            monitor=1,
        ),
    )

    with pytest.raises(ValueError, match="safely derived"):
        build_roster_provider(settings)
    assert instances[-1].grabs == 0
    assert instances[-1].closed is True


def test_factory_closes_capture_when_recognizer_initialization_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    calibration = _calibration(tmp_path)

    class FakeCaptureBackend:
        instance = None

        def __init__(self, **_kwargs):
            self.eligible_dimensions = frozenset({(2560, 1600)})
            self.closed = 0
            self.__class__.instance = self

        def close(self):
            self.closed += 1

    class BrokenRecognizer:
        def __init__(self):
            raise RuntimeError("model startup failed")

    monkeypatch.setattr(ocr, "MssCaptureBackend", FakeCaptureBackend)
    monkeypatch.setattr(
        ocr, "MultiScriptRecognitionBackend", BrokenRecognizer
    )
    base = _settings(tmp_path, provider="ocr")
    settings = replace(
        base,
        ocr=replace(
            base.ocr,
            calibration_file=calibration,
            ui_profile="auto",
        ),
    )

    with pytest.raises(RuntimeError, match="model startup failed"):
        build_roster_provider(settings)
    assert FakeCaptureBackend.instance is not None
    assert FakeCaptureBackend.instance.closed == 1

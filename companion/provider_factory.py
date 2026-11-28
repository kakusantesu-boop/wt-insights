from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from .config import CompanionSettings, OcrRuntimeSettings
from .roster import FileRosterProvider, RosterProvider


def _object(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _positive_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a positive number") from exc
    if number <= 0:
        raise ValueError(f"{name} must be a positive number")
    return number


def _rect(value: Any, name: str):
    # The import stays inside the OCR-only path. File-provider users do not
    # need MSS, ONNX Runtime, RapidOCR, or even the OCR module itself.
    from .ocr import NormalizedRect

    source = _object(value, name)
    expected = {"left", "top", "right", "bottom"}
    unknown = set(source) - expected
    if unknown:
        raise ValueError(f"{name} has unsupported keys: {sorted(unknown)}")
    try:
        return NormalizedRect(
            left=float(source["left"]),
            top=float(source["top"]),
            right=float(source["right"]),
            bottom=float(source["bottom"]),
        )
    except KeyError as exc:
        raise ValueError(f"{name} is missing {exc.args[0]!r}") from exc
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} is invalid: {exc}") from exc


def load_scoreboard_layout(path: str | Path):
    """Load a fail-closed reference calibration and scaling contract."""

    calibration_path = Path(path).resolve()
    try:
        source = yaml.safe_load(
            calibration_path.read_text(encoding="utf-8-sig")
        )
    except FileNotFoundError as exc:
        raise ValueError(
            f"OCR calibration file does not exist: {calibration_path}"
        ) from exc
    except yaml.YAMLError as exc:
        raise ValueError(
            f"OCR calibration file is not valid YAML/JSON: {calibration_path}"
        ) from exc

    root = _object(source, "OCR calibration")
    allowed = {
        "version",
        "calibrated",
        "profile_name",
        "expected_width",
        "expected_height",
        "ui_scale_percent",
        "scaling",
        "left_side",
        "right_side",
        "left_slots",
        "right_slots",
    }
    unknown = set(root) - allowed
    if unknown:
        raise ValueError(
            f"OCR calibration has unsupported keys: {sorted(unknown)}"
        )
    if root.get("version") != 1:
        raise ValueError("OCR calibration version must be 1")
    if root.get("calibrated") is not True:
        raise ValueError(
            "OCR calibration is not enabled; set calibrated: true only "
            "after verifying every scoreboard row"
        )
    scaling_value = root.get("scaling")
    scaling = (
        {}
        if scaling_value is None
        else _object(scaling_value, "OCR calibration scaling")
    )
    scaling_allowed = {
        "mode",
        "anchor",
        "min_factor",
        "max_factor",
    }
    scaling_unknown = set(scaling) - scaling_allowed
    if scaling_unknown:
        raise ValueError(
            "OCR calibration scaling has unsupported keys: "
            f"{sorted(scaling_unknown)}"
        )
    scaling_mode = str(scaling.get("mode", "exact")).strip().lower()
    default_anchor = (
        "top_center"
        if scaling_mode == "uniform_height"
        else "top_left"
    )
    scaling_anchor = str(
        scaling.get("anchor", default_anchor)
    ).strip().lower()
    if scaling_mode == "exact":
        scaling_min_factor = _positive_float(
            scaling.get("min_factor", 1.0),
            "scaling.min_factor",
        )
        scaling_max_factor = _positive_float(
            scaling.get("max_factor", 1.0),
            "scaling.max_factor",
        )
    else:
        if "min_factor" not in scaling or "max_factor" not in scaling:
            raise ValueError(
                "scalable OCR calibration requires min_factor and "
                "max_factor"
            )
        scaling_min_factor = _positive_float(
            scaling["min_factor"],
            "scaling.min_factor",
        )
        scaling_max_factor = _positive_float(
            scaling["max_factor"],
            "scaling.max_factor",
        )

    left_values = root.get("left_slots")
    right_values = root.get("right_slots")
    if not isinstance(left_values, list) or not isinstance(right_values, list):
        raise ValueError(
            "OCR calibration left_slots and right_slots must be arrays"
        )
    left_slots = tuple(
        _rect(value, f"left_slots[{index}]")
        for index, value in enumerate(left_values)
    )
    right_slots = tuple(
        _rect(value, f"right_slots[{index}]")
        for index, value in enumerate(right_values)
    )

    from .ocr import ScoreboardLayout

    try:
        layout = ScoreboardLayout(
            calibrated=True,
            profile_name=str(root.get("profile_name", "")).strip(),
            expected_width=_positive_int(
                root.get("expected_width"), "expected_width"
            ),
            expected_height=_positive_int(
                root.get("expected_height"), "expected_height"
            ),
            left_side=str(root.get("left_side", "friendly")).strip().lower(),
            right_side=str(root.get("right_side", "enemy")).strip().lower(),
            left_slots=left_slots,
            right_slots=right_slots,
            ui_scale_percent=(
                _positive_int(
                    root["ui_scale_percent"],
                    "ui_scale_percent",
                )
                if root.get("ui_scale_percent") is not None
                else None
            ),
            scaling_mode=scaling_mode,
            scaling_anchor=scaling_anchor,
            scaling_min_factor=scaling_min_factor,
            scaling_max_factor=scaling_max_factor,
        )
        layout.require_calibrated()
    except (TypeError, ValueError) as exc:
        raise ValueError(f"OCR calibration is invalid: {exc}") from exc
    return layout


def calibration_paths(settings: OcrRuntimeSettings) -> tuple[Path, ...]:
    """Resolve explicit files plus an optional local calibration directory."""

    values: list[Path] = []
    if settings.calibration_file is not None:
        values.append(settings.calibration_file)
    values.extend(settings.calibration_files)
    if settings.calibration_dir is not None:
        directory = settings.calibration_dir.resolve()
        if not directory.exists():
            raise ValueError(
                f"OCR calibration_dir does not exist: {directory}"
            )
        if not directory.is_dir():
            raise ValueError(
                f"OCR calibration_dir is not a directory: {directory}"
            )
        values.extend(
            path
            for path in sorted(directory.iterdir())
            if path.is_file()
            and path.suffix.casefold() in {".yaml", ".yml", ".json"}
        )

    unique: list[Path] = []
    seen: set[Path] = set()
    for value in values:
        path = value.resolve()
        if path in seen:
            continue
        seen.add(path)
        unique.append(path)
    if not unique:
        raise ValueError("no OCR calibration files were found")
    return tuple(unique)


def load_scoreboard_layouts(
    settings: OcrRuntimeSettings,
) -> tuple[Any, ...]:
    layouts = tuple(
        load_scoreboard_layout(path)
        for path in calibration_paths(settings)
    )
    names: set[str] = set()
    name_keys: set[str] = set()
    for layout in layouts:
        key = layout.profile_name.casefold()
        if key in name_keys:
            raise ValueError(
                f"duplicate OCR profile_name: {layout.profile_name!r}"
            )
        names.add(layout.profile_name)
        name_keys.add(key)

    selected = layouts
    manual_profile = settings.ui_profile.casefold() != "auto"
    if manual_profile:
        selected = tuple(
            layout
            for layout in selected
            if layout.profile_name.casefold()
            == settings.ui_profile.casefold()
        )
        if len(selected) != 1:
            available = ", ".join(sorted(names))
            raise ValueError(
                f"OCR ui_profile {settings.ui_profile!r} did not uniquely "
                f"match a calibration; available profiles: {available}"
            )

    if settings.ui_scale != "auto":
        scaled = tuple(
            layout
            for layout in selected
            if layout.ui_scale_percent == settings.ui_scale
        )
        if manual_profile and selected and not scaled:
            raise ValueError(
                f"OCR ui_profile {settings.ui_profile!r} declares UI scale "
                f"{selected[0].ui_scale_percent!r}, which conflicts with "
                f"ui_scale {settings.ui_scale!r}"
            )
        if not scaled:
            available_scales = sorted(
                {
                    layout.ui_scale_percent
                    for layout in layouts
                    if layout.ui_scale_percent is not None
                }
            )
            raise ValueError(
                f"OCR ui_scale {settings.ui_scale!r} did not match a "
                f"calibration; available scales: {available_scales}"
            )
        selected = scaled
    return selected


def build_roster_provider(settings: CompanionSettings) -> RosterProvider:
    """Build the explicitly selected provider before the service starts."""

    if settings.roster_provider == "file":
        return FileRosterProvider(settings.roster_file)
    if settings.roster_provider != "ocr":
        raise ValueError(
            f"unsupported roster provider: {settings.roster_provider!r}"
        )
    # Validate every local calibration before constructing screen/model
    # backends. No pixels are read during discovery or monitor enumeration.
    reference_layouts = load_scoreboard_layouts(settings.ocr)

    from .ocr import (
        AutoLayoutOcrRosterProvider,
        derive_layouts_for_resolution,
        MssCaptureBackend,
        MultiScriptRecognitionBackend,
        OcrRosterProvider,
        WindowsScoreboardGuard,
        union_layout_capture_regions,
    )

    def layouts_for_resolution(
        width: int, height: int
    ) -> tuple[Any, ...]:
        requested = settings.ocr.resolution
        if requested != "auto" and requested != (width, height):
            return ()
        return derive_layouts_for_resolution(
            reference_layouts,
            width,
            height,
        )

    def capture_region_for_resolution(
        width: int, height: int
    ):
        candidates = layouts_for_resolution(width, height)
        if not candidates:
            return None
        return union_layout_capture_regions(candidates)[(width, height)]

    capture = MssCaptureBackend(
        monitor=settings.ocr.monitor,
        capture_regions={},
        capture_region_resolver=capture_region_for_resolution,
        capture_guard=WindowsScoreboardGuard(
            scoreboard_virtual_key=settings.ocr.scoreboard_virtual_key
        ),
    )
    try:
        eligible_dimensions = capture.eligible_dimensions
        layouts = tuple(
            layout
            for dimensions in sorted(eligible_dimensions)
            for layout in layouts_for_resolution(*dimensions)
        )
        if not layouts:
            raise ValueError(
                "no OCR calibration can be safely derived for the selected "
                "physical monitor and resolution setting"
            )
        recognizer = MultiScriptRecognitionBackend()
        battle = {
            "domain": settings.ocr.battle_domain,
            "mode": settings.ocr.battle_mode,
            "map_name": None,
        }
        shared = {
            "capture": capture,
            "recognizer": recognizer,
            "battle": battle,
            "required_consecutive": settings.ocr.required_consecutive,
            "similarity_threshold": settings.ocr.similarity_threshold,
            "min_confidence": settings.ocr.min_confidence,
            "scoreboard_shows_userid": settings.ocr.scoreboard_shows_userid,
        }
        if (
            settings.ocr.ui_profile.casefold() == "auto"
            or len(layouts) != 1
        ):
            return AutoLayoutOcrRosterProvider(
                layouts=layouts,
                auto_required_consecutive=(
                    settings.ocr.auto_required_consecutive
                ),
                auto_min_rows_per_side=(
                    settings.ocr.auto_min_rows_per_side
                ),
                auto_min_score_margin=(
                    settings.ocr.auto_min_score_margin
                ),
                **shared,
            )
        return OcrRosterProvider(layout=layouts[0], **shared)
    except Exception:
        capture.close()
        raise

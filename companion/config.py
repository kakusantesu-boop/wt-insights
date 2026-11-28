from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .detector import DetectorSettings
from .hotkeys import parse_hotkey
from .roster import DOMAINS, MODES


@dataclass(frozen=True)
class OcrRuntimeSettings:
    """Local-only OCR settings.

    The actual scoreboard geometry lives in a separate calibration file so a
    normal companion configuration cannot accidentally enable screen capture.
    """

    calibration_file: Path | None = None
    calibration_files: tuple[Path, ...] = ()
    calibration_dir: Path | None = None
    ui_profile: str = "auto"
    ui_scale: int | str = "auto"
    resolution: tuple[int, int] | str = "auto"
    monitor: int | str = "auto"
    required_consecutive: int = 2
    similarity_threshold: float = 0.88
    min_confidence: float = 0.50
    #: 游戏里把计分板昵称设成数字 ID 后打开它：直接上报 userid，
    #: 服务端不必再拿昵称去 Gaijin 搜索
    scoreboard_shows_userid: bool = False
    auto_required_consecutive: int = 2
    auto_min_rows_per_side: int = 8
    auto_min_score_margin: float = 4.0
    battle_domain: str = "unknown"
    battle_mode: str = "unknown"
    scoreboard_key: str = "tab"
    scoreboard_virtual_key: int = 0x09


@dataclass(frozen=True)
class CompanionSettings:
    server_base_url: str
    token_env: str
    wt8111_base_url: str
    roster_file: Path
    data_dir: Path
    open_viewer: bool
    idle_interval_seconds: float
    active_interval_seconds: float
    request_timeout_seconds: float
    heartbeat_interval_seconds: float
    detector: DetectorSettings
    server_request_timeout_seconds: float = 10.0
    roster_provider: str = "file"
    ocr: OcrRuntimeSettings = field(default_factory=OcrRuntimeSettings)

    @property
    def token(self) -> str | None:
        return os.environ.get(self.token_env)


def _object(value: Any, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def _positive_float(value: Any, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if number <= 0:
        raise ValueError(f"{name} must be positive")
    return number


def _integer(value: Any, name: str, *, minimum: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if number != value and not (
        isinstance(value, str) and value.strip() == str(number)
    ):
        raise ValueError(f"{name} must be an integer")
    if number < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return number


def _bounded_integer(
    value: Any,
    name: str,
    *,
    minimum: int,
    maximum: int,
) -> int:
    number = _integer(value, name, minimum=minimum)
    if number > maximum:
        raise ValueError(f"{name} must be at most {maximum}")
    return number


def _flag(value: Any, name: str) -> bool:
    """严格布尔。

    这里不用 bool(value)：YAML 里写成字符串 "false" 会被它判成真，
    而这个开关一旦误开，上报的就是把昵称当 userid 解析的结果。
    """

    if not isinstance(value, bool):
        raise ValueError(f"{name} must be true or false")
    return value


def _unit_float(value: Any, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not 0.0 <= number <= 1.0:
        raise ValueError(f"{name} must be between 0 and 1")
    return number


def _ocr_resolution(value: Any) -> tuple[int, int] | str:
    if isinstance(value, str):
        text = value.strip().lower()
        if text == "auto":
            return "auto"
        match = re.fullmatch(r"([1-9]\d*)\s*x\s*([1-9]\d*)", text)
        if match is not None:
            return int(match.group(1)), int(match.group(2))
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        return (
            _integer(value[0], "roster.ocr.resolution[0]", minimum=1),
            _integer(value[1], "roster.ocr.resolution[1]", minimum=1),
        )
    elif isinstance(value, dict) and set(value) == {"width", "height"}:
        return (
            _integer(
                value["width"],
                "roster.ocr.resolution.width",
                minimum=1,
            ),
            _integer(
                value["height"],
                "roster.ocr.resolution.height",
                minimum=1,
            ),
        )
    raise ValueError(
        "roster.ocr.resolution must be 'auto', 'WIDTHxHEIGHT', "
        "[width, height], or {width, height}"
    )


def _ocr_ui_scale(value: Any) -> int | str:
    if isinstance(value, str):
        text = value.strip().lower()
        if text == "auto":
            return "auto"
        if text.endswith("%"):
            text = text[:-1].strip()
        if text.isdecimal():
            value = int(text)
    scale = _bounded_integer(
        value,
        "roster.ocr.ui_scale",
        minimum=25,
        maximum=400,
    )
    return scale


def _default_data_dir() -> Path:
    root = os.environ.get("LOCALAPPDATA")
    return Path(root) / "WTInsightsCompanion" if root else Path.cwd() / ".companion"


def _config_path(
    value: Any,
    *,
    config_path: Path,
    name: str,
) -> Path | None:
    if value in (None, ""):
        return None
    if not isinstance(value, (str, Path)):
        raise ValueError(f"{name} must be a path")
    path = Path(str(value)).expanduser()
    if not path.is_absolute():
        path = config_path.parent / path
    return path


def load_settings(path: str | Path) -> CompanionSettings:
    config_path = Path(path).resolve()
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8-sig")) or {}
    except FileNotFoundError as exc:
        raise ValueError(f"config file does not exist: {config_path}") from exc
    if not isinstance(raw, dict):
        raise ValueError("config root must be an object")

    server = _object(raw.get("server"), "server")
    wt8111 = _object(raw.get("wt8111"), "wt8111")
    roster = _object(raw.get("roster"), "roster")
    ocr = _object(roster.get("ocr"), "roster.ocr")
    poll = _object(raw.get("poll"), "poll")
    local = _object(raw.get("local"), "local")

    roster_provider = str(roster.get("provider", "file")).strip().lower()
    if roster_provider not in {"file", "ocr"}:
        raise ValueError("roster.provider must be 'file' or 'ocr'")

    roster_path = Path(roster.get("file", "roster.json"))
    if not roster_path.is_absolute():
        roster_path = config_path.parent / roster_path
    calibration_path = _config_path(
        ocr.get("calibration_file"),
        config_path=config_path,
        name="roster.ocr.calibration_file",
    )
    calibration_values = ocr.get("calibration_files", [])
    if calibration_values is None:
        calibration_values = []
    if not isinstance(calibration_values, list):
        raise ValueError("roster.ocr.calibration_files must be an array")
    calibration_paths = tuple(
        path
        for index, value in enumerate(calibration_values)
        if (
            path := _config_path(
                value,
                config_path=config_path,
                name=f"roster.ocr.calibration_files[{index}]",
            )
        )
        is not None
    )
    calibration_dir = _config_path(
        ocr.get("calibration_dir"),
        config_path=config_path,
        name="roster.ocr.calibration_dir",
    )
    if (
        roster_provider == "ocr"
        and calibration_path is None
        and not calibration_paths
        and calibration_dir is None
    ):
        raise ValueError(
            "roster.ocr.calibration_file is required (or use "
            "calibration_files/calibration_dir) when roster.provider is 'ocr'"
        )
    ui_profile = str(ocr.get("ui_profile", "auto")).strip()
    if not ui_profile:
        raise ValueError("roster.ocr.ui_profile cannot be empty")
    ui_scale = _ocr_ui_scale(ocr.get("ui_scale", "auto"))
    resolution = _ocr_resolution(ocr.get("resolution", "auto"))
    monitor_value = ocr.get("monitor", "auto")
    monitor: int | str
    if isinstance(monitor_value, str) and monitor_value.strip().lower() == "auto":
        monitor = "auto"
    else:
        monitor = _integer(
            monitor_value, "roster.ocr.monitor", minimum=1
        )

    battle = _object(ocr.get("battle"), "roster.ocr.battle")
    battle_domain = str(battle.get("domain", "unknown")).strip().lower()
    battle_mode = str(battle.get("mode", "unknown")).strip().lower()
    if battle_domain not in DOMAINS:
        raise ValueError(f"unsupported roster.ocr.battle.domain: {battle_domain!r}")
    if battle_mode not in MODES:
        raise ValueError(f"unsupported roster.ocr.battle.mode: {battle_mode!r}")
    scoreboard_key, scoreboard_virtual_key = parse_hotkey(
        ocr.get("scoreboard_key", "tab")
    )

    data_path = Path(local.get("data_dir", _default_data_dir()))
    if not data_path.is_absolute():
        data_path = config_path.parent / data_path

    return CompanionSettings(
        server_base_url=str(server.get("base_url", "http://127.0.0.1:8010")),
        token_env=str(server.get("token_env", "WT_COMPANION_TOKEN")),
        wt8111_base_url=str(wt8111.get("base_url", "http://127.0.0.1:8111")),
        roster_file=roster_path,
        data_dir=data_path,
        open_viewer=bool(local.get("open_viewer", True)),
        idle_interval_seconds=_positive_float(
            poll.get("idle_interval_seconds", 2), "poll.idle_interval_seconds"
        ),
        active_interval_seconds=_positive_float(
            poll.get("active_interval_seconds", 1), "poll.active_interval_seconds"
        ),
        request_timeout_seconds=_positive_float(
            poll.get("request_timeout_seconds", 0.75),
            "poll.request_timeout_seconds",
        ),
        heartbeat_interval_seconds=_positive_float(
            poll.get("heartbeat_interval_seconds", 10),
            "poll.heartbeat_interval_seconds",
        ),
        detector=DetectorSettings(
            start_confirmations=int(poll.get("start_confirmations", 3)),
            inactive_end_grace_seconds=float(
                poll.get("inactive_end_grace_seconds", 10)
            ),
            offline_end_grace_seconds=float(
                poll.get("offline_end_grace_seconds", 20)
            ),
        ),
        server_request_timeout_seconds=_positive_float(
            server.get("request_timeout_seconds", 10),
            "server.request_timeout_seconds",
        ),
        roster_provider=roster_provider,
        ocr=OcrRuntimeSettings(
            calibration_file=calibration_path,
            calibration_files=calibration_paths,
            calibration_dir=calibration_dir,
            ui_profile=ui_profile,
            ui_scale=ui_scale,
            resolution=resolution,
            monitor=monitor,
            required_consecutive=_integer(
                ocr.get("required_consecutive", 2),
                "roster.ocr.required_consecutive",
                minimum=2,
            ),
            similarity_threshold=_unit_float(
                ocr.get("similarity_threshold", 0.88),
                "roster.ocr.similarity_threshold",
            ),
            scoreboard_shows_userid=_flag(
                ocr.get("scoreboard_shows_userid", False),
                "roster.ocr.scoreboard_shows_userid",
            ),
            min_confidence=_unit_float(
                ocr.get("min_confidence", 0.50),
                "roster.ocr.min_confidence",
            ),
            auto_required_consecutive=_integer(
                ocr.get("auto_required_consecutive", 2),
                "roster.ocr.auto_required_consecutive",
                minimum=2,
            ),
            auto_min_rows_per_side=_bounded_integer(
                ocr.get("auto_min_rows_per_side", 8),
                "roster.ocr.auto_min_rows_per_side",
                minimum=1,
                maximum=32,
            ),
            auto_min_score_margin=_positive_float(
                ocr.get("auto_min_score_margin", 4.0),
                "roster.ocr.auto_min_score_margin",
            ),
            battle_domain=battle_domain,
            battle_mode=battle_mode,
            scoreboard_key=scoreboard_key,
            scoreboard_virtual_key=scoreboard_virtual_key,
        ),
    )

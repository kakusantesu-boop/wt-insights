from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from .config import CompanionSettings
from .hotkeys import parse_hotkey

OVERRIDE_FILENAME = "dashboard-settings.json"
ALLOWED_KEYS = {
    "version",
    "resolution",
    "ui_scale",
    "monitor",
    "scoreboard_key",
    "scoreboard_shows_userid",
}


def override_path(settings: CompanionSettings) -> Path:
    return settings.data_dir / OVERRIDE_FILENAME


def _integer(
    value: Any,
    name: str,
    *,
    minimum: int,
    maximum: int,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须是整数")
    if not minimum <= value <= maximum:
        raise ValueError(
            f"{name} 必须在 {minimum} 到 {maximum} 之间"
        )
    return value


def validate_dashboard_settings(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("设置内容必须是对象")
    if set(value) - ALLOWED_KEYS:
        raise ValueError("设置内容包含不支持的字段")
    required = {
        "resolution",
        "ui_scale",
        "monitor",
        "scoreboard_key",
    }
    if not required.issubset(value):
        raise ValueError("设置内容缺少必填字段")
    if value.get("version", 1) != 1:
        raise ValueError("不支持的本机设置版本")

    resolution_value = value["resolution"]
    if (
        isinstance(resolution_value, str)
        and resolution_value.casefold() == "auto"
    ):
        resolution: str | list[int] = "auto"
    elif (
        isinstance(resolution_value, (list, tuple))
        and len(resolution_value) == 2
    ):
        resolution = [
            _integer(
                resolution_value[0],
                "分辨率宽度",
                minimum=640,
                maximum=16384,
            ),
            _integer(
                resolution_value[1],
                "分辨率高度",
                minimum=480,
                maximum=8640,
            ),
        ]
    elif (
        isinstance(resolution_value, dict)
        and set(resolution_value) == {"width", "height"}
    ):
        resolution = [
            _integer(
                resolution_value["width"],
                "分辨率宽度",
                minimum=640,
                maximum=16384,
            ),
            _integer(
                resolution_value["height"],
                "分辨率高度",
                minimum=480,
                maximum=8640,
            ),
        ]
    else:
        raise ValueError("分辨率必须为自动或手动宽高")

    scale_value = value["ui_scale"]
    if isinstance(scale_value, str) and scale_value.casefold() == "auto":
        ui_scale: str | int = "auto"
    else:
        ui_scale = _integer(
            scale_value,
            "OCR 比例档",
            minimum=75,
            maximum=100,
        )
        if ui_scale not in {75, 100}:
            raise ValueError("OCR 比例档只支持自动、75% 或 100%")

    monitor_value = value["monitor"]
    if isinstance(monitor_value, str) and monitor_value.casefold() == "auto":
        monitor: str | int = "auto"
    else:
        monitor = _integer(
            monitor_value,
            "显示器编号",
            minimum=1,
            maximum=64,
        )

    scoreboard_key, _ = parse_hotkey(value["scoreboard_key"])
    # 老的覆盖文件里没有这一项，缺省按关处理；但写了就必须是真布尔 ——
    # 字符串 "false" 被当成真会让客户端把昵称当 userid 解析
    shows_userid = value.get("scoreboard_shows_userid", False)
    if not isinstance(shows_userid, bool):
        raise ValueError("计分板数字 ID 开关必须是 true 或 false")
    return {
        "version": 1,
        "resolution": resolution,
        "ui_scale": ui_scale,
        "monitor": monitor,
        "scoreboard_key": scoreboard_key,
        "scoreboard_shows_userid": shows_userid,
    }


def _settings_values(settings: CompanionSettings) -> dict[str, Any]:
    resolution = settings.ocr.resolution
    return {
        "version": 1,
        "resolution": (
            list(resolution)
            if isinstance(resolution, tuple)
            else resolution
        ),
        "ui_scale": settings.ocr.ui_scale,
        "monitor": settings.ocr.monitor,
        "scoreboard_key": settings.ocr.scoreboard_key,
        "scoreboard_shows_userid": settings.ocr.scoreboard_shows_userid,
    }


def _apply_values(
    settings: CompanionSettings,
    values: dict[str, Any],
) -> CompanionSettings:
    scoreboard_key, virtual_key = parse_hotkey(
        values["scoreboard_key"]
    )
    resolution = values["resolution"]
    return replace(
        settings,
        ocr=replace(
            settings.ocr,
            resolution=(
                tuple(resolution)
                if isinstance(resolution, list)
                else resolution
            ),
            ui_scale=values["ui_scale"],
            monitor=values["monitor"],
            scoreboard_key=scoreboard_key,
            scoreboard_virtual_key=virtual_key,
            scoreboard_shows_userid=values["scoreboard_shows_userid"],
        ),
    )


def load_override(settings: CompanionSettings) -> dict[str, Any] | None:
    path = override_path(settings)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"本机设置文件无效：{path}") from exc
    return validate_dashboard_settings(raw)


def apply_local_override(settings: CompanionSettings) -> CompanionSettings:
    values = load_override(settings)
    if values is None:
        return settings
    return _apply_values(settings, values)


def reset_local_override(
    settings: CompanionSettings,
) -> tuple[Path, bool]:
    """Remove only the exact local dashboard override file."""

    path = override_path(settings).absolute()
    try:
        path.unlink()
    except FileNotFoundError:
        return path, False
    return path, True


def _physical_monitors() -> tuple[tuple[int, int, int], ...]:
    from .ocr import physical_monitor_resolutions

    return physical_monitor_resolutions()


class LocalSettingsStore:
    """Validated, atomic, credential-free next-start overrides."""

    def __init__(
        self,
        settings: CompanionSettings,
        *,
        monitor_provider: (
            Callable[[], tuple[tuple[int, int, int], ...]]
        ) = _physical_monitors,
    ) -> None:
        self.settings = settings
        self.path = override_path(settings)
        self.monitor_provider = monitor_provider
        self._lock = threading.RLock()
        self._values = _settings_values(settings)
        self._restart_required = False

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "values": json.loads(
                    json.dumps(self._values, ensure_ascii=False)
                ),
                "restart_required": self._restart_required,
                "applies": "next_start",
            }

    def _validate_ocr_constructible(
        self,
        values: dict[str, Any],
    ) -> None:
        if self.settings.roster_provider != "ocr":
            return
        prospective = _apply_values(self.settings, values)
        from .ocr import derive_layouts_for_resolution
        from .provider_factory import load_scoreboard_layouts

        reference_layouts = load_scoreboard_layouts(prospective.ocr)
        monitors = tuple(self.monitor_provider())
        if not monitors:
            raise ValueError("未检测到可用的物理显示器")
        by_index = {
            index: (width, height)
            for index, width, height in monitors
        }
        selected_monitor = prospective.ocr.monitor
        if isinstance(selected_monitor, int):
            if selected_monitor not in by_index:
                available = "、".join(
                    str(index) for index in sorted(by_index)
                )
                raise ValueError(
                    f"显示器 {selected_monitor} 不存在；"
                    f"当前可用编号：{available or '无'}"
                )
            dimensions = (by_index[selected_monitor],)
        else:
            dimensions = tuple(by_index.values())

        requested = prospective.ocr.resolution
        if isinstance(requested, tuple):
            if not derive_layouts_for_resolution(
                reference_layouts,
                *requested,
            ):
                raise ValueError(
                    f"现有校准无法派生 {requested[0]}x"
                    f"{requested[1]} / {prospective.ocr.ui_scale}% "
                    "的 OCR 配置"
                )
            dimensions = tuple(
                item for item in dimensions if item == requested
            )
        candidates = tuple(
            dimensions_item
            for dimensions_item in dimensions
            if derive_layouts_for_resolution(
                reference_layouts,
                *dimensions_item,
            )
        )
        if not candidates:
            raise ValueError(
                "所选分辨率、OCR 比例档和物理显示器"
                "没有可安全构造的校准组合"
            )

    def update(self, value: Any) -> dict[str, Any]:
        normalized = validate_dashboard_settings(value)
        self._validate_ocr_constructible(normalized)
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{OVERRIDE_FILENAME}.",
                suffix=".tmp",
                dir=self.path.parent,
            )
            temporary = Path(temporary_name)
            try:
                with os.fdopen(
                    descriptor, "w", encoding="utf-8"
                ) as handle:
                    json.dump(
                        normalized,
                        handle,
                        ensure_ascii=False,
                        indent=2,
                        sort_keys=True,
                    )
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, self.path)
            finally:
                try:
                    temporary.unlink()
                except FileNotFoundError:
                    pass
            self._values = normalized
            self._restart_required = True
            return self.snapshot()

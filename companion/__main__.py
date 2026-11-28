from __future__ import annotations

import argparse
import json
import logging
from datetime import datetime
from pathlib import Path

from .config import load_settings
from .i18n import user_text
from .local_settings import apply_local_override, reset_local_override
from .provider_factory import build_roster_provider
from .recorder import record
from .roster import FileRosterProvider
from .service import CompanionService
from .wt8111 import Wt8111Client


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m companion")
    parser.add_argument("--verbose", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help=user_text(
        "监测 8111 并维护实时对局",
        "Watch 8111 and upload live matches",
        "Следить за 8111 и отправлять данные текущих боёв",
    ))
    run.add_argument("--config", default="companion.yaml")

    reset_settings = commands.add_parser(
        "reset-local-settings",
        help=user_text(
            "只删除本机 dashboard 设置覆盖，恢复 YAML 配置",
            "Reset local overrides to the YAML configuration",
            "Сбросить локальные настройки до значений из YAML",
        ),
    )
    reset_settings.add_argument("--config", default="companion.yaml")

    probe = commands.add_parser("probe", help=user_text(
        "读取一次 8111 状态",
        "Read the current 8111 status",
        "Проверить текущее состояние 8111",
    ))
    probe.add_argument("--base-url", default="http://127.0.0.1:8111")
    probe.add_argument("--timeout", type=float, default=0.75)
    probe.add_argument("--raw", action="store_true")

    recorder = commands.add_parser("record", help=user_text(
        "录制 8111 时序样本",
        "Record a sequence of 8111 samples",
        "Записать последовательность ответов 8111",
    ))
    recorder.add_argument("--base-url", default="http://127.0.0.1:8111")
    recorder.add_argument("--timeout", type=float, default=0.75)
    recorder.add_argument("--interval", type=float, default=1.0)
    recorder.add_argument("--duration", type=float)
    recorder.add_argument("--output")

    validate = commands.add_parser("validate-roster", help=user_text(
        "校验名单 JSON",
        "Validate a roster JSON file",
        "Проверить файл составов JSON",
    ))
    validate.add_argument("path")

    validate_ocr = commands.add_parser(
        "validate-ocr",
        help=user_text(
            "只校验 OCR 配置和坐标，不截图、不连接 8111/VPS",
            "Validate OCR configuration and coordinates offline",
            "Проверить настройки и координаты OCR без сети",
        ),
    )
    validate_ocr.add_argument("--config", default="companion.yaml")

    ocr_image = commands.add_parser(
        "ocr-image",
        help=user_text(
            "对已有本地图片做离线 OCR（不截图、不联网）",
            "Run offline OCR on an existing image",
            "Распознать существующее изображение без сети",
        ),
    )
    ocr_image.add_argument("--image", required=True)
    ocr_image.add_argument("--calibration", required=True)
    ocr_image.add_argument("--min-confidence", type=float, default=0.50)
    ocr_image.add_argument(
        "--allow-edge-resize",
        action="store_true",
        help=user_text(
            "仅允许把相差不超过 2 像素的剪贴板图片缩回校准尺寸",
            "Resize clipboard images within 2 pixels of the calibrated dimensions",
            "Привести снимок к размеру калибровки при разнице не более 2 пикселей",
        ),
    )

    capture = commands.add_parser(
        "capture-scoreboard",
        help=user_text(
            "显式截取一张本地计分板校准图（不会上传）",
            "Save a local screenshot for calibration",
            "Сохранить локальный снимок для калибровки",
        ),
    )
    capture.add_argument("--output", required=True)
    capture.add_argument("--monitor", type=int, default=1)
    capture.add_argument(
        "--confirm-private-screen",
        action="store_true",
        required=True,
        help=user_text(
            "确认截图可能包含屏幕上的私人信息",
            "Confirm that the screenshot may include private information",
            "Подтвердить, что на снимке могут быть личные данные",
        ),
    )
    return parser


def main() -> int:
    parser = _parser()
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.command == "probe":
        sample = Wt8111Client(
            args.base_url, timeout_seconds=args.timeout
        ).poll()
        payload = sample.summary()
        if args.raw:
            payload["raw"] = sample.raw
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if sample.accessible else 2

    if args.command == "record":
        output = args.output or (
            Path("data")
            / "8111-recordings"
            / f"{datetime.now():%Y%m%d-%H%M%S}.ndjson"
        )
        print(user_text(
            "注意：录制文件可能含战局信息；分享前请先检查并脱敏。",
            "The recording may contain match data. Check and redact it before sharing.",
            "Запись может содержать данные боя. Перед отправкой проверьте её и удалите личные данные.",
        ))
        try:
            count = record(
                Wt8111Client(args.base_url, timeout_seconds=args.timeout),
                output,
                interval_seconds=args.interval,
                duration_seconds=args.duration,
            )
        except KeyboardInterrupt:
            print(user_text("\n录制已停止。", "\nRecording stopped.", "\nЗапись остановлена."))
            return 130
        print(user_text(
            "已写入 {count} 条样本：{path}",
            "Recorded {count} samples in {path}",
            "Записано образцов: {count}. Файл: {path}",
        ).format(count=count, path=Path(output).resolve()))
        return 0

    if args.command == "reset-local-settings":
        try:
            settings = load_settings(args.config)
            path, removed = reset_local_override(settings)
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).error(
                user_text(
                    "本机设置重置失败：%s",
                    "Could not reset local settings: %s",
                    "Не удалось сбросить локальные настройки: %s",
                ),
                exc,
            )
            return 2
        if removed:
            print(user_text(
                "已删除本机设置：{path}",
                "Removed local settings at {path}",
                "Локальные настройки удалены: {path}",
            ).format(path=path))
        else:
            print(user_text(
                "本机设置不存在，无需删除：{path}",
                "No local settings file at {path}",
                "Файл локальных настроек не найден: {path}",
            ).format(path=path))
        return 0

    if args.command == "validate-roster":
        snapshot = FileRosterProvider(args.path).poll()
        assert snapshot is not None
        print(
            json.dumps(
                {
                    "ok": True,
                    "hash": snapshot.content_hash,
                    "battle": snapshot.battle,
                    "friendly": len(snapshot.teams["friendly"]),
                    "enemy": len(snapshot.teams["enemy"]),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "validate-ocr":
        from .ocr import (
            derive_layouts_for_resolution,
            physical_monitor_resolutions,
        )
        from .provider_factory import load_scoreboard_layouts

        try:
            settings = load_settings(args.config)
            layouts = load_scoreboard_layouts(settings.ocr)
            monitors = physical_monitor_resolutions()
            if isinstance(settings.ocr.monitor, int):
                monitors = tuple(
                    item
                    for item in monitors
                    if item[0] == settings.ocr.monitor
                )
                if not monitors:
                    raise ValueError(
                        f"physical monitor {settings.ocr.monitor} "
                        "does not exist"
                    )
            monitor_candidates = []
            for index, width, height in monitors:
                if (
                    settings.ocr.resolution != "auto"
                    and settings.ocr.resolution != (width, height)
                ):
                    candidates = ()
                else:
                    candidates = derive_layouts_for_resolution(
                        layouts,
                        width,
                        height,
                    )
                monitor_candidates.append(
                    {
                        "index": index,
                        "actual_resolution": [width, height],
                        "candidate_profiles": [
                            {
                                "profile": layout.profile_name,
                                "ui_scale_percent": (
                                    layout.ui_scale_percent
                                ),
                            }
                            for layout in candidates
                        ],
                    }
                )
            candidate_resolutions = sorted(
                {
                    tuple(item["actual_resolution"])
                    for item in monitor_candidates
                    if item["candidate_profiles"]
                }
            )
            if not candidate_resolutions:
                raise ValueError(
                    "no physical monitor resolution has a safely "
                    "derivable OCR profile"
                )
        except (OSError, RuntimeError, ValueError) as exc:
            logging.getLogger(__name__).error(user_text(
                "OCR 配置无效：%s",
                "Invalid OCR configuration: %s",
                "Недопустимая конфигурация OCR: %s",
            ), exc)
            return 2
        profiles = [
            {
                "profile": layout.profile_name,
                "reference_resolution": [
                    layout.expected_width,
                    layout.expected_height,
                ],
                "ui_scale_percent": layout.ui_scale_percent,
                "scaling": {
                    "mode": layout.scaling_mode,
                    "anchor": layout.scaling_anchor,
                    "min_factor": layout.scaling_min_factor,
                    "max_factor": layout.scaling_max_factor,
                },
                "left_side": layout.left_side,
                "left_rows": len(layout.left_slots),
                "right_side": layout.right_side,
                "right_rows": len(layout.right_slots),
            }
            for layout in layouts
        ]
        print(
            json.dumps(
                {
                    "ok": True,
                    "ui_profile": settings.ocr.ui_profile,
                    "ui_scale": settings.ocr.ui_scale,
                    "resolution": settings.ocr.resolution,
                    "monitor": settings.ocr.monitor,
                    "candidate_resolutions": [
                        list(dimensions)
                        for dimensions in candidate_resolutions
                    ],
                    "physical_monitors": monitor_candidates,
                    "profiles": profiles,
                    "screen_capture": False,
                    "network": False,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "ocr-image":
        from .offline_ocr import recognize_image_rows
        from .provider_factory import load_scoreboard_layout

        try:
            layout = load_scoreboard_layout(args.calibration)
            result = recognize_image_rows(
                args.image,
                layout,
                min_confidence=args.min_confidence,
                allow_edge_resize=args.allow_edge_resize,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            logging.getLogger(__name__).error(user_text(
                "离线 OCR 失败：%s",
                "Offline OCR failed: %s",
                "Не удалось выполнить распознавание без сети: %s",
            ), exc)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "capture-scoreboard":
        from .screen_capture import ScreenCaptureError, capture_monitor_png

        print(
            user_text(
                "即将截取所选显示器的完整画面。请关闭通知和私人窗口。图片仅保存在本机。",
                "The full selected display will be captured. Close notifications and private windows. The image stays on this computer.",
                "Будет сделан снимок всего выбранного экрана. Закройте уведомления и окна с личными данными. Снимок останется на этом компьютере.",
            )
        )
        try:
            output = capture_monitor_png(args.output, monitor=args.monitor)
        except ScreenCaptureError as exc:
            logging.getLogger(__name__).error("%s", exc)
            return 2
        print(user_text(
            "已保存本地校准图：{path}",
            "Saved the calibration image to {path}",
            "Калибровочный снимок сохранён: {path}",
        ).format(path=output))
        return 0

    try:
        settings = apply_local_override(load_settings(args.config))
        if not settings.token or not settings.token.strip():
            logging.getLogger(__name__).error(
                user_text(
                    "环境变量 %s 未设置。Companion 启动前需要设备令牌。",
                    "Set the device token in the %s environment variable before starting Companion.",
                    "Перед запуском Companion укажите токен устройства в переменной окружения %s.",
                ),
                settings.token_env,
            )
            return 2
        provider = build_roster_provider(settings)
    except (OSError, RuntimeError, ValueError) as exc:
        logging.getLogger(__name__).error(user_text(
            "Companion 配置无效：%s",
            "Invalid Companion configuration: %s",
            "Недопустимая конфигурация Companion: %s",
        ), exc)
        return 2
    try:
        CompanionService(settings, provider=provider).run()
    except KeyboardInterrupt:
        print(user_text("\n本机 Companion 已停止。", "\nLocal Companion stopped.", "\nЛокальный Companion остановлен."))
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

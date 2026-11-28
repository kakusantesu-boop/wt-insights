from __future__ import annotations

import importlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .ocr import (
    CapturedFrame,
    MultiScriptRecognitionBackend,
    OcrDependencyError,
    OcrError,
    ScoreboardLayout,
    clean_nickname,
)


def load_image_frame(path: str | Path) -> CapturedFrame:
    """Load an explicitly supplied local image without accessing the screen."""

    image_path = Path(path).resolve()
    try:
        numpy = importlib.import_module("numpy")
        cv2 = importlib.import_module("cv2")
    except (ImportError, ModuleNotFoundError) as exc:
        raise OcrDependencyError(
            "offline OCR requires the local OCR dependencies; run "
            "pip install -r requirements-ocr.txt"
        ) from exc
    try:
        encoded = numpy.fromfile(str(image_path), dtype=numpy.uint8)
        image = cv2.imdecode(encoded, cv2.IMREAD_UNCHANGED)
    except FileNotFoundError as exc:
        raise OcrError(f"image does not exist: {image_path}") from exc
    except Exception as exc:  # noqa: BLE001 - normalize optional image backend
        raise OcrError(f"cannot read image {image_path}: {exc}") from exc
    if image is None or getattr(image, "ndim", None) not in {2, 3}:
        raise OcrError(f"image is invalid or unsupported: {image_path}")
    if image.ndim == 2:
        image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    height, width = image.shape[:2]
    return CapturedFrame(
        payload=image,
        width=int(width),
        height=int(height),
        captured_at=datetime.now(timezone.utc),
    )


def recognize_image_rows(
    path: str | Path,
    layout: ScoreboardLayout,
    *,
    min_confidence: float = 0.0,
    recognizer: Any | None = None,
    allow_edge_resize: bool = False,
) -> dict[str, Any]:
    """Recognize every calibrated row in one existing image."""

    frame = load_image_frame(path)
    resized_from: list[int] | None = None
    if (
        allow_edge_resize
        and layout.expected_width is not None
        and layout.expected_height is not None
        and (frame.width, frame.height)
        != (layout.expected_width, layout.expected_height)
        and abs(frame.width - layout.expected_width) <= 2
        and abs(frame.height - layout.expected_height) <= 2
    ):
        cv2 = importlib.import_module("cv2")
        resized_from = [frame.width, frame.height]
        image = cv2.resize(
            frame.payload,
            (layout.expected_width, layout.expected_height),
            interpolation=cv2.INTER_LINEAR,
        )
        frame = CapturedFrame(
            payload=image,
            width=layout.expected_width,
            height=layout.expected_height,
            captured_at=frame.captured_at,
        )
    layout.validate_frame(frame)
    backend = recognizer or MultiScriptRecognitionBackend()
    rows: dict[str, list[dict[str, Any]]] = {"friendly": [], "enemy": []}
    for slot in layout.iter_slots():
        result = backend.recognize(frame, slot)
        cleaned = clean_nickname(result.text) if result is not None else ""
        rows[slot.side].append(
            {
                "row": slot.row,
                "raw_text": result.text if result is not None else None,
                "name": cleaned or None,
                "confidence": (
                    round(float(result.confidence), 4)
                    if result is not None
                    else None
                ),
                "accepted": bool(
                    result is not None
                    and cleaned
                    and result.confidence >= min_confidence
                ),
            }
        )
    return {
        "image": str(Path(path).resolve()),
        "resolution": [frame.width, frame.height],
        "resized_from": resized_from,
        "profile": layout.profile_name,
        "min_confidence": min_confidence,
        "teams": rows,
    }

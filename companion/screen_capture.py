from __future__ import annotations

from pathlib import Path


class ScreenCaptureError(RuntimeError):
    pass


def capture_monitor_png(output: str | Path, *, monitor: int) -> Path:
    """Capture one explicit physical monitor to a local PNG.

    This function is only called by the dedicated CLI command. The live
    companion never writes screenshots to disk.
    """

    if isinstance(monitor, bool) or not isinstance(monitor, int) or monitor < 1:
        raise ScreenCaptureError(
            "monitor must be a physical monitor index starting at 1; "
            "monitor 0 (combined desktop) is forbidden"
        )
    output_path = Path(output).resolve()
    if output_path.suffix.lower() != ".png":
        raise ScreenCaptureError("output must use the .png extension")
    if output_path.exists():
        raise ScreenCaptureError(
            f"output already exists; choose a new path: {output_path}"
        )

    try:
        import mss
        import mss.tools
    except ImportError as exc:
        raise ScreenCaptureError(
            "screen capture requires the local OCR dependencies; run "
            "pip install -r requirements-ocr.txt"
        ) from exc

    try:
        with mss.MSS() as capture:
            monitors = capture.monitors
            if monitor >= len(monitors):
                raise ScreenCaptureError(
                    f"monitor {monitor} does not exist; available physical "
                    f"monitors: 1..{max(0, len(monitors) - 1)}"
                )
            screenshot = capture.grab(monitors[monitor])
            output_path.parent.mkdir(parents=True, exist_ok=True)
            mss.tools.to_png(
                screenshot.rgb,
                screenshot.size,
                output=str(output_path),
            )
    except ScreenCaptureError:
        raise
    except Exception as exc:  # noqa: BLE001 - normalize optional backend errors
        raise ScreenCaptureError(f"screen capture failed: {exc}") from exc
    return output_path

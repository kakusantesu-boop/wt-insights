from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from companion.screen_capture import ScreenCaptureError, capture_monitor_png


@pytest.mark.parametrize("monitor", [0, -1, True])
def test_capture_forbids_combined_or_invalid_monitor(
    tmp_path: Path, monitor
) -> None:
    with pytest.raises(ScreenCaptureError, match="physical monitor"):
        capture_monitor_png(tmp_path / "screen.png", monitor=monitor)


def test_capture_requires_png_without_loading_mss(tmp_path: Path) -> None:
    with pytest.raises(ScreenCaptureError, match=r"\.png"):
        capture_monitor_png(tmp_path / "screen.jpg", monitor=1)


def test_capture_never_overwrites_an_existing_image(tmp_path: Path) -> None:
    output = tmp_path / "screen.png"
    output.write_bytes(b"keep-me")

    with pytest.raises(ScreenCaptureError, match="already exists"):
        capture_monitor_png(output, monitor=1)

    assert output.read_bytes() == b"keep-me"


def test_explicit_capture_uses_only_selected_physical_monitor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple] = []
    shot = SimpleNamespace(rgb=b"pixels", size=(100, 50))

    class FakeMss:
        monitors = [
            {"left": 0, "top": 0, "width": 200, "height": 50},
            {"left": 0, "top": 0, "width": 100, "height": 50},
            {"left": 100, "top": 0, "width": 100, "height": 50},
        ]

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def grab(self, monitor):
            calls.append(("grab", monitor))
            return shot

    fake_mss = ModuleType("mss")
    fake_tools = ModuleType("mss.tools")
    fake_mss.MSS = FakeMss
    fake_mss.tools = fake_tools
    fake_tools.to_png = lambda rgb, size, *, output: calls.append(
        ("save", rgb, size, output)
    )
    monkeypatch.setitem(sys.modules, "mss", fake_mss)
    monkeypatch.setitem(sys.modules, "mss.tools", fake_tools)

    output = capture_monitor_png(tmp_path / "screen.png", monitor=2)

    assert output == (tmp_path / "screen.png").resolve()
    assert calls[0] == ("grab", FakeMss.monitors[2])
    assert calls[1] == ("save", b"pixels", (100, 50), str(output))

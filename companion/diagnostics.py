from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

MAX_REASON_LENGTH = 200


def _now_text() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _reason(value: Any) -> str | None:
    """Bound whatever we show the browser; diagnostics must not become a dump."""

    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:MAX_REASON_LENGTH]


def safe_viewer_url(viewer_url: Any, server_base_url: str) -> str | None:
    """Only hand the page a same-origin /live/m_… link on the configured VPS.

    The button is rendered from server-supplied data.  A server that returned
    ``javascript:`` or someone else's origin would otherwise get a click from a
    page that holds the local dashboard cookie.
    """

    if not isinstance(viewer_url, str) or not viewer_url:
        return None
    viewer = urlparse(viewer_url)
    server = urlparse(server_base_url)
    if (
        viewer.scheme != server.scheme
        or viewer.netloc != server.netloc
        or not viewer.path.startswith("/live/m_")
        or viewer.username
        or viewer.password
        or viewer.query
        or viewer.fragment
    ):
        return None
    return viewer_url


class CompanionDiagnostics:
    """What the client is doing, in the client's own words.

    This is the only payload the local page renders.  Everything in it is
    produced on this machine: no player nickname, no token, no VPS response
    body.  Match data itself lives on the VPS and is viewed there.
    """

    def __init__(self, *, server_base_url: str) -> None:
        self.server_base_url = server_base_url
        self._lock = threading.RLock()
        self._telemetry: dict[str, Any] = {
            "state": "offline",
            "accessible": False,
            "signals": [],
            "last_ok_at": None,
            "last_error": None,
        }
        self._roster: dict[str, Any] = {
            "recognized": 0,
            "friendly": 0,
            "enemy": 0,
            "revision": None,
            "updated_at": None,
            "last_error": None,
        }
        self._upload: dict[str, Any] = {
            "state": "idle",
            "session_id": None,
            "viewer_url": None,
            "last_ok_at": None,
            "last_error": None,
        }
        self._companion: dict[str, Any] = {
            "display_resolution": None,
            "ocr_profile": None,
            "ui_scale": "auto",
            "monitor": "auto",
            "scoreboard_key": "Tab",
            "selection_mode": "auto",
            "provider": None,
            "scoreboard_shows_userid": False,
        }

    # ------------------------------------------------------------ 8111 探测
    def note_telemetry(self, sample: Any, state: Any) -> None:
        with self._lock:
            accessible = bool(getattr(sample, "accessible", False))
            self._telemetry["state"] = getattr(state, "value", str(state))
            self._telemetry["accessible"] = accessible
            self._telemetry["signals"] = list(
                getattr(sample, "signals", ()) or ()
            )
            if accessible:
                self._telemetry["last_ok_at"] = _now_text()
                self._telemetry["last_error"] = None
            else:
                errors = getattr(sample, "errors", {}) or {}
                # 四个端点的报错通常同因，取一条即可说明「为什么连不上」
                self._telemetry["last_error"] = _reason(
                    next(iter(errors.values()), None)
                ) or "localhost:8111 无响应"

    # ------------------------------------------------------------ 名单采集
    def note_roster(self, snapshot: Any) -> None:
        with self._lock:
            teams = getattr(snapshot, "teams", None) or {}
            friendly = len(teams.get("friendly") or ())
            enemy = len(teams.get("enemy") or ())
            self._roster.update(
                recognized=friendly + enemy,
                friendly=friendly,
                enemy=enemy,
                revision=getattr(snapshot, "revision", None),
                updated_at=_now_text(),
                last_error=None,
            )

    def note_roster_error(self, error: Any) -> None:
        with self._lock:
            self._roster["last_error"] = _reason(error)

    def reset_roster(self) -> None:
        with self._lock:
            self._roster.update(
                recognized=0,
                friendly=0,
                enemy=0,
                revision=None,
                last_error=None,
            )

    # ------------------------------------------------------------ 上报状态
    def note_session(self, session_id: Any, viewer_url: Any) -> None:
        with self._lock:
            self._upload["session_id"] = (
                session_id if isinstance(session_id, str) else None
            )
            self._upload["viewer_url"] = safe_viewer_url(
                viewer_url, self.server_base_url
            )

    def clear_session(self) -> None:
        with self._lock:
            self._upload.update(session_id=None, viewer_url=None)

    def note_upload_ok(self) -> None:
        with self._lock:
            self._upload.update(
                state="ok", last_ok_at=_now_text(), last_error=None
            )

    def note_upload_retrying(self, error: Any) -> None:
        with self._lock:
            self._upload.update(state="retrying", last_error=_reason(error))

    def note_upload_failed(self, error: Any) -> None:
        with self._lock:
            self._upload.update(state="failed", last_error=_reason(error))

    # ------------------------------------------------------------ OCR 配置
    def set_companion_info(self, **values: Any) -> None:
        with self._lock:
            for key in self._companion:
                if key in values:
                    self._companion[key] = values[key]

    # ------------------------------------------------------------ 快照
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "schema": "wt-companion-diagnostics.v1",
                "generated_at": _now_text(),
                "server_base_url": self.server_base_url,
                # 列表另外拷一份：调用方会 json 序列化这个快照，而写入线程
                # 随时可能替换里面的元素
                "telemetry": {
                    **self._telemetry,
                    "signals": list(self._telemetry["signals"]),
                },
                "roster": dict(self._roster),
                "upload": dict(self._upload),
                "companion": {
                    **self._companion,
                    "display_resolution": (
                        list(self._companion["display_resolution"])
                        if isinstance(
                            self._companion["display_resolution"], list
                        )
                        else self._companion["display_resolution"]
                    ),
                },
            }

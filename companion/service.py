from __future__ import annotations

import logging
import queue
import threading
import time
import uuid
import webbrowser
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Callable

from . import __version__
from .api_client import CompanionApiClient, CompanionApiError
from .config import CompanionSettings
from .dashboard import LocalDashboardServer
from .detector import BattleDetector
from .diagnostics import CompanionDiagnostics, safe_viewer_url
from .local_settings import LocalSettingsStore
from .models import DetectionState
from .roster import FileRosterProvider, RosterError, RosterProvider, RosterSnapshot
from .state import LocalState, StoredSession, utc_now
from .wt8111 import Wt8111Client

logger = logging.getLogger(__name__)


class RemoteSessionWorker:
    """Serialize remote writes away from the latency-sensitive detector loop."""

    def __init__(
        self,
        client: CompanionApiClient,
        state: LocalState,
        *,
        diagnostics: CompanionDiagnostics | None = None,
        retry_seconds: float = 2.0,
    ) -> None:
        self.client = client
        self.state_store = state
        self.diagnostics = diagnostics
        self.retry_seconds = retry_seconds
        self.commands: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.thread = threading.Thread(
            target=self._run, name="wt-live-uploader", daemon=True
        )
        self.stored = state.load_session()
        if self.stored is not None and self.diagnostics is not None:
            self.diagnostics.note_session(
                self.stored.session_id, self.stored.viewer_url
            )
        self._pending_create: dict[str, Any] | None = None
        self._pending_roster: RosterSnapshot | None = None
        self._stop_requested = threading.Event()
        self._started = False

    @property
    def has_active_session(self) -> bool:
        return self.stored is not None

    def start(self) -> None:
        if not self._started:
            self.thread.start()
            self._started = True

    def submit_start(self, payload: dict[str, Any]) -> None:
        self.commands.put(("start", payload))

    def submit_roster(self, snapshot: RosterSnapshot) -> None:
        self.commands.put(("roster", snapshot))

    def submit_heartbeat(self) -> None:
        self.commands.put(("heartbeat", None))

    def submit_end(self) -> None:
        self.commands.put(("end", None))

    def stop(self, timeout: float = 15.0) -> None:
        if not self._started:
            return
        self._stop_requested.set()
        self.commands.put(("stop", None))
        self.thread.join(timeout=timeout)

    def _ensure_session(self) -> bool:
        if self.stored is not None:
            return True
        if self._pending_create is None:
            return False
        result = self.client.create_session(self._pending_create)
        session_id = result.get("session_id")
        viewer_url = result.get("viewer_url")
        if not isinstance(session_id, str) or not session_id.startswith("m_"):
            raise ValueError("live API create response has an invalid session_id")
        # 与控制台按钮共用同一把尺子：两处对「什么是可信的对局链接」分头判断，
        # 迟早会分叉成一处放行、另一处拦下
        if safe_viewer_url(viewer_url, self.client.base_url) is None:
            raise ValueError("live API create response has an unsafe viewer_url")
        self.stored = StoredSession(
            client_session_id=self._pending_create["client_session_id"],
            session_id=session_id,
            viewer_url=viewer_url,
            saved_at=utc_now(),
            roster_revision=0,
            roster_hash=None,
        )
        self.state_store.save_session(self.stored)
        logger.info("远端实时战局已建立：%s", session_id)
        if self.diagnostics is not None:
            self.diagnostics.note_session(session_id, viewer_url)
            self.diagnostics.note_upload_ok()
        # 不自动弹浏览器：本机控制台常驻，对局面板从那上面的按钮进。
        # 每开一局弹一个新标签页，比少一次点击更烦人。
        logger.info("对局面板：%s", viewer_url)
        return True

    def _forget_session(self, reason: str) -> None:
        """服务器说这局不存在了，本地就不该再抱着它。

        保留期清理会删对局，归属变化也会让旧会话不再属于自己。不清掉的话
        _ensure_session() 永远返回 True，客户端再也不会建新会话，而且
        state.json 让这个死结跨重启存活。
        """

        if self.stored is not None:
            logger.warning("远端已不存在该对局，丢弃本地会话：%s（%s）",
                           self.stored.session_id, reason)
        self.state_store.clear_session()
        self.stored = None
        self._pending_create = None
        self._pending_roster = None
        if self.diagnostics is not None:
            self.diagnostics.clear_session()

    def _flush_roster(self) -> bool:
        if self._pending_roster is None or not self._ensure_session():
            return False
        snapshot = self._pending_roster
        try:
            self.client.submit_roster(
                self.stored.session_id, snapshot.request_payload()
            )
        except CompanionApiError as exc:
            nonretryable = (
                exc.status_code is not None
                and 400 <= exc.status_code < 500
                and exc.status_code != 429
            )
            if not nonretryable:
                raise
            # A bad/obsolete revision must not poison every later heartbeat or
            # prevent the final end request from reaching the server.
            logger.error("名单被服务器拒绝，已隔离该 revision：%s", exc)
            self._pending_roster = None
            return False
        self.stored = replace(
            self.stored,
            saved_at=utc_now(),
            roster_revision=snapshot.revision,
            roster_hash=snapshot.content_hash,
        )
        self.state_store.save_session(self.stored)
        self._pending_roster = None
        if self.diagnostics is not None:
            self.diagnostics.note_upload_ok()
        return True

    def _execute(self, kind: str, value: Any) -> None:
        if kind == "start":
            if self.stored is None:
                self._pending_create = value
                self._ensure_session()
            return
        if kind == "roster":
            # Keep the latest snapshot until the server acknowledges it.
            self._pending_roster = value
            self._flush_roster()
            return
        if kind == "heartbeat":
            if self._ensure_session():
                self._flush_roster()
                self.client.heartbeat(self.stored.session_id)
                self.stored = replace(self.stored, saved_at=utc_now())
                self.state_store.save_session(self.stored)
                if self.diagnostics is not None:
                    self.diagnostics.note_upload_ok()
            return
        if kind == "end":
            if self._ensure_session():
                self._flush_roster()
                self.client.end_session(self.stored.session_id)
                logger.info("远端实时战局已结束：%s", self.stored.session_id)
                self.state_store.clear_session()
                if self.diagnostics is not None:
                    self.diagnostics.note_upload_ok()
            self.stored = None
            self._pending_create = None
            self._pending_roster = None
            if self.diagnostics is not None:
                self.diagnostics.clear_session()

    def _note_upload(self, state: str, kind: str, error: BaseException) -> None:
        if self.diagnostics is None:
            return
        reason = f"{kind}: {error}"
        if state == "retrying":
            self.diagnostics.note_upload_retrying(reason)
        else:
            self.diagnostics.note_upload_failed(reason)

    def _run(self) -> None:
        while True:
            kind, value = self.commands.get()
            try:
                if kind == "stop":
                    return
                while True:
                    try:
                        self._execute(kind, value)
                        break
                    except CompanionApiError as exc:
                        if exc.status_code == 404:
                            self._forget_session(kind)
                            self._note_upload("failed", kind, exc)
                            break
                        retryable = (
                            exc.status_code is None
                            or exc.status_code == 429
                            or exc.status_code >= 500
                        )
                        if not retryable:
                            logger.error("远端命令被服务器拒绝：%s: %s", kind, exc)
                            self._note_upload("failed", kind, exc)
                            break
                        logger.warning("远端命令暂时失败，稍后重试：%s: %s", kind, exc)
                        self._note_upload("retrying", kind, exc)
                        if self._stop_requested.wait(self.retry_seconds):
                            break
                    except Exception as exc:  # noqa: BLE001 - keep detector alive
                        logger.exception("远端命令执行失败：%s", kind)
                        self._note_upload("failed", kind, exc)
                        break
            finally:
                self.commands.task_done()


class CompanionService:
    def __init__(
        self,
        settings: CompanionSettings,
        *,
        telemetry: Wt8111Client | None = None,
        provider: RosterProvider | None = None,
        api: CompanionApiClient | None = None,
        dashboard: LocalDashboardServer | None = None,
        settings_store: LocalSettingsStore | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        sleeper: Callable[[float], None] = time.sleep,
        browser_open: Callable[[str], Any] = webbrowser.open,
    ) -> None:
        self.settings = settings
        self.clock = clock
        self.wall_clock = wall_clock
        self.sleeper = sleeper
        self.telemetry = telemetry or Wt8111Client(
            settings.wt8111_base_url,
            timeout_seconds=settings.request_timeout_seconds,
        )
        self.provider = provider or FileRosterProvider(settings.roster_file)
        self.local_state = LocalState(settings.data_dir)
        self.api = api or CompanionApiClient(
            settings.server_base_url, settings.token
        )
        self.diagnostics = CompanionDiagnostics(
            server_base_url=settings.server_base_url
        )
        self.remote = RemoteSessionWorker(
            self.api,
            self.local_state,
            diagnostics=self.diagnostics,
        )
        self.settings_store = settings_store or LocalSettingsStore(settings)
        self.dashboard = dashboard or LocalDashboardServer(
            self.diagnostics.snapshot,
            remote_base_url=settings.server_base_url,
            browser_open=browser_open,
            settings_provider=self.settings_store.snapshot,
            settings_updater=self.settings_store.update,
        )
        self.detector = BattleDetector(settings.detector)
        self.session_attached = self.remote.has_active_session
        self._provider_requires_live_confirmation = bool(
            getattr(self.provider, "requires_live_confirmation", False)
        )
        self._roster_poll_armed = not (
            self.session_attached
            and self._provider_requires_live_confirmation
        )
        self._recovery_positive_confirmations = 0
        if self.session_attached:
            self.detector.resume_active()
            assert self.remote.stored is not None
            self._begin_battle(
                revision=self.remote.stored.roster_revision,
                last_content_hash=self.remote.stored.roster_hash,
            )
        self._last_heartbeat = self.clock()
        self._last_roster_error: str | None = None
        self._candidate_at: float | None = None
        self._update_companion_info()

    def _selected_layout(self) -> Any | None:
        try:
            profile = getattr(self.provider, "selected_profile_name", None)
            layout = getattr(self.provider, "layout", None)
            if layout is not None and (
                profile is None
                or getattr(layout, "profile_name", None) == profile
            ):
                return layout
            if profile:
                for candidate in getattr(self.provider, "layouts", ()):
                    if getattr(candidate, "profile_name", None) == profile:
                        return candidate
        except Exception:  # noqa: BLE001 - diagnostics are optional
            return None
        return None

    def _update_companion_info(self) -> None:
        """Publish which OCR calibration actually took effect this run.

        The settings form says what the *next* start will use; this says what
        the current one picked.  When OCR reads nobody, the gap between the two
        is usually the answer.
        """

        layout = self._selected_layout()
        profile = (
            getattr(layout, "profile_name", None) if layout is not None else None
        )
        resolution: Any = None
        scale: Any = self.settings.ocr.ui_scale
        if layout is not None:
            width = getattr(layout, "expected_width", None)
            height = getattr(layout, "expected_height", None)
            if isinstance(width, int) and isinstance(height, int):
                resolution = [width, height]
            scale = getattr(layout, "ui_scale_percent", scale)
        elif isinstance(self.settings.ocr.resolution, tuple):
            resolution = list(self.settings.ocr.resolution)

        auto_values = (
            self.settings.ocr.ui_profile,
            self.settings.ocr.ui_scale,
            self.settings.ocr.resolution,
            self.settings.ocr.monitor,
        )
        auto = self.settings.roster_provider == "ocr" and any(
            isinstance(value, str) and value.casefold() == "auto"
            for value in auto_values
        )
        scoreboard_key = self.settings.ocr.scoreboard_key
        if scoreboard_key.casefold() == "tab":
            scoreboard_key = "Tab"
        self.diagnostics.set_companion_info(
            display_resolution=resolution,
            ocr_profile=profile,
            ui_scale=scale,
            monitor=self.settings.ocr.monitor,
            scoreboard_key=scoreboard_key,
            selection_mode="auto" if auto else "manual",
            provider=self.settings.roster_provider,
            scoreboard_shows_userid=self.settings.ocr.scoreboard_shows_userid,
        )

    def _begin_battle(
        self,
        *,
        revision: int = 0,
        minimum_mtime: float | None = None,
        last_content_hash: str | None = None,
    ) -> None:
        self.provider.begin_battle(
            revision=revision,
            minimum_mtime=minimum_mtime,
            last_content_hash=last_content_hash,
        )
        self._update_companion_info()

    def _create_payload(self, signals: list[str]) -> dict[str, Any]:
        return {
            "client_session_id": str(uuid.uuid4()),
            "device_id": self.local_state.device_id(),
            "companion_version": __version__,
            "detected_at": datetime.now(timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z"),
            "battle": {"domain": "unknown", "mode": "unknown"},
            "detection": {
                "source": "localhost:8111",
                "signals": signals[:16],
            },
        }

    def _poll_roster(self) -> None:
        try:
            snapshot = self.provider.poll()
            self._last_roster_error = None
        except RosterError as exc:
            message = str(exc)
            if message != self._last_roster_error:
                logger.warning("名单尚不可用：%s", message)
                self._last_roster_error = message
            self.diagnostics.note_roster_error(message)
            return
        finally:
            self._update_companion_info()
        if snapshot is not None:
            self.diagnostics.note_roster(snapshot)
            self.remote.submit_roster(snapshot)

    def run(self, *, max_polls: int | None = None) -> None:
        self.remote.start()
        polls = 0
        try:
            console_url = self.dashboard.start(
                open_browser=self.settings.open_viewer
            )
            logger.info("Companion 本机控制台：%s", console_url)
            while max_polls is None or polls < max_polls:
                now = self.clock()
                sample = self.telemetry.poll()
                if self.session_attached and not self._roster_poll_armed:
                    if sample.positive:
                        self._recovery_positive_confirmations += 1
                    else:
                        self._recovery_positive_confirmations = 0
                    if (
                        self._recovery_positive_confirmations
                        >= self.settings.detector.start_confirmations
                    ):
                        self._roster_poll_armed = True
                        logger.info(
                            "恢复会话已重新通过 8111 连续确认，允许名单采集"
                        )
                if (
                    self.detector.state
                    in {DetectionState.OFFLINE, DetectionState.IDLE}
                    and sample.positive
                ):
                    self._candidate_at = self.wall_clock()
                update = self.detector.feed(sample, now)
                self.diagnostics.note_telemetry(sample, update.state)
                if update.state != update.previous:
                    logger.info("8111 状态：%s → %s", update.previous, update.state)

                if update.started:
                    # Accept files produced while 8111 confirmation was in
                    # progress, but reject files left from before the first
                    # positive signal for this battle.
                    self._begin_battle(minimum_mtime=self._candidate_at)
                    signals = list(sample.signals) + list(sample.auxiliary_signals)
                    self.remote.submit_start(self._create_payload(signals))
                    self.session_attached = True
                    self._roster_poll_armed = True
                    self._recovery_positive_confirmations = 0
                    self._last_heartbeat = now
                    self._candidate_at = None
                elif update.state in {
                    DetectionState.OFFLINE,
                    DetectionState.IDLE,
                }:
                    self._candidate_at = None

                if (
                    self.session_attached
                    and self._roster_poll_armed
                    and self.detector.state
                    in {
                        DetectionState.ACTIVE,
                        DetectionState.ENDING,
                    }
                ):
                    self._poll_roster()
                    if (
                        now - self._last_heartbeat
                        >= self.settings.heartbeat_interval_seconds
                    ):
                        self.remote.submit_heartbeat()
                        self._last_heartbeat = now

                if update.ended and self.session_attached:
                    self.remote.submit_end()
                    self.session_attached = False
                    self.provider.reset()
                    self._roster_poll_armed = (
                        not self._provider_requires_live_confirmation
                    )
                    self._recovery_positive_confirmations = 0
                    self.diagnostics.reset_roster()
                    self._update_companion_info()

                polls += 1
                if max_polls is not None and polls >= max_polls:
                    break
                interval = (
                    self.settings.active_interval_seconds
                    if self.detector.state
                    in {
                        DetectionState.CANDIDATE,
                        DetectionState.ACTIVE,
                        DetectionState.ENDING,
                    }
                    else self.settings.idle_interval_seconds
                )
                self.sleeper(interval)
        finally:
            self.remote.stop()
            self.dashboard.stop()

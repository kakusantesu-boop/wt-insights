from __future__ import annotations

from dataclasses import dataclass

from .models import DetectionState, DetectorUpdate, ProbeSample


@dataclass
class DetectorSettings:
    start_confirmations: int = 3
    inactive_end_grace_seconds: float = 10.0
    offline_end_grace_seconds: float = 20.0

    def __post_init__(self) -> None:
        if self.start_confirmations < 1:
            raise ValueError("start_confirmations must be at least 1")
        if self.inactive_end_grace_seconds < 0:
            raise ValueError("inactive_end_grace_seconds cannot be negative")
        if self.offline_end_grace_seconds < 0:
            raise ValueError("offline_end_grace_seconds cannot be negative")


class BattleDetector:
    """Hysteresis around noisy 8111 telemetry.

    ``map_info`` is intentionally excluded from positive evidence.  In
    particular, a test drive or stale map response must not create a session
    by itself.
    """

    def __init__(self, settings: DetectorSettings | None = None) -> None:
        self.settings = settings or DetectorSettings()
        self.state = DetectionState.OFFLINE
        self._confirmations = 0
        self._inactive_since: float | None = None
        self._offline_since: float | None = None

    def resume_active(self) -> None:
        """Restore an unfinished local session after a companion restart."""

        self.state = DetectionState.ACTIVE
        self._confirmations = self.settings.start_confirmations
        self._inactive_since = None
        self._offline_since = None

    def feed(self, sample: ProbeSample, now: float) -> DetectorUpdate:
        previous = self.state
        started = False
        ended = False

        if self.state in (DetectionState.OFFLINE, DetectionState.IDLE):
            if sample.positive:
                self._confirmations = 1
                if self.settings.start_confirmations == 1:
                    self.state = DetectionState.ACTIVE
                    started = True
                else:
                    self.state = DetectionState.CANDIDATE
            else:
                self._confirmations = 0
                self.state = (
                    DetectionState.IDLE if sample.accessible else DetectionState.OFFLINE
                )

        elif self.state == DetectionState.CANDIDATE:
            if sample.positive:
                self._confirmations += 1
                if self._confirmations >= self.settings.start_confirmations:
                    self.state = DetectionState.ACTIVE
                    self._inactive_since = None
                    self._offline_since = None
                    started = True
            else:
                self._confirmations = 0
                self.state = (
                    DetectionState.IDLE if sample.accessible else DetectionState.OFFLINE
                )

        elif self.state == DetectionState.ACTIVE:
            if not sample.positive:
                self.state = DetectionState.ENDING
                self._inactive_since = now if sample.accessible else None
                self._offline_since = now if not sample.accessible else None

        elif self.state == DetectionState.ENDING:
            if sample.positive:
                self.state = DetectionState.ACTIVE
                self._inactive_since = None
                self._offline_since = None
            elif sample.accessible:
                self._offline_since = None
                if self._inactive_since is None:
                    self._inactive_since = now
                if (
                    now - self._inactive_since
                    >= self.settings.inactive_end_grace_seconds
                ):
                    self.state = DetectionState.IDLE
                    ended = True
            else:
                self._inactive_since = None
                if self._offline_since is None:
                    self._offline_since = now
                if (
                    now - self._offline_since
                    >= self.settings.offline_end_grace_seconds
                ):
                    self.state = DetectionState.OFFLINE
                    ended = True

        return DetectorUpdate(previous, self.state, started=started, ended=ended)

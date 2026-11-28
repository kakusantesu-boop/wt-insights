from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class DetectionState(str, Enum):
    OFFLINE = "offline"
    IDLE = "idle"
    CANDIDATE = "candidate"
    ACTIVE = "active"
    ENDING = "ending"


@dataclass(frozen=True)
class ProbeSample:
    """One observation of the localhost:8111 endpoints."""

    accessible: bool
    signals: tuple[str, ...] = ()
    auxiliary_signals: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)

    @property
    def positive(self) -> bool:
        return bool(self.signals)

    def summary(self) -> dict[str, Any]:
        return {
            "accessible": self.accessible,
            "positive": self.positive,
            "signals": list(self.signals),
            "auxiliary_signals": list(self.auxiliary_signals),
            "errors": self.errors,
        }


@dataclass(frozen=True)
class DetectorUpdate:
    previous: DetectionState
    state: DetectionState
    started: bool = False
    ended: bool = False

from __future__ import annotations

import importlib
import logging
import math
import re
import sys
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Any, Protocol, runtime_checkable

from nickname_text import nickname_key, normalize_nickname

from .roster import (
    SIDES,
    RosterError,
    RosterSnapshot,
    roster_hash,
    validate_roster,
)

logger = logging.getLogger(__name__)


class OcrError(RosterError):
    """Base error for OCR roster providers."""


class OcrConfigurationError(OcrError):
    """The capture/layout configuration is not safe to run."""


class OcrDependencyError(OcrError):
    """An optional capture or recognition dependency is unavailable."""


class OcrCaptureNotReady(OcrError):
    """The game/scoreboard visibility guard intentionally blocked capture."""


@dataclass(frozen=True)
class PixelRect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top


@dataclass(frozen=True)
class NormalizedRect:
    """A resolution-independent rectangle relative to the captured frame."""

    left: float
    top: float
    right: float
    bottom: float

    def __post_init__(self) -> None:
        values = (self.left, self.top, self.right, self.bottom)
        if any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            for value in values
        ):
            raise OcrConfigurationError(
                "normalized ROI coordinates must be finite numbers"
            )
        if not (
            0.0 <= float(self.left) < float(self.right) <= 1.0
            and 0.0 <= float(self.top) < float(self.bottom) <= 1.0
        ):
            raise OcrConfigurationError(
                "normalized ROI must satisfy 0 <= left < right <= 1 and "
                "0 <= top < bottom <= 1"
            )

    def to_pixels(self, width: int, height: int) -> PixelRect:
        if (
            isinstance(width, bool)
            or isinstance(height, bool)
            or not isinstance(width, int)
            or not isinstance(height, int)
            or width <= 0
            or height <= 0
        ):
            raise OcrError("captured frame dimensions must be positive integers")

        left = max(0, min(width - 1, math.floor(float(self.left) * width)))
        top = max(0, min(height - 1, math.floor(float(self.top) * height)))
        right = max(left + 1, min(width, math.ceil(float(self.right) * width)))
        bottom = max(top + 1, min(height, math.ceil(float(self.bottom) * height)))
        return PixelRect(left=left, top=top, right=right, bottom=bottom)


@dataclass(frozen=True)
class RowSlot:
    side: str
    row: int
    column: str
    roi: NormalizedRect

    def __post_init__(self) -> None:
        if self.side not in SIDES:
            raise OcrConfigurationError(f"unsupported roster side: {self.side!r}")
        if self.column not in {"left", "right"}:
            raise OcrConfigurationError("slot column must be 'left' or 'right'")
        if isinstance(self.row, bool) or not isinstance(self.row, int):
            raise OcrConfigurationError("slot row must be an integer")
        if not 0 <= self.row <= 31:
            raise OcrConfigurationError("slot row must be between 0 and 31")


@dataclass(frozen=True)
class ScoreboardLayout:
    """Fixed left/right nickname rows for one calibrated scoreboard profile.

    The default intentionally contains no guessed War Thunder coordinates.
    A caller must supply measured normalized rectangles and explicitly mark
    that profile as calibrated before capture is allowed.
    """

    calibrated: bool = False
    profile_name: str = "uncalibrated"
    expected_width: int | None = None
    expected_height: int | None = None
    left_side: str = "friendly"
    right_side: str = "enemy"
    left_slots: tuple[NormalizedRect, ...] = ()
    right_slots: tuple[NormalizedRect, ...] = ()
    ui_scale_percent: int | None = None
    scaling_mode: str = "exact"
    scaling_anchor: str = "top_left"
    scaling_min_factor: float = 1.0
    scaling_max_factor: float = 1.0

    def __post_init__(self) -> None:
        if not isinstance(self.calibrated, bool):
            raise OcrConfigurationError("layout calibrated flag must be boolean")
        if not isinstance(self.profile_name, str) or not self.profile_name.strip():
            raise OcrConfigurationError("layout profile_name cannot be empty")
        dimensions = (self.expected_width, self.expected_height)
        if (self.expected_width is None) != (self.expected_height is None):
            raise OcrConfigurationError(
                "layout expected_width and expected_height must be set together"
            )
        if any(
            value is not None
            and (
                isinstance(value, bool)
                or not isinstance(value, int)
                or value <= 0
            )
            for value in dimensions
        ):
            raise OcrConfigurationError(
                "layout expected dimensions must be positive integers"
            )
        if self.left_side not in SIDES or self.right_side not in SIDES:
            raise OcrConfigurationError(
                "layout sides must be 'friendly' and 'enemy'"
            )
        if self.left_side == self.right_side:
            raise OcrConfigurationError(
                "left and right scoreboard columns must map to different sides"
            )
        if len(self.left_slots) > 32 or len(self.right_slots) > 32:
            raise OcrConfigurationError(
                "a scoreboard column cannot contain more than 32 row slots"
            )
        if any(not isinstance(roi, NormalizedRect) for roi in self.left_slots):
            raise OcrConfigurationError(
                "left_slots must contain NormalizedRect values"
            )
        if any(not isinstance(roi, NormalizedRect) for roi in self.right_slots):
            raise OcrConfigurationError(
                "right_slots must contain NormalizedRect values"
            )
        if self.ui_scale_percent is not None and (
            isinstance(self.ui_scale_percent, bool)
            or not isinstance(self.ui_scale_percent, int)
            or not 25 <= self.ui_scale_percent <= 400
        ):
            raise OcrConfigurationError(
                "layout ui_scale_percent must be between 25 and 400"
            )
        if self.scaling_mode not in {
            "exact",
            "uniform",
            "uniform_height",
        }:
            raise OcrConfigurationError(
                "layout scaling_mode must be 'exact', 'uniform', or "
                "'uniform_height'"
            )
        allowed_anchor = {
            "exact": "top_left",
            "uniform": "top_left",
            "uniform_height": "top_center",
        }[self.scaling_mode]
        if self.scaling_anchor != allowed_anchor:
            raise OcrConfigurationError(
                f"layout scaling_anchor must be {allowed_anchor!r} for "
                f"{self.scaling_mode!r} scaling"
            )
        factors = (self.scaling_min_factor, self.scaling_max_factor)
        if any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            or value <= 0
            for value in factors
        ):
            raise OcrConfigurationError(
                "layout scaling factors must be positive finite numbers"
            )
        if self.scaling_min_factor > self.scaling_max_factor:
            raise OcrConfigurationError(
                "layout scaling_min_factor cannot exceed "
                "scaling_max_factor"
            )
        if self.scaling_mode == "exact" and factors != (1.0, 1.0):
            raise OcrConfigurationError(
                "exact layouts must use scaling factors 1.0..1.0"
            )

    def require_calibrated(self) -> None:
        if not self.calibrated:
            raise OcrConfigurationError(
                "OCR scoreboard layout is uncalibrated; capture a real "
                "scoreboard, configure normalized row ROIs, and set "
                "calibrated=true before running"
            )
        if not self.left_slots or not self.right_slots:
            raise OcrConfigurationError(
                "a calibrated OCR layout requires fixed row slots for both "
                "left and right teams"
            )
        if self.expected_width is None or self.expected_height is None:
            raise OcrConfigurationError(
                "a calibrated OCR layout requires expected_width and "
                "expected_height from the calibration capture"
            )

    def validate_frame(self, frame: CapturedFrame) -> None:
        self.require_calibrated()
        if (
            frame.width != self.expected_width
            or frame.height != self.expected_height
        ):
            raise OcrConfigurationError(
                f"OCR layout {self.profile_name!r} was calibrated for "
                f"{self.expected_width}x{self.expected_height}, but capture is "
                f"{frame.width}x{frame.height}; refusing to use misaligned ROIs"
            )

    def iter_slots(self) -> tuple[RowSlot, ...]:
        slots = [
            RowSlot(self.left_side, row, "left", roi)
            for row, roi in enumerate(self.left_slots)
        ]
        slots.extend(
            RowSlot(self.right_side, row, "right", roi)
            for row, roi in enumerate(self.right_slots)
        )
        return tuple(slots)

    def for_resolution(
        self, width: int, height: int
    ) -> ScoreboardLayout | None:
        """Derive a full-viewport layout under an explicit scaling contract."""

        self.require_calibrated()
        if (
            isinstance(width, bool)
            or isinstance(height, bool)
            or not isinstance(width, int)
            or not isinstance(height, int)
            or width <= 0
            or height <= 0
        ):
            raise OcrConfigurationError(
                "derived layout dimensions must be positive integers"
            )
        assert self.expected_width is not None
        assert self.expected_height is not None
        if (width, height) == (
            self.expected_width,
            self.expected_height,
        ):
            return self
        if self.scaling_mode == "exact":
            return None
        if self.scaling_mode == "uniform":
            scale_x = width / self.expected_width
            scale_y = height / self.expected_height
            if not math.isclose(
                scale_x, scale_y, rel_tol=1e-6, abs_tol=1e-9
            ):
                return None
            factor = scale_x
            left_slots = self.left_slots
            right_slots = self.right_slots
        else:
            factor = height / self.expected_height
            scaled_width = self.expected_width * factor
            offset_x = (width - scaled_width) / 2.0

            def transform(
                values: tuple[NormalizedRect, ...],
            ) -> tuple[NormalizedRect, ...] | None:
                transformed: list[NormalizedRect] = []
                for rect in values:
                    left = (
                        offset_x + rect.left * scaled_width
                    ) / width
                    right = (
                        offset_x + rect.right * scaled_width
                    ) / width
                    if left < 0.0 or right > 1.0:
                        return None
                    transformed.append(
                        NormalizedRect(
                            left=left,
                            top=rect.top,
                            right=right,
                            bottom=rect.bottom,
                        )
                    )
                return tuple(transformed)

            left_slots = transform(self.left_slots)
            right_slots = transform(self.right_slots)
            if left_slots is None or right_slots is None:
                return None
        if not (
            self.scaling_min_factor
            <= factor
            <= self.scaling_max_factor
        ):
            return None
        # All source ROIs are normalized to the complete game viewport.
        # `uniform` keeps them unchanged; `uniform_height` has already
        # re-anchored horizontal coordinates around the viewport's top-center.
        return replace(
            self,
            profile_name=f"{self.profile_name}@{width}x{height}",
            expected_width=width,
            expected_height=height,
            left_slots=left_slots,
            right_slots=right_slots,
        )

    def capture_region(self, *, padding: float = 0.005) -> NormalizedRect:
        """Return one minimal monitor region containing every nickname slot."""

        self.require_calibrated()
        if not 0.0 <= padding <= 0.1:
            raise OcrConfigurationError(
                "capture region padding must be between 0 and 0.1"
            )
        rectangles = self.left_slots + self.right_slots
        return NormalizedRect(
            left=max(0.0, min(rect.left for rect in rectangles) - padding),
            top=max(0.0, min(rect.top for rect in rectangles) - padding),
            right=min(1.0, max(rect.right for rect in rectangles) + padding),
            bottom=min(1.0, max(rect.bottom for rect in rectangles) + padding),
        )


def union_layout_capture_regions(
    layouts: tuple[ScoreboardLayout, ...],
    *,
    padding: float = 0.005,
) -> dict[tuple[int, int], NormalizedRect]:
    """Build one privacy-bounded nickname union for each screen resolution."""

    if not layouts:
        raise OcrConfigurationError(
            "at least one calibrated scoreboard layout is required"
        )
    if not 0.0 <= padding <= 0.1:
        raise OcrConfigurationError(
            "capture region padding must be between 0 and 0.1"
        )
    grouped: dict[tuple[int, int], list[NormalizedRect]] = {}
    for layout in layouts:
        layout.require_calibrated()
        assert layout.expected_width is not None
        assert layout.expected_height is not None
        grouped.setdefault(
            (layout.expected_width, layout.expected_height), []
        ).extend(layout.left_slots + layout.right_slots)

    regions: dict[tuple[int, int], NormalizedRect] = {}
    for dimensions, rectangles in grouped.items():
        regions[dimensions] = NormalizedRect(
            left=max(0.0, min(rect.left for rect in rectangles) - padding),
            top=max(0.0, min(rect.top for rect in rectangles) - padding),
            right=min(1.0, max(rect.right for rect in rectangles) + padding),
            bottom=min(1.0, max(rect.bottom for rect in rectangles) + padding),
        )
    return regions


def derive_layouts_for_resolution(
    layouts: tuple[ScoreboardLayout, ...],
    width: int,
    height: int,
) -> tuple[ScoreboardLayout, ...]:
    """Return only reference layouts safely derivable for one viewport."""

    derived = tuple(
        candidate
        for layout in layouts
        if (candidate := layout.for_resolution(width, height)) is not None
    )
    names: set[str] = set()
    for layout in derived:
        if layout.profile_name in names:
            raise OcrConfigurationError(
                f"duplicate derived OCR profile name: "
                f"{layout.profile_name!r}"
            )
        names.add(layout.profile_name)
    return derived


DEFAULT_UNCALIBRATED_LAYOUT = ScoreboardLayout()


@dataclass(frozen=True)
class CapturedFrame:
    payload: Any
    width: int
    height: int
    captured_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    def __post_init__(self) -> None:
        if (
            isinstance(self.width, bool)
            or isinstance(self.height, bool)
            or not isinstance(self.width, int)
            or not isinstance(self.height, int)
            or self.width <= 0
            or self.height <= 0
        ):
            raise OcrError("captured frame dimensions must be positive integers")
        if not isinstance(self.captured_at, datetime):
            raise OcrError("captured_at must be a datetime")
        if self.captured_at.tzinfo is None:
            raise OcrError("captured_at must include a timezone")

    def timestamp(self) -> str:
        return (
            self.captured_at.astimezone(timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )


@dataclass(frozen=True)
class MssRegionPayload:
    """MSS pixels captured from a privacy-bounded monitor subregion."""

    image: Any
    left: int
    top: int


@dataclass(frozen=True)
class Recognition:
    text: str
    confidence: float

    def __post_init__(self) -> None:
        if not isinstance(self.text, str):
            raise OcrError("OCR recognition text must be a string")
        if (
            isinstance(self.confidence, bool)
            or not isinstance(self.confidence, (int, float))
            or not math.isfinite(float(self.confidence))
            or not 0.0 <= float(self.confidence) <= 1.0
        ):
            raise OcrError("OCR confidence must be a finite number from 0 to 1")


@runtime_checkable
class CaptureBackend(Protocol):
    def capture(self) -> CapturedFrame: ...


@runtime_checkable
class CaptureGuard(Protocol):
    def ensure_capture_allowed(
        self, monitor: Any, capture_region: Any
    ) -> None: ...


@runtime_checkable
class RecognitionBackend(Protocol):
    def recognize(
        self, frame: CapturedFrame, slot: RowSlot
    ) -> Recognition | None: ...


_SQUAD_PREFIX = re.compile(
    r"^(?:"
    r"\[[^\[\]\r\n]{1,16}\]"
    r"|=[^=\s\r\n]{1,16}="
    r"|\^[^^\s\r\n]{1,16}(?:\^|\s+)"
    r"|-[^-\s\r\n]{1,16}-"
    r")\s*"
)
_WHITESPACE = re.compile(r"\s+")
_EDGE_NOISE = " |¦•·●◦\t\r\n"
def clean_nickname(value: str) -> str:
    """Conservatively remove UI/OCR decoration without rewriting characters."""

    if not isinstance(value, str):
        return ""
    # NFC preserves half-width kana and CJK variants. Fold only full-width
    # ASCII punctuation/letters plus the ideographic space needed for IDs.
    text = normalize_nickname(value)
    text = "".join(
        char for char in text if not unicodedata.category(char).startswith("C")
    )
    text = _SQUAD_PREFIX.sub("", text)
    text = _WHITESPACE.sub(" ", text).strip(_EDGE_NOISE)
    if not 1 <= len(text) <= 64:
        return ""
    if not any(char.isalnum() or char == "_" for char in text):
        return ""
    return text


#: 计分板显示为数字 ID 时，一行合法的 userid 长这样。
#: 不做「O 认成 0」这类修复：修错了会把战绩安到别人头上，而且看起来完全正常；
#: 认不出就退回昵称，宁可少一行也不能张冠李戴。
USERID_PATTERN = re.compile(r"[1-9][0-9]{4,11}")


def parse_scoreboard_userid(text: str) -> int | None:
    """把计分板上那一格解析成 userid，认不准就返回 None。

    游戏开启「显示数字 ID」后这一列是纯数字。OCR 偶尔会在两侧粘上标点或
    空格，所以先剥掉非数字的边缘；但中间一旦混进非数字（比如把两行糊成
    一行），就说明这次识别不可信，直接放弃。
    """

    stripped = text.strip().strip("#@()[]<>|. 	")
    if not stripped.isdigit():
        return None
    if USERID_PATTERN.fullmatch(stripped) is None:
        return None
    return int(stripped)


def nickname_similarity(left: str, right: str) -> float:
    left_key = nickname_key(left)
    right_key = nickname_key(right)
    if not left_key or not right_key:
        return 0.0
    return SequenceMatcher(None, left_key, right_key).ratio()


@dataclass
class _CandidateRun:
    representative: Recognition
    confidence_total: float
    count: int = 1


@dataclass
class _SlotState:
    stable: Recognition | None = None
    pending: _CandidateRun | None = None
    missing_count: int = 0


class CrossFrameStabilizer:
    """Require repeated compatible OCR before exposing a nickname."""

    def __init__(
        self,
        *,
        required_consecutive: int = 2,
        similarity_threshold: float = 0.88,
        min_confidence: float = 0.5,
    ) -> None:
        if (
            isinstance(required_consecutive, bool)
            or not isinstance(required_consecutive, int)
            or required_consecutive < 2
        ):
            raise OcrConfigurationError(
                "required_consecutive must be an integer of at least 2"
            )
        if not 0.0 <= similarity_threshold <= 1.0:
            raise OcrConfigurationError(
                "similarity_threshold must be between 0 and 1"
            )
        if not 0.0 <= min_confidence <= 1.0:
            raise OcrConfigurationError(
                "min_confidence must be between 0 and 1"
            )
        self.required_consecutive = required_consecutive
        self.similarity_threshold = float(similarity_threshold)
        self.min_confidence = float(min_confidence)
        self._states: dict[tuple[str, int], _SlotState] = {}

    def reset(self) -> None:
        self._states.clear()

    @staticmethod
    def _key(recognition: Recognition) -> str:
        return nickname_key(recognition.text)

    def observe(
        self,
        key: tuple[str, int],
        recognition: Recognition | None,
    ) -> None:
        state = self._states.setdefault(key, _SlotState())
        if recognition is None or recognition.confidence < self.min_confidence:
            state.pending = None
            state.missing_count += 1
            if (
                state.stable is not None
                and state.missing_count >= self.required_consecutive
            ):
                state.stable = None
            return

        state.missing_count = 0
        if (
            state.stable is not None
            and self._key(recognition) == self._key(state.stable)
        ):
            state.pending = None
            return

        pending = state.pending
        if (
            pending is None
            or nickname_similarity(pending.representative.text, recognition.text)
            < self.similarity_threshold
        ):
            state.pending = _CandidateRun(
                representative=recognition,
                confidence_total=float(recognition.confidence),
            )
            return

        pending.count += 1
        pending.confidence_total += float(recognition.confidence)
        if recognition.confidence > pending.representative.confidence:
            pending.representative = recognition
        if pending.count < self.required_consecutive:
            return

        state.stable = Recognition(
            text=pending.representative.text,
            confidence=round(pending.confidence_total / pending.count, 4),
        )
        state.pending = None

    def stable(self) -> dict[tuple[str, int], Recognition]:
        return {
            key: state.stable
            for key, state in self._states.items()
            if state.stable is not None
        }


class OcrRosterProvider:
    """Capture fixed scoreboard rows and emit stable roster snapshots."""

    requires_live_confirmation = True

    def __init__(
        self,
        capture: CaptureBackend,
        recognizer: RecognitionBackend,
        *,
        layout: ScoreboardLayout = DEFAULT_UNCALIBRATED_LAYOUT,
        battle: dict[str, Any] | None = None,
        required_consecutive: int = 2,
        similarity_threshold: float = 0.88,
        min_confidence: float = 0.5,
        scoreboard_shows_userid: bool = False,
    ) -> None:
        if not isinstance(layout, ScoreboardLayout):
            raise OcrConfigurationError("layout must be a ScoreboardLayout")
        self.capture_backend = capture
        self.recognition_backend = recognizer
        self.layout = layout
        self.scoreboard_shows_userid = bool(scoreboard_shows_userid)
        self.stabilizer = CrossFrameStabilizer(
            required_consecutive=required_consecutive,
            # 数字 ID 没有「长得像」这回事：差一位就是另一个人。
            # 模糊相似度是为昵称的 OCR 抖动准备的，这里必须完全相等。
            similarity_threshold=(
                1.0 if scoreboard_shows_userid else similarity_threshold
            ),
            min_confidence=min_confidence,
        )
        validated_battle, _ = validate_roster(
            {
                "battle": battle or {"domain": "unknown", "mode": "unknown"},
                "teams": {"friendly": [], "enemy": []},
            }
        )
        self.battle = validated_battle
        self._revision = 0
        self._last_content_hash: str | None = None
        self._seen_nonempty = False
        self._battle_active = False

    def begin_battle(
        self,
        *,
        revision: int = 0,
        minimum_mtime: float | None = None,
        last_content_hash: str | None = None,
    ) -> None:
        del minimum_mtime  # Camera frames are live and have no file mtime.
        self.layout.require_calibrated()
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            raise OcrConfigurationError("revision cannot be negative")
        if last_content_hash is not None and (
            not isinstance(last_content_hash, str)
            or re.fullmatch(r"[0-9a-fA-F]{64}", last_content_hash) is None
        ):
            raise OcrConfigurationError(
                "last_content_hash must be a SHA-256 hex digest"
            )
        self.stabilizer.reset()
        self._revision = revision
        self._last_content_hash = last_content_hash
        self._seen_nonempty = False
        self._battle_active = True

    def reset(self) -> None:
        self.stabilizer.reset()
        self._revision = 0
        self._last_content_hash = None
        self._seen_nonempty = False
        self._battle_active = False

    def _teams(self) -> dict[str, list[dict[str, Any]]]:
        teams: dict[str, list[dict[str, Any]]] = {
            "friendly": [],
            "enemy": [],
        }
        for (side, row), recognition in self.stabilizer.stable().items():
            # 计分板显示数字 ID 时直接带上 userid，服务端就不必再拿昵称去
            # Gaijin 前缀搜索 —— 「未找到玩家」「昵称对应多个玩家」这两种
            # 失败态都出自那一步。认不出数字就退回昵称，不猜。
            userid = (
                parse_scoreboard_userid(recognition.text)
                if self.scoreboard_shows_userid
                else None
            )
            teams[side].append(
                {
                    "row": row,
                    "raw_name": recognition.text,
                    "confidence": float(recognition.confidence),
                    "userid": userid,
                }
            )
        for players in teams.values():
            players.sort(key=lambda player: int(player["row"]))
        return teams

    def poll(self) -> RosterSnapshot | None:
        self.layout.require_calibrated()
        if not self._battle_active:
            raise OcrConfigurationError(
                "begin_battle() must be called before OCR polling"
            )
        try:
            frame = self.capture_backend.capture()
        except OcrError:
            raise
        except Exception as exc:  # noqa: BLE001 - keep service error handling uniform
            raise OcrError(f"screen capture backend failed: {exc}") from exc
        if not isinstance(frame, CapturedFrame):
            raise OcrError("capture backend must return CapturedFrame")
        self.layout.validate_frame(frame)

        observations: list[
            tuple[tuple[str, int], Recognition | None]
        ] = []
        for slot in self.layout.iter_slots():
            try:
                recognition = self.recognition_backend.recognize(frame, slot)
            except OcrError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep service alive
                raise OcrError(
                    f"recognition backend failed for {slot.side} "
                    f"row {slot.row}: {exc}"
                ) from exc
            if recognition is not None and not isinstance(recognition, Recognition):
                raise OcrError(
                    "recognition backend must return Recognition or None"
                )
            cleaned = clean_nickname(recognition.text) if recognition else ""
            clean_result = (
                Recognition(cleaned, recognition.confidence)
                if recognition is not None and cleaned
                else None
            )
            observations.append(((slot.side, slot.row), clean_result))

        # The War Thunder scoreboard is normally visible only while the user
        # holds its key. A completely blank OCR frame therefore means "panel
        # not visible", not "every player left". Keep the last stable roster
        # instead of publishing an empty revision when the panel is closed.
        if not any(recognition is not None for _, recognition in observations):
            return None
        for key, recognition in observations:
            self.stabilizer.observe(key, recognition)

        teams = self._teams()
        nonempty = any(teams[side] for side in SIDES)
        if nonempty:
            self._seen_nonempty = True
        elif not self._seen_nonempty:
            return None

        battle, teams = validate_roster(
            {"battle": self.battle, "teams": teams}
        )
        digest = roster_hash(teams)
        if digest == self._last_content_hash:
            return None

        self._revision += 1
        self._last_content_hash = digest
        return RosterSnapshot(
            revision=self._revision,
            content_hash=digest,
            battle=battle,
            teams=teams,
            captured_at=frame.timestamp(),
            provider="ocr",
        )


@dataclass(frozen=True)
class LayoutCandidateScore:
    """One frame of evidence for an auto-selected scoreboard profile."""

    layout: ScoreboardLayout
    score: float
    friendly_rows: int
    enemy_rows: int
    adjacent_duplicate_pairs: int

    @property
    def minimum_side_rows(self) -> int:
        return min(self.friendly_rows, self.enemy_rows)


class AutoLayoutOcrRosterProvider:
    """Fail-closed OCR provider that selects a calibrated UI profile live.

    `begin_battle()` is called only after the service has armed roster polling
    from localhost:8111. Candidate frames are then guarded by
    `WindowsScoreboardGuard`, kept in memory, and never emitted as rosters.
    """

    requires_live_confirmation = True

    def __init__(
        self,
        capture: CaptureBackend,
        recognizer: RecognitionBackend,
        *,
        layouts: tuple[ScoreboardLayout, ...],
        battle: dict[str, Any] | None = None,
        required_consecutive: int = 2,
        similarity_threshold: float = 0.88,
        min_confidence: float = 0.5,
        auto_required_consecutive: int = 2,
        auto_min_rows_per_side: int = 8,
        auto_min_score_margin: float = 4.0,
        duplicate_similarity: float = 0.72,
        scoreboard_shows_userid: bool = False,
    ) -> None:
        if not layouts:
            raise OcrConfigurationError(
                "automatic OCR profile selection requires candidate layouts"
            )
        names: set[str] = set()
        for layout in layouts:
            if not isinstance(layout, ScoreboardLayout):
                raise OcrConfigurationError(
                    "automatic OCR candidates must be ScoreboardLayout values"
                )
            layout.require_calibrated()
            if layout.profile_name in names:
                raise OcrConfigurationError(
                    f"duplicate OCR profile name: {layout.profile_name!r}"
                )
            names.add(layout.profile_name)
        if (
            isinstance(auto_required_consecutive, bool)
            or not isinstance(auto_required_consecutive, int)
            or auto_required_consecutive < 2
        ):
            raise OcrConfigurationError(
                "auto_required_consecutive must be at least 2"
            )
        if (
            isinstance(auto_min_rows_per_side, bool)
            or not isinstance(auto_min_rows_per_side, int)
            or not 1 <= auto_min_rows_per_side <= 32
        ):
            raise OcrConfigurationError(
                "auto_min_rows_per_side must be between 1 and 32"
            )
        if (
            isinstance(auto_min_score_margin, bool)
            or not isinstance(auto_min_score_margin, (int, float))
            or not math.isfinite(float(auto_min_score_margin))
            or auto_min_score_margin <= 0
        ):
            raise OcrConfigurationError(
                "auto_min_score_margin must be positive"
            )
        if not 0.0 <= duplicate_similarity <= 1.0:
            raise OcrConfigurationError(
                "duplicate_similarity must be between 0 and 1"
            )

        validated_battle, _ = validate_roster(
            {
                "battle": battle or {"domain": "unknown", "mode": "unknown"},
                "teams": {"friendly": [], "enemy": []},
            }
        )
        self.capture_backend = capture
        self.recognition_backend = recognizer
        self.layouts = layouts
        self.battle = validated_battle
        self.required_consecutive = required_consecutive
        self.similarity_threshold = similarity_threshold
        self.min_confidence = float(min_confidence)
        self.auto_required_consecutive = auto_required_consecutive
        self.auto_min_rows_per_side = auto_min_rows_per_side
        self.auto_min_score_margin = float(auto_min_score_margin)
        self.duplicate_similarity = float(duplicate_similarity)
        self.scoreboard_shows_userid = bool(scoreboard_shows_userid)
        self._battle_active = False
        self._revision = 0
        self._last_content_hash: str | None = None
        self._candidate_name: str | None = None
        self._candidate_count = 0
        self._selected: OcrRosterProvider | None = None
        self._last_diagnostic: str | None = None

    @property
    def selected_profile_name(self) -> str | None:
        return (
            self._selected.layout.profile_name
            if self._selected is not None
            else None
        )

    def begin_battle(
        self,
        *,
        revision: int = 0,
        minimum_mtime: float | None = None,
        last_content_hash: str | None = None,
    ) -> None:
        del minimum_mtime
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            raise OcrConfigurationError("revision cannot be negative")
        if last_content_hash is not None and (
            not isinstance(last_content_hash, str)
            or re.fullmatch(r"[0-9a-fA-F]{64}", last_content_hash) is None
        ):
            raise OcrConfigurationError(
                "last_content_hash must be a SHA-256 hex digest"
            )
        self._battle_active = True
        self._revision = revision
        self._last_content_hash = last_content_hash
        self._candidate_name = None
        self._candidate_count = 0
        self._selected = None
        self._last_diagnostic = None

    def reset(self) -> None:
        if self._selected is not None:
            self._selected.reset()
        self._battle_active = False
        self._revision = 0
        self._last_content_hash = None
        self._candidate_name = None
        self._candidate_count = 0
        self._selected = None
        self._last_diagnostic = None

    def _diagnose_once(self, message: str) -> None:
        if message == self._last_diagnostic:
            return
        logger.info("OCR profile auto-selection: %s", message)
        self._last_diagnostic = message

    def _score_layout(
        self,
        frame: CapturedFrame,
        layout: ScoreboardLayout,
    ) -> LayoutCandidateScore:
        layout.validate_frame(frame)
        by_side: dict[str, list[tuple[int, Recognition]]] = {
            "friendly": [],
            "enemy": [],
        }
        confidence_total = 0.0
        for slot in layout.iter_slots():
            try:
                result = self.recognition_backend.recognize(frame, slot)
            except OcrError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise OcrError(
                    f"recognition backend failed while scoring "
                    f"{layout.profile_name!r}, {slot.side} row "
                    f"{slot.row}: {exc}"
                ) from exc
            if result is not None and not isinstance(result, Recognition):
                raise OcrError(
                    "recognition backend must return Recognition or None"
                )
            cleaned = clean_nickname(result.text) if result else ""
            if (
                result is None
                or not cleaned
                or result.confidence < self.min_confidence
            ):
                continue
            recognition = Recognition(cleaned, result.confidence)
            by_side[slot.side].append((slot.row, recognition))
            confidence_total += float(result.confidence)

        duplicate_pairs = 0
        for values in by_side.values():
            values.sort(key=lambda item: item[0])
            for (left_row, left), (right_row, right) in zip(
                values, values[1:]
            ):
                if (
                    right_row == left_row + 1
                    and nickname_similarity(left.text, right.text)
                    >= self.duplicate_similarity
                ):
                    duplicate_pairs += 1

        accepted = len(by_side["friendly"]) + len(by_side["enemy"])
        score = (
            float(accepted)
            + confidence_total
            - 2.0 * float(duplicate_pairs)
        )
        return LayoutCandidateScore(
            layout=layout,
            score=round(score, 4),
            friendly_rows=len(by_side["friendly"]),
            enemy_rows=len(by_side["enemy"]),
            adjacent_duplicate_pairs=duplicate_pairs,
        )

    def score_frame(
        self, frame: CapturedFrame
    ) -> tuple[LayoutCandidateScore, ...]:
        """Score only candidates matching this frame's monitor resolution."""

        candidates = tuple(
            layout
            for layout in self.layouts
            if (
                layout.expected_width == frame.width
                and layout.expected_height == frame.height
            )
        )
        if not candidates:
            raise OcrConfigurationError(
                f"no OCR calibration matches monitor resolution "
                f"{frame.width}x{frame.height}"
            )
        return tuple(
            sorted(
                (
                    self._score_layout(frame, layout)
                    for layout in candidates
                ),
                key=lambda evidence: (
                    evidence.score,
                    evidence.minimum_side_rows,
                    evidence.layout.profile_name,
                ),
                reverse=True,
            )
        )

    def poll(self) -> RosterSnapshot | None:
        if not self._battle_active:
            raise OcrConfigurationError(
                "begin_battle() must be called before OCR polling"
            )
        if self._selected is not None:
            return self._selected.poll()

        try:
            frame = self.capture_backend.capture()
        except OcrError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise OcrError(f"screen capture backend failed: {exc}") from exc
        if not isinstance(frame, CapturedFrame):
            raise OcrError("capture backend must return CapturedFrame")

        evidence = self.score_frame(frame)
        valid = tuple(
            item
            for item in evidence
            if item.minimum_side_rows >= self.auto_min_rows_per_side
        )
        if not valid:
            self._candidate_name = None
            self._candidate_count = 0
            self._diagnose_once(
                "insufficient rows on one or both teams; waiting"
            )
            return None

        best = valid[0]
        margin = (
            math.inf
            if len(valid) == 1
            else best.score - valid[1].score
        )
        if (
            len(valid) > 1
            and margin < self.auto_min_score_margin
        ):
            self._candidate_name = None
            self._candidate_count = 0
            self._diagnose_once(
                f"ambiguous candidates for {frame.width}x{frame.height}; "
                f"best margin {margin:.2f} is below "
                f"{self.auto_min_score_margin:.2f}"
            )
            return None

        if self._candidate_name == best.layout.profile_name:
            self._candidate_count += 1
        else:
            self._candidate_name = best.layout.profile_name
            self._candidate_count = 1
        if self._candidate_count < self.auto_required_consecutive:
            self._diagnose_once(
                f"candidate {best.layout.profile_name!r} observed "
                f"{self._candidate_count}/"
                f"{self.auto_required_consecutive} guarded frames"
            )
            return None

        selected = OcrRosterProvider(
            self.capture_backend,
            self.recognition_backend,
            layout=best.layout,
            battle=self.battle,
            required_consecutive=self.required_consecutive,
            similarity_threshold=self.similarity_threshold,
            min_confidence=self.min_confidence,
            scoreboard_shows_userid=self.scoreboard_shows_userid,
        )
        selected.begin_battle(
            revision=self._revision,
            last_content_hash=self._last_content_hash,
        )
        self._selected = selected
        margin_text = "only resolution match" if math.isinf(margin) else f"{margin:.2f}"
        logger.info(
            "OCR profile selected: profile=%s ui_scale=%s "
            "resolution=%sx%s "
            "score=%.2f margin=%s",
            best.layout.profile_name,
            best.layout.ui_scale_percent,
            frame.width,
            frame.height,
            best.score,
            margin_text,
        )
        self._last_diagnostic = "selected"
        return None


class WindowsScoreboardGuard:
    """Require foreground fullscreen War Thunder and a held scoreboard key."""

    def __init__(
        self,
        *,
        executable_names: tuple[str, ...] = ("aces.exe",),
        scoreboard_virtual_key: int = 0x09,  # VK_TAB
        fullscreen_tolerance_pixels: int = 8,
    ) -> None:
        names = tuple(
            name.strip().casefold() for name in executable_names if name.strip()
        )
        if not names:
            raise OcrConfigurationError(
                "at least one War Thunder executable name is required"
            )
        if (
            isinstance(scoreboard_virtual_key, bool)
            or not isinstance(scoreboard_virtual_key, int)
            or not 1 <= scoreboard_virtual_key <= 255
        ):
            raise OcrConfigurationError(
                "scoreboard virtual key must be an integer from 1 to 255"
            )
        if (
            isinstance(fullscreen_tolerance_pixels, bool)
            or not isinstance(fullscreen_tolerance_pixels, int)
            or fullscreen_tolerance_pixels < 0
        ):
            raise OcrConfigurationError(
                "fullscreen tolerance must be a non-negative integer"
            )
        self.executable_names = frozenset(names)
        self.scoreboard_virtual_key = scoreboard_virtual_key
        self.fullscreen_tolerance_pixels = fullscreen_tolerance_pixels

    @staticmethod
    def _monitor_rect(monitor: Any) -> tuple[int, int, int, int]:
        try:
            left = int(monitor["left"])
            top = int(monitor["top"])
            width = int(monitor["width"])
            height = int(monitor["height"])
        except (KeyError, TypeError, ValueError) as exc:
            raise OcrError(
                "MSS monitor metadata does not contain a valid rectangle"
            ) from exc
        if width <= 0 or height <= 0:
            raise OcrError("MSS monitor rectangle must have positive dimensions")
        return left, top, left + width, top + height

    def _foreground_state(
        self,
    ) -> tuple[str, tuple[int, int, int, int], bool]:
        if sys.platform != "win32":
            raise OcrConfigurationError(
                "screen OCR foreground protection is supported only on Windows"
            )
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            user32.GetForegroundWindow.argtypes = ()
            user32.GetForegroundWindow.restype = wintypes.HWND
            user32.GetWindowThreadProcessId.argtypes = (
                wintypes.HWND,
                ctypes.POINTER(wintypes.DWORD),
            )
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            user32.GetWindowRect.argtypes = (
                wintypes.HWND,
                ctypes.POINTER(wintypes.RECT),
            )
            user32.GetWindowRect.restype = wintypes.BOOL
            user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
            user32.GetAsyncKeyState.restype = wintypes.SHORT

            process_query_limited_information = 0x1000
            kernel32.OpenProcess.argtypes = (
                wintypes.DWORD,
                wintypes.BOOL,
                wintypes.DWORD,
            )
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.QueryFullProcessImageNameW.argtypes = (
                wintypes.HANDLE,
                wintypes.DWORD,
                wintypes.LPWSTR,
                ctypes.POINTER(wintypes.DWORD),
            )
            kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
            kernel32.CloseHandle.restype = wintypes.BOOL

            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                raise OcrCaptureNotReady("no foreground window")
            pid = wintypes.DWORD()
            if not user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
                raise OcrCaptureNotReady(
                    "cannot identify the foreground process"
                )
            rect = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                raise OcrCaptureNotReady(
                    "cannot read the foreground game window bounds"
                )

            handle = kernel32.OpenProcess(
                process_query_limited_information, False, pid.value
            )
            if not handle:
                raise OcrCaptureNotReady(
                    "cannot inspect the foreground process"
                )
            try:
                buffer = ctypes.create_unicode_buffer(32768)
                length = wintypes.DWORD(len(buffer))
                if not kernel32.QueryFullProcessImageNameW(
                    handle, 0, buffer, ctypes.byref(length)
                ):
                    raise OcrCaptureNotReady(
                        "cannot read the foreground executable name"
                    )
                executable = buffer.value.rsplit("\\", 1)[-1].casefold()
            finally:
                kernel32.CloseHandle(handle)

            scoreboard_held = bool(
                user32.GetAsyncKeyState(self.scoreboard_virtual_key) & 0x8000
            )
            return (
                executable,
                (rect.left, rect.top, rect.right, rect.bottom),
                scoreboard_held,
            )
        except OcrError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalize Win32 failures
            raise OcrError(
                f"cannot verify the foreground War Thunder window: {exc}"
            ) from exc

    def ensure_capture_allowed(
        self, monitor: Any, capture_region: Any
    ) -> None:
        executable, window_rect, scoreboard_held = self._foreground_state()
        if executable not in self.executable_names:
            raise OcrCaptureNotReady(
                "War Thunder is not the foreground application"
            )
        monitor_rect = self._monitor_rect(monitor)
        region_rect = self._monitor_rect(capture_region)
        if not (
            monitor_rect[0] <= region_rect[0] < region_rect[2] <= monitor_rect[2]
            and monitor_rect[1]
            <= region_rect[1]
            < region_rect[3]
            <= monitor_rect[3]
        ):
            raise OcrConfigurationError(
                "OCR capture region must stay inside the selected monitor"
            )
        tolerance = self.fullscreen_tolerance_pixels
        if not (
            window_rect[0] <= monitor_rect[0] + tolerance
            and window_rect[1] <= monitor_rect[1] + tolerance
            and window_rect[2] >= monitor_rect[2] - tolerance
            and window_rect[3] >= monitor_rect[3] - tolerance
        ):
            raise OcrCaptureNotReady(
                "War Thunder must cover the complete physical monitor "
                "before full-viewport OCR; windowed or DPI-misaligned "
                "coordinates are rejected"
            )
        if not scoreboard_held:
            raise OcrCaptureNotReady(
                "hold the War Thunder scoreboard key before OCR capture"
            )

    def select_monitor(
        self,
        candidates: tuple[tuple[int, Any], ...],
    ) -> int:
        """Resolve the foreground game window to one physical monitor."""

        executable, window_rect, scoreboard_held = self._foreground_state()
        if executable not in self.executable_names:
            raise OcrCaptureNotReady(
                "War Thunder is not the foreground application"
            )
        if not scoreboard_held:
            raise OcrCaptureNotReady(
                "hold the War Thunder scoreboard key before OCR capture"
            )
        if not candidates:
            raise OcrConfigurationError(
                "automatic monitor selection has no candidates"
            )
        center_x = (window_rect[0] + window_rect[2]) / 2.0
        center_y = (window_rect[1] + window_rect[3]) / 2.0
        matches: list[int] = []
        for index, monitor in candidates:
            left, top, right, bottom = self._monitor_rect(monitor)
            if left <= center_x < right and top <= center_y < bottom:
                matches.append(index)
        if len(matches) != 1:
            raise OcrCaptureNotReady(
                "cannot uniquely match the foreground War Thunder window "
                "to one calibrated monitor"
            )
        return matches[0]


def physical_monitor_resolutions() -> tuple[tuple[int, int, int], ...]:
    """Enumerate physical monitor dimensions without capturing pixels."""

    try:
        mss_module = importlib.import_module("mss")
    except (ImportError, ModuleNotFoundError) as exc:
        raise OcrDependencyError(
            "MSS monitor discovery is unavailable; install it with: "
            "pip install mss"
        ) from exc
    try:
        capture = mss_module.MSS()
    except Exception as exc:  # noqa: BLE001
        raise OcrError(f"MSS initialization failed: {exc}") from exc
    try:
        monitors: list[tuple[int, int, int]] = []
        for index, metadata in enumerate(capture.monitors):
            if index == 0:
                continue
            width, height = MssCaptureBackend._monitor_dimensions(metadata)
            monitors.append((index, width, height))
    finally:
        close = getattr(capture, "close", None)
        if callable(close):
            close()
    return tuple(monitors)


class MssCaptureBackend:
    """Capture a monitor with MSS without importing it at module import time."""

    def __init__(
        self,
        monitor: int | str = 1,
        *,
        expected_width: int | None = None,
        expected_height: int | None = None,
        capture_region: NormalizedRect | None = None,
        capture_regions: (
            dict[tuple[int, int], NormalizedRect] | None
        ) = None,
        capture_region_resolver: Any | None = None,
        capture_guard: CaptureGuard | None = None,
    ) -> None:
        auto_monitor = (
            isinstance(monitor, str)
            and monitor.strip().lower() == "auto"
        )
        if not auto_monitor and (
            isinstance(monitor, bool)
            or not isinstance(monitor, int)
            or monitor < 1
        ):
            raise OcrConfigurationError("MSS monitor index must be at least 1")
        if capture_region is not None and (
            capture_regions is not None
            or capture_region_resolver is not None
        ):
            raise OcrConfigurationError(
                "use capture_region or derived capture regions, not both"
            )
        if capture_region_resolver is not None and not callable(
            capture_region_resolver
        ):
            raise OcrConfigurationError(
                "capture_region_resolver must be callable"
            )
        normalized_regions: dict[tuple[int, int], NormalizedRect] = {}
        for dimensions, region in (capture_regions or {}).items():
            if (
                not isinstance(dimensions, tuple)
                or len(dimensions) != 2
                or any(
                    isinstance(value, bool)
                    or not isinstance(value, int)
                    or value <= 0
                    for value in dimensions
                )
            ):
                raise OcrConfigurationError(
                    "capture_regions keys must be positive (width, height)"
                )
            if not isinstance(region, NormalizedRect):
                raise OcrConfigurationError(
                    "capture_regions values must be NormalizedRect"
                )
            normalized_regions[dimensions] = region
        if (
            auto_monitor
            and not normalized_regions
            and capture_region_resolver is None
        ):
            raise OcrConfigurationError(
                "monitor='auto' requires calibrated capture regions"
            )
        if auto_monitor and expected_width is not None:
            raise OcrConfigurationError(
                "monitor='auto' uses capture_regions instead of one "
                "expected resolution"
            )
        try:
            mss_module = importlib.import_module("mss")
        except (ImportError, ModuleNotFoundError) as exc:
            raise OcrDependencyError(
                "MSS capture is unavailable; install it with: pip install mss"
            ) from exc
        try:
            self._mss = mss_module.MSS()
        except Exception as exc:  # noqa: BLE001 - normalize optional backend errors
            raise OcrError(f"MSS initialization failed: {exc}") from exc
        self.monitor: int | str = "auto" if auto_monitor else monitor
        self.capture_guard = capture_guard or WindowsScoreboardGuard()
        self.capture_region = capture_region
        self.capture_regions = normalized_regions
        self.capture_region_resolver = capture_region_resolver
        self._expected_width = expected_width
        self._expected_height = expected_height
        self._auto_candidate_indexes: tuple[int, ...] = ()
        if (expected_width is None) != (expected_height is None):
            self.close()
            raise OcrConfigurationError(
                "expected_width and expected_height must be set together"
            )
        if expected_width is not None and (
            isinstance(expected_width, bool)
            or isinstance(expected_height, bool)
            or not isinstance(expected_width, int)
            or not isinstance(expected_height, int)
            or expected_width <= 0
            or expected_height <= 0
        ):
            self.close()
            raise OcrConfigurationError(
                "expected capture dimensions must be positive integers"
            )
        try:
            if auto_monitor:
                candidates = tuple(
                    index
                    for index, metadata in self._physical_monitors()
                    if self._resolve_region_for_dimensions(
                        self._monitor_dimensions(metadata)
                    )
                    is not None
                )
                if not candidates:
                    if self.capture_regions:
                        supported = ", ".join(
                            f"{width}x{height}"
                            for width, height in sorted(
                                self.capture_regions
                            )
                        )
                        detail = (
                            "OCR calibration resolutions: "
                            f"{supported}"
                        )
                    else:
                        detail = (
                            "a safely derivable OCR capture region"
                        )
                    raise OcrConfigurationError(
                        f"no physical monitor matches {detail}"
                    )
                self._auto_candidate_indexes = candidates
            else:
                metadata = self._monitor_metadata()
                dimensions = self._monitor_dimensions(metadata)
                self._resolve_region_for_dimensions(dimensions)
                if expected_width is not None:
                    assert expected_height is not None
                    self.validate_expected_size(
                        expected_width, expected_height
                    )
                if (
                    self.capture_regions
                    and dimensions
                    not in self.capture_regions
                ):
                    width, height = self._monitor_dimensions(metadata)
                    raise OcrConfigurationError(
                        f"MSS monitor {self.monitor} is {width}x{height}, "
                        "but no OCR calibration matches it"
                    )
        except Exception:
            self.close()
            raise

    def _physical_monitors(self) -> tuple[tuple[int, Any], ...]:
        return tuple(
            (index, metadata)
            for index, metadata in enumerate(self._mss.monitors)
            if index > 0
        )

    def _monitor_metadata(self, index: int | None = None) -> Any:
        if index is None:
            if not isinstance(self.monitor, int):
                raise OcrConfigurationError(
                    "automatic monitor selection is not resolved yet"
                )
            index = self.monitor
        monitors = self._mss.monitors
        if index >= len(monitors):
            raise OcrConfigurationError(
                f"MSS monitor {index} does not exist; "
                f"available monitor indexes are 1..{max(0, len(monitors) - 1)}"
            )
        return monitors[index]

    @staticmethod
    def _monitor_dimensions(monitor: Any) -> tuple[int, int]:
        try:
            width = int(monitor["width"])
            height = int(monitor["height"])
        except (KeyError, TypeError, ValueError) as exc:
            raise OcrError(
                "MSS monitor metadata does not contain valid dimensions"
            ) from exc
        if width <= 0 or height <= 0:
            raise OcrError(
                "MSS monitor dimensions must be positive"
            )
        return width, height

    def _resolve_region_for_dimensions(
        self, dimensions: tuple[int, int]
    ) -> NormalizedRect | None:
        region = self.capture_regions.get(dimensions)
        if region is not None or self.capture_region_resolver is None:
            return region
        try:
            region = self.capture_region_resolver(*dimensions)
        except OcrError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalize resolver failure
            raise OcrConfigurationError(
                f"cannot derive OCR capture region for "
                f"{dimensions[0]}x{dimensions[1]}: {exc}"
            ) from exc
        if region is None:
            return None
        if not isinstance(region, NormalizedRect):
            raise OcrConfigurationError(
                "capture_region_resolver must return NormalizedRect or None"
            )
        self.capture_regions[dimensions] = region
        return region

    @property
    def eligible_dimensions(self) -> frozenset[tuple[int, int]]:
        if isinstance(self.monitor, int):
            return frozenset(
                {self._monitor_dimensions(self._monitor_metadata())}
            )
        return frozenset(
            self._monitor_dimensions(self._monitor_metadata(index))
            for index in self._auto_candidate_indexes
        )

    def validate_expected_size(
        self, expected_width: int, expected_height: int
    ) -> None:
        monitor = self._monitor_metadata()
        width, height = self._monitor_dimensions(monitor)
        if width != expected_width or height != expected_height:
            raise OcrConfigurationError(
                f"OCR layout expects {expected_width}x{expected_height}, "
                f"but MSS monitor {self.monitor} is {width}x{height}; "
                "refusing to capture"
            )

    def _capture_monitor(self) -> tuple[int, Any]:
        if isinstance(self.monitor, int):
            return self.monitor, self._monitor_metadata()
        candidates = tuple(
            (index, self._monitor_metadata(index))
            for index in self._auto_candidate_indexes
        )
        if len(candidates) == 1:
            return candidates[0]
        selector = getattr(self.capture_guard, "select_monitor", None)
        if not callable(selector):
            raise OcrCaptureNotReady(
                "multiple calibrated monitors match; capture guard cannot "
                "select the foreground War Thunder monitor"
            )
        selected_index = selector(candidates)
        if (
            isinstance(selected_index, bool)
            or not isinstance(selected_index, int)
            or selected_index not in self._auto_candidate_indexes
        ):
            raise OcrCaptureNotReady(
                "capture guard did not select one calibrated monitor"
            )
        return selected_index, self._monitor_metadata(selected_index)

    def capture(self) -> CapturedFrame:
        monitor_index, monitor = self._capture_monitor()
        if self._expected_width is not None:
            assert self._expected_height is not None
            self.validate_expected_size(
                self._expected_width, self._expected_height
            )
        monitor_width, monitor_height = self._monitor_dimensions(monitor)
        capture_region_setting = self.capture_region
        if self.capture_regions:
            capture_region_setting = self.capture_regions.get(
                (monitor_width, monitor_height)
            )
        if capture_region_setting is None:
            capture_region_setting = self._resolve_region_for_dimensions(
                (monitor_width, monitor_height)
            )
        if capture_region_setting is None:
            raise OcrConfigurationError(
                "a calibrated nickname capture region is required; "
                "full-monitor live capture is forbidden"
            )
        try:
            monitor_left = int(monitor["left"])
            monitor_top = int(monitor["top"])
        except (KeyError, TypeError, ValueError) as exc:
            raise OcrError("MSS monitor metadata is invalid") from exc
        pixel_region = capture_region_setting.to_pixels(
            monitor_width, monitor_height
        )
        capture_region = {
            "left": monitor_left + pixel_region.left,
            "top": monitor_top + pixel_region.top,
            "width": pixel_region.width,
            "height": pixel_region.height,
        }
        self.capture_guard.ensure_capture_allowed(monitor, capture_region)
        try:
            shot = self._mss.grab(capture_region)
        except Exception as exc:  # noqa: BLE001 - normalize optional backend errors
            raise OcrError(
                f"MSS screen capture failed on monitor {monitor_index}: {exc}"
            ) from exc
        return CapturedFrame(
            payload=MssRegionPayload(
                image=shot,
                left=pixel_region.left,
                top=pixel_region.top,
            ),
            width=monitor_width,
            height=monitor_height,
            captured_at=datetime.now(timezone.utc),
        )

    def close(self) -> None:
        close = getattr(self._mss, "close", None)
        if callable(close):
            close()


class RapidOcrRecognitionBackend:
    """Recognition-only RapidOCR adapter for one already-cropped row slot."""

    def __init__(
        self,
        *,
        engine: Any | None = None,
        numpy_module: Any | None = None,
    ) -> None:
        try:
            self._np = numpy_module or importlib.import_module("numpy")
            if engine is None:
                rapidocr_module = importlib.import_module("rapidocr")
                engine = rapidocr_module.RapidOCR()
        except (ImportError, ModuleNotFoundError) as exc:
            raise OcrDependencyError(
                "RapidOCR recognition is unavailable; install it with: "
                "pip install rapidocr onnxruntime numpy"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - normalize engine startup errors
            raise OcrError(f"RapidOCR initialization failed: {exc}") from exc
        self._engine = engine

    def recognize(
        self, frame: CapturedFrame, slot: RowSlot
    ) -> Recognition | None:
        rect = slot.roi.to_pixels(frame.width, frame.height)
        try:
            payload = frame.payload
            origin_left = 0
            origin_top = 0
            if isinstance(payload, MssRegionPayload):
                origin_left = payload.left
                origin_top = payload.top
                payload = payload.image
            image = self._np.asarray(payload)
            if getattr(image, "ndim", None) != 3:
                raise ValueError("captured image must have three dimensions")
            channels = int(image.shape[2])
            if channels < 3:
                raise ValueError("captured image must have at least three channels")
            left = rect.left - origin_left
            top = rect.top - origin_top
            right = rect.right - origin_left
            bottom = rect.bottom - origin_top
            if (
                left < 0
                or top < 0
                or right > int(image.shape[1])
                or bottom > int(image.shape[0])
            ):
                raise ValueError(
                    "nickname ROI falls outside the privacy-bounded capture"
                )
            crop = image[top:bottom, left:right, :3]
            output = self._engine(
                crop,
                use_det=False,
                use_cls=False,
                use_rec=True,
            )
        except OcrError:
            raise
        except Exception as exc:  # noqa: BLE001 - provide slot context
            raise OcrError(
                f"RapidOCR failed for {slot.side} row {slot.row}: {exc}"
            ) from exc

        texts = getattr(output, "txts", None)
        scores = getattr(output, "scores", None)
        if texts is None:
            texts = ()
        if scores is None:
            scores = ()
        candidates: list[Recognition] = []
        for text, score in zip(texts, scores):
            if not isinstance(text, str) or not text.strip():
                continue
            try:
                candidates.append(Recognition(text, float(score)))
            except (TypeError, ValueError, OcrError):
                continue
        if not candidates:
            return None
        return max(candidates, key=lambda item: item.confidence)


def _cyrillic_count(value: str) -> int:
    return sum(
        1
        for char in value
        if "\u0400" <= char <= "\u052f"
        or "\u2de0" <= char <= "\u2dff"
        or "\ua640" <= char <= "\ua69f"
    )


def _cjk_count(value: str) -> int:
    return sum(
        1
        for char in value
        if "\u3400" <= char <= "\u4dbf"
        or "\u4e00" <= char <= "\u9fff"
        or "\uf900" <= char <= "\ufaff"
    )


def _kana_count(value: str) -> int:
    return sum(
        1
        for char in value
        if "\u3040" <= char <= "\u30ff"
        or "\u31f0" <= char <= "\u31ff"
        or "\uff65" <= char <= "\uff9f"
    )


class MultiScriptRecognitionBackend:
    """Use CJK/Latin first, with conservative script-specific fallbacks."""

    def __init__(
        self,
        *,
        primary: RecognitionBackend | None = None,
        cyrillic: RecognitionBackend | None = None,
        japanese: RecognitionBackend | None = None,
        japanese_factory: Any | None = None,
        fallback_confidence: float = 0.95,
        secondary_min_confidence: float = 0.75,
        secondary_max_confidence_drop: float = 0.05,
    ) -> None:
        if not 0.0 <= fallback_confidence <= 1.0:
            raise OcrConfigurationError(
                "fallback_confidence must be between 0 and 1"
            )
        if not 0.0 <= secondary_min_confidence <= 1.0:
            raise OcrConfigurationError(
                "secondary_min_confidence must be between 0 and 1"
            )
        if not 0.0 <= secondary_max_confidence_drop <= 1.0:
            raise OcrConfigurationError(
                "secondary_max_confidence_drop must be between 0 and 1"
            )
        explicit_japanese = (
            japanese is not None or japanese_factory is not None
        )
        if primary is None or cyrillic is None:
            try:
                rapidocr_module = importlib.import_module("rapidocr")
                if primary is None:
                    primary = RapidOcrRecognitionBackend(
                        engine=rapidocr_module.RapidOCR()
                    )
                if cyrillic is None:
                    cyrillic_engine = rapidocr_module.RapidOCR(
                        params={
                            "Rec.ocr_version": (
                                rapidocr_module.OCRVersion.PPOCRV5
                            ),
                            "Rec.lang_type": rapidocr_module.LangRec.CYRILLIC,
                            "Rec.model_type": rapidocr_module.ModelType.MOBILE,
                        }
                    )
                    cyrillic = RapidOcrRecognitionBackend(
                        engine=cyrillic_engine
                    )
            except (ImportError, ModuleNotFoundError) as exc:
                raise OcrDependencyError(
                    "multi-script OCR requires rapidocr and onnxruntime; "
                    "run pip install -r requirements-ocr.txt"
                ) from exc
            except OcrError:
                raise
            except Exception as exc:  # noqa: BLE001 - normalize model startup
                raise OcrError(
                    f"multi-script OCR initialization failed: {exc}"
                ) from exc
        assert primary is not None
        assert cyrillic is not None
        self.primary = primary
        self.cyrillic = cyrillic
        self.japanese = japanese
        self._japanese_factory = japanese_factory
        self._japanese_on_low_confidence = explicit_japanese
        self.fallback_confidence = float(fallback_confidence)
        self.secondary_min_confidence = float(
            secondary_min_confidence
        )
        self.secondary_max_confidence_drop = float(
            secondary_max_confidence_drop
        )

    @staticmethod
    def _information_length(value: str) -> int:
        return sum(char.isalnum() or char == "_" for char in value)

    def recognize(
        self, frame: CapturedFrame, slot: RowSlot
    ) -> Recognition | None:
        primary = self.primary.recognize(frame, slot)
        primary_text = clean_nickname(primary.text) if primary else ""
        primary_kana = _kana_count(primary_text)
        # Ordinary Chinese keeps the exact simplified/traditional Unicode
        # emitted by the primary model. A Japanese model must never rewrite it.
        if primary_text and _cjk_count(primary_text) and not primary_kana:
            return primary

        japanese_needed = (
            self.japanese is not None
            or self._japanese_factory is not None
        ) and (
            primary_kana > 0
            or (
                self._japanese_on_low_confidence
                and (
                    primary is None
                    or primary.confidence < self.fallback_confidence
                )
            )
        )
        if japanese_needed:
            if self.japanese is None:
                assert self._japanese_factory is not None
                try:
                    self.japanese = self._japanese_factory()
                except Exception as exc:  # noqa: BLE001
                    raise OcrError(
                        f"Japanese OCR fallback initialization failed: {exc}"
                    ) from exc
            japanese = self.japanese.recognize(frame, slot)
            japanese_text = clean_nickname(japanese.text) if japanese else ""
            primary_confidence = primary.confidence if primary else 0.0
            if (
                japanese is not None
                and _kana_count(japanese_text) > 0
                and japanese.confidence >= self.secondary_min_confidence
                and (
                    primary is None
                    or (
                        primary_kana > 0
                        and japanese_text == primary_text
                        and japanese.confidence >= primary_confidence
                    )
                    or (
                        primary_kana == 0
                        and japanese.confidence
                        >= primary_confidence + 0.05
                    )
                )
            ):
                return japanese
        if primary_kana > 0:
            return primary

        needs_fallback = (
            primary is None
            or primary.confidence < self.fallback_confidence
            or self._information_length(primary_text) < 4
        )
        if not needs_fallback:
            return primary

        secondary = self.cyrillic.recognize(frame, slot)
        if secondary is None:
            return primary
        secondary_text = clean_nickname(secondary.text)
        if (
            _cyrillic_count(secondary_text)
            > _cyrillic_count(primary_text)
            and self._information_length(secondary_text) >= 2
            and secondary.confidence >= self.secondary_min_confidence
            and (
                primary is None
                or secondary.confidence
                + self.secondary_max_confidence_drop
                >= primary.confidence
            )
        ):
            return secondary
        return primary

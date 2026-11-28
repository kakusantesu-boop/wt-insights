from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from nickname_text import normalize_nickname


DOMAINS = {"air", "ground", "naval", "unknown"}
MODES = {"arcade", "historical", "simulation", "unknown"}
SIDES = ("friendly", "enemy")


class RosterError(ValueError):
    pass


def _name(value: Any) -> str:
    if not isinstance(value, str):
        raise RosterError("raw_name must be a string")
    normalized = normalize_nickname(value)
    if not 1 <= len(normalized) <= 64:
        raise RosterError("raw_name must contain 1 to 64 characters")
    return normalized


def _player(value: Any, fallback_row: int) -> dict[str, Any]:
    if isinstance(value, str):
        value = {"raw_name": value, "row": fallback_row}
    if not isinstance(value, dict):
        raise RosterError("each player must be an object or nickname string")

    row = value.get("row", fallback_row)
    confidence = value.get("confidence", 1.0)
    userid = value.get("userid")
    if isinstance(row, bool) or not isinstance(row, int) or not 0 <= row <= 63:
        raise RosterError("player row must be an integer between 0 and 63")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise RosterError("player confidence must be numeric")
    if not 0.0 <= float(confidence) <= 1.0:
        raise RosterError("player confidence must be between 0 and 1")
    if userid is not None and (
        isinstance(userid, bool) or not isinstance(userid, int) or userid <= 0
    ):
        raise RosterError("player userid must be a positive integer")

    return {
        "row": row,
        "raw_name": _name(value.get("raw_name")),
        "confidence": float(confidence),
        "userid": userid,
    }


def validate_roster(value: Any) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    if not isinstance(value, dict):
        raise RosterError("roster root must be an object")
    battle_value = value.get("battle") or {}
    if not isinstance(battle_value, dict):
        raise RosterError("battle must be an object")
    domain = battle_value.get("domain", "unknown")
    mode = battle_value.get("mode", "unknown")
    map_name = battle_value.get("map_name")
    if domain not in DOMAINS:
        raise RosterError(f"unsupported battle domain: {domain!r}")
    if mode not in MODES:
        raise RosterError(f"unsupported battle mode: {mode!r}")
    if map_name is not None and (
        not isinstance(map_name, str) or len(map_name.strip()) > 120
    ):
        raise RosterError("battle map_name must be a string up to 120 characters")
    battle = {
        "domain": domain,
        "mode": mode,
        "map_name": map_name.strip() if isinstance(map_name, str) else None,
    }

    teams_value = value.get("teams")
    if not isinstance(teams_value, dict):
        raise RosterError("teams must be an object")
    teams: dict[str, list[dict[str, Any]]] = {}
    for side in SIDES:
        source = teams_value.get(side, [])
        if not isinstance(source, list):
            raise RosterError(f"teams.{side} must be an array")
        if len(source) > 32:
            raise RosterError(f"teams.{side} cannot contain more than 32 players")
        players = [_player(player, index) for index, player in enumerate(source)]
        rows = [player["row"] for player in players]
        if len(rows) != len(set(rows)):
            raise RosterError(f"teams.{side} contains duplicate row numbers")
        teams[side] = players
    return battle, teams


def canonical_roster(teams: dict[str, list[dict[str, Any]]]) -> str:
    """Match the server's canonicalization byte-for-byte."""

    rows = {
        side: [
            {
                "row": int(player["row"]),
                "raw_name": normalize_nickname(str(player["raw_name"])),
                "confidence": round(float(player.get("confidence", 1.0)), 4),
                "userid": player.get("userid"),
            }
            for player in sorted(players, key=lambda item: int(item["row"]))
        ]
        for side, players in sorted(teams.items())
    }
    return json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def roster_hash(teams: dict[str, list[dict[str, Any]]]) -> str:
    return hashlib.sha256(canonical_roster(teams).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class RosterSnapshot:
    revision: int
    content_hash: str
    battle: dict[str, Any]
    teams: dict[str, list[dict[str, Any]]]
    captured_at: str
    provider: str = "file"

    def request_payload(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "roster_hash": self.content_hash,
            "provider": self.provider,
            "captured_at": self.captured_at,
            "battle": self.battle,
            "teams": self.teams,
        }


class RosterProvider(Protocol):
    def begin_battle(
        self,
        *,
        revision: int = 0,
        minimum_mtime: float | None = None,
        last_content_hash: str | None = None,
    ) -> None: ...

    def reset(self) -> None: ...

    def poll(self) -> RosterSnapshot | None: ...


class FileRosterProvider:
    """Read a manually prepared JSON roster until OCR is plugged in."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._last_fingerprint: str | None = None
        self._minimum_mtime: float | None = None
        self._resume_content_hash: str | None = None
        self._legacy_ignored_marker: str | None = None
        self._revision = 0

    def reset(self) -> None:
        self._last_fingerprint = None
        self._minimum_mtime = None
        self._resume_content_hash = None
        self._legacy_ignored_marker = None
        self._revision = 0

    @staticmethod
    def _fingerprint(snapshot: RosterSnapshot) -> str:
        normalized_content = json.dumps(
            {
                "battle": snapshot.battle,
                "teams": json.loads(canonical_roster(snapshot.teams)),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(normalized_content.encode("utf-8")).hexdigest()

    def begin_battle(
        self,
        *,
        revision: int = 0,
        minimum_mtime: float | None = None,
        last_content_hash: str | None = None,
        ignore_existing: bool | None = None,
    ) -> None:
        if revision < 0:
            raise ValueError("revision cannot be negative")
        if minimum_mtime is not None and minimum_mtime < 0:
            raise ValueError("minimum_mtime cannot be negative")
        if ignore_existing and minimum_mtime is not None:
            raise ValueError(
                "minimum_mtime and ignore_existing cannot be used together"
            )
        self._last_fingerprint = None
        self._minimum_mtime = minimum_mtime
        self._resume_content_hash = last_content_hash
        self._legacy_ignored_marker = None
        self._revision = revision
        if ignore_existing:
            # Compatibility for external callers. The companion service no
            # longer uses this path; it supplies the first positive 8111
            # signal as ``minimum_mtime`` instead.
            try:
                content = self._fingerprint(self.read())
                self._legacy_ignored_marker = (
                    f"{content}:{self.path.stat().st_mtime_ns}"
                )
            except RosterError:
                pass

    def read(self) -> RosterSnapshot:
        try:
            source_text = self.path.read_text(encoding="utf-8-sig")
            modified_at = self.path.stat().st_mtime
            source = json.loads(source_text)
        except FileNotFoundError as exc:
            raise RosterError(f"roster file does not exist: {self.path}") from exc
        except json.JSONDecodeError as exc:
            raise RosterError(f"invalid roster JSON: {exc}") from exc
        battle, teams = validate_roster(source)
        digest = roster_hash(teams)
        return RosterSnapshot(
            revision=self._revision + 1,
            content_hash=digest,
            battle=battle,
            teams=teams,
            captured_at=datetime.fromtimestamp(
                modified_at, tz=timezone.utc
            ).isoformat(timespec="seconds").replace("+00:00", "Z"),
        )

    def poll(self) -> RosterSnapshot | None:
        try:
            modified_at = self.path.stat().st_mtime
        except FileNotFoundError as exc:
            raise RosterError(f"roster file does not exist: {self.path}") from exc
        if (
            self._minimum_mtime is not None
            and modified_at < self._minimum_mtime
        ):
            return None

        snapshot = self.read()
        fingerprint = self._fingerprint(snapshot)
        source_marker = f"{fingerprint}:{self.path.stat().st_mtime_ns}"
        if source_marker == self._legacy_ignored_marker:
            return None
        self._legacy_ignored_marker = None
        self._minimum_mtime = None
        if self._resume_content_hash is not None:
            resume_content_hash = self._resume_content_hash
            self._resume_content_hash = None
            if snapshot.content_hash == resume_content_hash:
                self._last_fingerprint = fingerprint
                return None
        if fingerprint == self._last_fingerprint:
            return None
        self._revision += 1
        self._last_fingerprint = fingerprint
        return RosterSnapshot(
            revision=self._revision,
            content_hash=snapshot.content_hash,
            battle=snapshot.battle,
            teams=snapshot.teams,
            captured_at=snapshot.captured_at,
            provider=snapshot.provider,
        )

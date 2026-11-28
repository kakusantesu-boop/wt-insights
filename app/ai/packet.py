"""Build a deterministic, bounded model input from a live-match snapshot."""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any

PACKET_VERSION = "wt-match-summary-packet.v1"
MAX_PLAYERS_HARD_LIMIT = 32
MAX_VEHICLES_PER_PLAYER = 3

_PLAYER_METRICS = (
    ("battles", "battles"),
    ("winrate_percent", "winrate"),
    ("kd", "kd"),
    ("kr", "kr"),
    ("average_score", "average_score"),
    ("threat_score", "threat_score"),
)
_VEHICLE_METRICS = (
    ("missions", "missions"),
    ("spawns", "spawns"),
    ("winrate_percent", "winrate"),
    ("kd", "kd"),
    ("kr", "kr"),
    ("threat_score", "threat_score"),
)
_LEADER_METRICS = (
    "threat_score",
    "winrate_percent",
    "kd",
    "kr",
    "average_score",
)


class PacketError(ValueError):
    """The live snapshot cannot be converted into a safe summary packet."""


def _text(value: Any, *, limit: int) -> str | None:
    if value is None:
        return None
    normalized = unicodedata.normalize("NFKC", str(value))
    normalized = "".join(
        character
        for character in normalized
        if character >= " " and character != "\x7f"
    ).strip()
    return normalized[:limit] or None


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _integer(value: Any, *, minimum: int = 0) -> int | None:
    number = _number(value)
    if number is None:
        return None
    integer = int(number)
    return integer if integer == number and integer >= minimum else None


def _compact_vehicle(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    name = _text(
        raw.get("name") or raw.get("vehicle_name") or raw.get("vehicle"),
        limit=80,
    )
    if not name:
        return None

    compact: dict[str, Any] = {"name": name}
    for target, source in _VEHICLE_METRICS:
        value = _number(raw.get(source))
        if value is not None:
            compact[target] = value
    return compact


def _compact_player(raw: Any, *, source_index: int) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise PacketError("team player entries must be objects")

    name = _text(raw.get("name") or raw.get("raw_name"), limit=64)
    if not name:
        name = f"unknown-player-{source_index + 1}"
    row = _integer(raw.get("row"))
    userid = _integer(raw.get("userid"), minimum=1)

    player: dict[str, Any] = {
        "row": row if row is not None else source_index,
        "name": name,
        "userid": userid,
        "stats_state": _text(raw.get("stats_state"), limit=24) or "unknown",
        "refresh_state": _text(raw.get("refresh_state"), limit=24) or "unknown",
    }
    grade = _text(raw.get("threat_grade"), limit=8)
    if grade:
        player["threat_grade"] = grade
    for target, source in _PLAYER_METRICS:
        value = _number(raw.get(source))
        if value is not None:
            player[target] = value

    vehicles = raw.get("notable_vehicles")
    if vehicles is None:
        vehicles = raw.get("vehicles")
    compact_vehicles: list[dict[str, Any]] = []
    if isinstance(vehicles, Sequence) and not isinstance(vehicles, (str, bytes)):
        for raw_vehicle in vehicles:
            compact = _compact_vehicle(raw_vehicle)
            if compact is not None:
                compact_vehicles.append(compact)
            if len(compact_vehicles) >= MAX_VEHICLES_PER_PLAYER:
                break
    player["notable_vehicles"] = compact_vehicles
    player["_source_index"] = source_index
    return player


def _rank_key(player: Mapping[str, Any]) -> tuple[Any, ...]:
    score = _number(player.get("threat_score"))
    return (
        score is None,
        -(score or 0),
        int(player["row"]),
        str(player["name"]).casefold(),
        int(player["_source_index"]),
    )


def _rank_players(raw_players: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_players, Sequence) or isinstance(raw_players, (str, bytes)):
        raise PacketError("each team must be a list of players")
    players = [
        _compact_player(raw, source_index=index)
        for index, raw in enumerate(raw_players)
    ]
    players.sort(key=_rank_key)
    for rank, player in enumerate(players, start=1):
        player["rank"] = rank
        player.pop("_source_index", None)
    return players


def _leader(players: Sequence[Mapping[str, Any]], metric: str) -> dict[str, Any] | None:
    candidates = [
        player for player in players if _number(player.get(metric)) is not None
    ]
    if not candidates:
        return None
    winner = min(
        candidates,
        key=lambda player: (
            -float(player[metric]),
            int(player["rank"]),
            int(player["row"]),
            str(player["name"]).casefold(),
        ),
    )
    return {
        "metric": metric,
        "value": winner[metric],
        "rank": winner["rank"],
        "userid": winner["userid"],
        "name": winner["name"],
    }


def _progress(snapshot: Mapping[str, Any]) -> dict[str, int]:
    raw = snapshot.get("progress")
    raw = raw if isinstance(raw, Mapping) else {}
    recognized = _integer(raw.get("recognized")) or 0
    resolved = min(recognized, _integer(raw.get("resolved")) or 0)
    ready = min(recognized, _integer(raw.get("ready")) or 0)
    return {
        "recognized": recognized,
        "resolved": resolved,
        "ready": ready,
        "missing_stats": max(0, recognized - ready),
    }


def build_match_packet(
    snapshot: Mapping[str, Any],
    *,
    max_players_per_team: int = 16,
) -> dict[str, Any]:
    """Return a compact JSON-compatible packet whose order is server-owned.

    Players are ranked by the live service's existing threat score, descending.
    Ties use roster row and name for deterministic output.  The model is never
    asked to calculate a ranking itself.
    """

    if not isinstance(snapshot, Mapping):
        raise PacketError("snapshot must be an object")
    if (
        isinstance(max_players_per_team, bool)
        or not isinstance(max_players_per_team, int)
        or not 1 <= max_players_per_team <= MAX_PLAYERS_HARD_LIMIT
    ):
        raise PacketError(
            f"max_players_per_team must be between 1 and {MAX_PLAYERS_HARD_LIMIT}"
        )

    raw_teams = snapshot.get("teams")
    if not isinstance(raw_teams, Mapping):
        raise PacketError("snapshot.teams must be an object")
    battle = snapshot.get("battle")
    battle = battle if isinstance(battle, Mapping) else {}

    ranked = {
        side: _rank_players(raw_teams.get(side, []))
        for side in ("friendly", "enemy")
    }
    teams: dict[str, dict[str, Any]] = {}
    for side, players in ranked.items():
        included = players[:max_players_per_team]
        teams[side] = {
            "total_players": len(players),
            "included_players": len(included),
            "truncated": len(included) < len(players),
            "players": included,
        }

    enemy_leaders = [
        leader
        for metric in _LEADER_METRICS
        if (leader := _leader(ranked["enemy"], metric)) is not None
    ]
    return {
        "schema_version": PACKET_VERSION,
        "session_id": _text(snapshot.get("session_id"), limit=96),
        "state": _text(snapshot.get("state"), limit=24) or "unknown",
        "battle": {
            "domain": _text(battle.get("domain"), limit=24) or "unknown",
            "mode": _text(battle.get("mode"), limit=24) or "unknown",
            "map_name": _text(battle.get("map_name"), limit=96),
        },
        "data_quality": _progress(snapshot),
        "ranking": {
            "policy": "server_threat_score_desc_then_roster_row",
            "enemy_leaders": enemy_leaders,
        },
        "teams": teams,
    }

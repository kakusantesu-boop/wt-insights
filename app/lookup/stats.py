"""Lookup-owned database projections and deterministic scoring."""

from __future__ import annotations

import math
import sqlite3
from typing import Any

MODES = ("arcade", "historical", "simulation")


def eligible_vehicle_types(domain: str, mode: str) -> tuple[str, ...]:
    """Return the product-approved vehicle types for one requested scope."""

    if mode not in MODES:
        return ()
    if domain == "naval":
        return ()
    if domain == "air":
        return ("aircraft",)
    if domain == "ground" and mode == "arcade":
        return ("tank",)
    if domain == "ground":
        return ("tank", "aircraft", "helicopter")
    return ()


def vehicle_detail_policy(domain: str, mode: str) -> str:
    if domain == "naval" and mode in MODES:
        return "disabled_by_product"
    if domain == "air" and mode in MODES:
        return "air_aircraft_top20"
    if domain == "ground" and mode == "arcade":
        return "ground_arcade_tank_top20"
    if domain == "ground" and mode in {"historical", "simulation"}:
        return "ground_mixed_top20"
    return "unsupported_scope"


def leaderboard_summary(
    conn: sqlite3.Connection,
    userid: int,
    scope: str,
    period: str = "total",
) -> dict[str, Any] | None:
    row = conn.execute(
        """SELECT scope, period, victories, sessions, spawns, kills, deaths,
                  score, win_rate, kd, kr, average_score, datetime
           FROM leaderboard_stat
           WHERE user_id = ? AND scope = ? AND period = ?
           ORDER BY datetime DESC, id DESC LIMIT 1""",
        (userid, scope, period),
    ).fetchone()
    return dict(row) if row else None


def _latest_unit_stamp(
    conn: sqlite3.Connection, userid: int
) -> str | None:
    row = conn.execute(
        "SELECT MAX(datetime) FROM unit_stat WHERE user_id = ?", (userid,)
    ).fetchone()
    return row[0] if row else None


def notable_vehicles(
    conn: sqlite3.Connection,
    userid: int,
    *,
    domain: str,
    mode: str,
    limit: int = 3,
    min_spawns: int = 20,
) -> list[dict[str, Any]]:
    """Return deterministic vehicle highlights for overview and AI packets."""

    stamp = _latest_unit_stamp(conn, userid)
    vehicle_types = eligible_vehicle_types(domain, mode)
    if not stamp or not vehicle_types or mode not in MODES or limit <= 0:
        return []
    unit_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(unit)")
    }
    if not {"display_name_en", "vehicle_type"}.issubset(unit_columns):
        return []

    placeholders = ",".join("?" for _ in vehicle_types)
    rows = conn.execute(
        f"""SELECT u.name AS unit, u.display_name, u.display_name_en,
                   s.spawns, s.victories, s.defeats, s.deaths,
                   s.air_kills, s.ground_kills, s.naval_kills
            FROM unit_stat s
            JOIN unit u ON u.id = s.unit_id
            JOIN gamemode g ON g.id = s.gamemode_id
            WHERE s.user_id = ? AND s.datetime = ? AND g.name = ?
              AND u.vehicle_type IN ({placeholders})
              AND s.spawns >= ?""",
        (userid, stamp, mode, *vehicle_types, min_spawns),
    ).fetchall()

    def clamp(value: float) -> float:
        return max(0.0, min(1.0, value))

    ranked: list[dict[str, Any]] = []
    for row in rows:
        spawns = int(row["spawns"] or 0)
        victories = int(row["victories"] or 0)
        defeats = int(row["defeats"] or 0)
        missions = victories + defeats
        deaths = int(row["deaths"] or 0)
        kills = sum(
            int(row[key] or 0)
            for key in ("air_kills", "ground_kills", "naval_kills")
        )
        winrate = 100 * victories / missions if missions else None
        kd = kills / deaths if deaths else None
        kr = kills / spawns if spawns else None
        confidence = clamp(math.sqrt(spawns / 100))
        raw_score = (
            35 * clamp(((kd or 0) - 0.8) / 2.7)
            + 30 * clamp(((kr or 0) - 0.5) / 1.8)
            + 25 * clamp(((winrate or 0) - 45) / 25)
            + 10 * clamp(math.log10(max(spawns, 1)) / 3)
        )
        score = raw_score * (0.65 + 0.35 * confidence)
        ranked.append(
            {
                "name": (
                    row["display_name"]
                    or row["display_name_en"]
                    or row["unit"]
                ),
                "unit": row["unit"],
                "missions": missions,
                "spawns": spawns,
                "winrate": (
                    round(winrate, 1) if winrate is not None else None
                ),
                "kd": round(kd, 2) if kd is not None else None,
                "kr": round(kr, 2) if kr is not None else None,
                "threat_score": round(score, 1),
            }
        )

    ranked.sort(
        key=lambda item: (
            -item["threat_score"],
            -item["spawns"],
            str(item["unit"]),
        )
    )
    return ranked[:limit]


def metric_level(metric: str, value: float | None) -> str | None:
    if value is None:
        return None
    medium, high = {
        "winrate": (0.55, 0.60),
        "kd": (1.5, 2.0),
        "kr": (1.1, 1.5),
        "average_score": (1400.0, 1800.0),
    }[metric]
    if value >= high:
        return "high"
    if value >= medium:
        return "medium"
    return "normal"


def threat(
    stat: dict[str, Any] | None,
) -> tuple[float | None, str | None]:
    if not stat:
        return None, None

    def clamp(value: float) -> float:
        return max(0.0, min(1.0, value))

    winrate = stat.get("win_rate")
    kd = stat.get("kd")
    kr = stat.get("kr")
    average_score = stat.get("average_score")
    sessions = int(stat.get("sessions") or 0)
    raw_score = (
        20 * clamp(((winrate or 0) - 0.45) / 0.25)
        + 25 * clamp(((kd or 0) - 0.5) / 2.5)
        + 20 * clamp(((kr or 0) - 0.5) / 2.0)
        + 25 * clamp(((average_score or 0) - 500) / 2000)
    )
    confidence = clamp((sessions / 200) ** 0.5)
    score = raw_score * confidence + 10 * clamp(sessions / 500)
    grade = (
        "S"
        if score >= 80
        else "A"
        if score >= 65
        else "B"
        if score >= 45
        else "C"
    )
    return round(score, 1), grade

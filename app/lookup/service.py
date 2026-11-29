from __future__ import annotations

import hashlib
import json
import math
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from nickname_text import normalize_nickname

from ..db import TIME_FMT, now_text
from .stats import (
    eligible_vehicle_types,
    leaderboard_summary,
    metric_level,
    notable_vehicles,
    threat,
    vehicle_detail_policy,
)


class LookupJobNotFound(LookupError):
    pass


class LookupIdempotencyConflict(ValueError):
    pass


class LookupResultPending(RuntimeError):
    pass


class LookupResultCorrupt(RuntimeError):
    pass


RESULT_PACKET_VERSION = 1
RESULT_PACKET_SCHEMA = "wt-player-match-result.v1"
PLAYER_PACKET_SCHEMA = "wt-player-match-packet.v1"
PLAYER_REF_PREFIX = "user:"
TOP_VEHICLE_LIMIT = 20
_RESULT_PREPARE_ATTEMPTS = 3
_JOB_LIGHT_COLUMNS = (
    "id, client_key_fingerprint, client_request_id, request_hash, scope, state, "
    "created_at, updated_at, expires_at, completed_at, result_hash, "
    "result_generated_at, owner_user_id"
)
_CATALOG_COLUMNS = (
    "display_name",
    "display_name_full",
    "display_name_en",
    "vehicle_type",
    "vehicle_type_zh",
    "vehicle_class",
    "vehicle_class_zh",
    "tech_rank",
    "br_arcade",
    "br_historical",
    "br_simulation",
    "er_arcade",
    "er_historical",
    "er_simulation",
)


SCOPE_CONTEXT: dict[str, tuple[str, str]] = {
    "air_arcade": ("air", "arcade"),
    "air_realistic": ("air", "historical"),
    "air_simulation": ("air", "simulation"),
    "tank_arcade": ("ground", "arcade"),
    "tank_realistic": ("ground", "historical"),
    "tank_simulation": ("ground", "simulation"),
    "naval_arcade": ("naval", "arcade"),
    "naval_realistic": ("naval", "historical"),
    "naval_simulation": ("naval", "simulation"),
}

TERMINAL_RESOLUTION_STATES = {"not_found", "ambiguous", "failed"}
TERMINAL_STATS_STATES = {"ready", "no_stats", "failed"}
_RESULT_ENTRY_COLUMNS = (
    "job_id",
    "ordinal",
    "entry_id",
    "nickname",
    "user_id",
    "resolution_state",
    "stats_state",
    "refresh_state",
    "last_error",
    "updated_at",
)


def _expiry_text(ttl_seconds: int) -> str:
    ttl_seconds = max(1, int(ttl_seconds))
    return (
        datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)
    ).strftime(TIME_FMT)


def _canonical_request(
    *, client_request_id: str, scope: str, entries: list[dict[str, str]]
) -> tuple[str, list[dict[str, str]]]:
    normalized = [
        {
            "entry_id": str(entry["entry_id"]).strip(),
            "nickname": normalize_nickname(entry["nickname"]),
        }
        for entry in entries
    ]
    body = json.dumps(
        {
            "client_request_id": client_request_id,
            "scope": scope,
            "entries": normalized,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest(), normalized


def find_job_by_request(
    conn: sqlite3.Connection,
    *,
    fingerprint: str,
    client_request_id: str,
) -> sqlite3.Row | None:
    return conn.execute(
        f"""SELECT {_JOB_LIGHT_COLUMNS} FROM lookup_job
            WHERE client_key_fingerprint = ? AND client_request_id = ?""",
        (fingerprint, client_request_id),
    ).fetchone()


def create_job(
    conn: sqlite3.Connection,
    *,
    fingerprint: str,
    client_request_id: str,
    scope: str,
    entries: list[dict[str, str]],
    ttl_seconds: int,
    owner_user_id: int | None = None,
) -> tuple[str, bool]:
    """owner_user_id：设备令牌所属的站点用户，worker 按其每日配额计量上游抓取。"""
    if scope not in SCOPE_CONTEXT:
        raise ValueError(f"unsupported lookup scope: {scope}")
    request_hash, normalized = _canonical_request(
        client_request_id=client_request_id,
        scope=scope,
        entries=entries,
    )
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = find_job_by_request(
            conn,
            fingerprint=fingerprint,
            client_request_id=client_request_id,
        )
        if existing is not None:
            if existing["request_hash"] != request_hash:
                raise LookupIdempotencyConflict(
                    "client_request_id was already used with another payload"
                )
            job_id = existing["id"]
            created = False
        else:
            job_id = "j_" + secrets.token_urlsafe(18)
            now = now_text()
            conn.execute(
                """INSERT INTO lookup_job
                   (id, client_key_fingerprint, client_request_id, request_hash,
                    scope, state, created_at, updated_at, expires_at, owner_user_id)
                   VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?)""",
                (
                    job_id,
                    fingerprint,
                    client_request_id,
                    request_hash,
                    scope,
                    now,
                    now,
                    _expiry_text(ttl_seconds),
                    owner_user_id,
                ),
            )
            conn.executemany(
                """INSERT INTO lookup_entry
                   (job_id, ordinal, entry_id, nickname, resolution_state,
                    stats_state, refresh_state, updated_at)
                   VALUES (?, ?, ?, ?, 'pending', 'pending', 'queued', ?)""",
                [
                    (
                        job_id,
                        index,
                        entry["entry_id"],
                        entry["nickname"],
                        now,
                    )
                    for index, entry in enumerate(normalized)
                ],
            )
            created = True
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return job_id, created


def delete_job(
    conn: sqlite3.Connection, *, job_id: str, fingerprint: str
) -> bool:
    cursor = conn.execute(
        "DELETE FROM lookup_job WHERE id = ? AND client_key_fingerprint = ?",
        (job_id, fingerprint),
    )
    return bool(cursor.rowcount)


def _job_row(
    conn: sqlite3.Connection, job_id: str, fingerprint: str | None = None
) -> sqlite3.Row:
    if fingerprint is None:
        row = conn.execute(
            f"SELECT {_JOB_LIGHT_COLUMNS} FROM lookup_job WHERE id = ?",
            (job_id,),
        ).fetchone()
    else:
        row = conn.execute(
            f"""SELECT {_JOB_LIGHT_COLUMNS} FROM lookup_job
                WHERE id = ? AND client_key_fingerprint = ?""",
            (job_id, fingerprint),
        ).fetchone()
    if row is None:
        raise LookupJobNotFound(job_id)
    return row


def _is_terminal(row: sqlite3.Row) -> bool:
    return (
        row["resolution_state"] in TERMINAL_RESOLUTION_STATES
        or (
            row["resolution_state"] == "resolved"
            and row["stats_state"] in TERMINAL_STATS_STATES
        )
    )


def _job_entries_complete(conn: sqlite3.Connection, job_id: str) -> bool:
    rows = conn.execute(
        """SELECT resolution_state, stats_state
           FROM lookup_entry WHERE job_id = ?""",
        (job_id,),
    ).fetchall()
    return bool(rows) and all(_is_terminal(row) for row in rows)


def _result_entry_rows(
    conn: sqlite3.Connection, job_id: str
) -> list[sqlite3.Row]:
    columns = ", ".join(_RESULT_ENTRY_COLUMNS)
    return conn.execute(
        f"""SELECT {columns}
            FROM lookup_entry WHERE job_id = ? ORDER BY ordinal""",
        (job_id,),
    ).fetchall()


def _entry_snapshot_digest(rows: list[sqlite3.Row]) -> str:
    canonical = json.dumps(
        [
            [row[column] for column in _RESULT_ENTRY_COLUMNS]
            for row in rows
        ],
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _result_status(
    conn: sqlite3.Connection,
    job_id: str,
    fingerprint: str | None = None,
) -> sqlite3.Row:
    owner_sql = (
        " AND client_key_fingerprint = ?" if fingerprint is not None else ""
    )
    params: tuple[Any, ...] = (
        (job_id, fingerprint) if fingerprint is not None else (job_id,)
    )
    row = conn.execute(
        f"""SELECT state, result_json IS NOT NULL AS has_result
            FROM lookup_job WHERE id = ?{owner_sql}""",
        params,
    ).fetchone()
    if row is None:
        raise LookupJobNotFound(job_id)
    return row


def update_job_state(conn: sqlite3.Connection, job_id: str) -> tuple[str, bool]:
    for _attempt in range(_RESULT_PREPARE_ATTEMPTS):
        _job_row(conn, job_id)
        complete = _job_entries_complete(conn, job_id)
        prepared: tuple[str, str, str, str] | None = None
        if complete:
            status = _result_status(conn, job_id)
            if status["state"] == "completed" and status["has_result"]:
                return "completed", False
            generated_at = now_text()
            stored, digest, entry_digest = _prepare_completed_result(
                conn,
                job_id,
                generated_at=generated_at,
            )
            prepared = stored, digest, generated_at, entry_digest

        # Packet reads and JSON construction happen above, without a write
        # lock. The lock only rechecks the 64 bounded entry records, verifies
        # their snapshot digest, and claims the immutable transition.
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = _job_row(conn, job_id)
            complete = _job_entries_complete(conn, job_id)
            if complete:
                current_status = _result_status(conn, job_id)
                if (
                    current_status["state"] == "completed"
                    and current_status["has_result"]
                ):
                    conn.execute("ROLLBACK")
                    return "completed", False
                if prepared is None:
                    conn.execute("ROLLBACK")
                    continue
                current_entry_digest = _entry_snapshot_digest(
                    _result_entry_rows(conn, job_id)
                )
                if current_entry_digest != prepared[3]:
                    conn.execute("ROLLBACK")
                    continue

                stored, digest, generated_at, _entry_digest = prepared
                now = now_text()
                newly_complete = current["state"] != "completed"
                conn.execute(
                    """UPDATE lookup_job
                       SET state = 'completed', updated_at = ?,
                           completed_at = COALESCE(completed_at, ?),
                           result_json = COALESCE(result_json, ?),
                           result_hash = CASE
                             WHEN result_json IS NULL THEN ?
                             ELSE result_hash END,
                           result_generated_at = CASE
                             WHEN result_json IS NULL THEN ?
                             ELSE result_generated_at END
                       WHERE id = ?""",
                    (
                        now,
                        now,
                        stored,
                        digest,
                        generated_at,
                        job_id,
                    ),
                )
                state = "completed"
            else:
                now = now_text()
                conn.execute(
                    """UPDATE lookup_job
                       SET state = 'processing', updated_at = ?,
                           completed_at = NULL
                       WHERE id = ?""",
                    (now, job_id),
                )
                state = "processing"
                newly_complete = False
            conn.execute("COMMIT")
            return state, newly_complete
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    # Continuous terminal-to-terminal churn is not a reason to hold the VPS
    # write lock or persist a stale packet. Leave the job retryable.
    status = _result_status(conn, job_id)
    if status["state"] == "completed" and status["has_result"]:
        return "completed", False
    return "processing", False


def set_entry(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    entry_id: str,
    user_id: int | None = None,
    resolution_state: str,
    stats_state: str,
    refresh_state: str,
    last_error: str | None = None,
) -> bool:
    safe_error = (
        last_error.replace("\r", " ").replace("\n", " ")[:240]
        if last_error
        else None
    )
    cursor = conn.execute(
        """UPDATE lookup_entry
           SET user_id = ?, resolution_state = ?, stats_state = ?,
               refresh_state = ?, last_error = ?, updated_at = ?
           WHERE job_id = ? AND entry_id = ?""",
        (
            user_id,
            resolution_state,
            stats_state,
            refresh_state,
            safe_error,
            now_text(),
            job_id,
            entry_id,
        ),
    )
    if cursor.rowcount:
        conn.execute(
            "UPDATE lookup_job SET state = 'processing', updated_at = ? WHERE id = ?",
            (now_text(), job_id),
        )
    return bool(cursor.rowcount)


def active_job_counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {
        row["client_key_fingerprint"]: int(row["amount"])
        for row in conn.execute(
            """SELECT client_key_fingerprint, COUNT(*) AS amount
               FROM lookup_job
               WHERE state <> 'completed' AND expires_at > datetime('now')
               GROUP BY client_key_fingerprint"""
        )
    }


def cleanup_expired_jobs(conn: sqlite3.Connection) -> list[str]:
    # Claim and delete the expired rows under the same write transaction.
    # Without BEGIN IMMEDIATE, two request threads can both observe one job
    # before either DELETE commits and both release the same in-memory quota.
    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            """SELECT id, client_key_fingerprint, state
               FROM lookup_job
               WHERE expires_at <= datetime('now')
               ORDER BY id"""
        ).fetchall()
        if rows:
            conn.executemany(
                "DELETE FROM lookup_job WHERE id = ?",
                [(row["id"],) for row in rows],
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    # Completed jobs released their quota when the worker completed them.
    # They still expire and are deleted, but must not release another job's
    # quota slot for the same API key.
    return [
        row["client_key_fingerprint"]
        for row in rows
        if row["state"] != "completed"
    ]


def pending_job_ids(conn: sqlite3.Connection, *, limit: int) -> list[str]:
    return [
        row["id"]
        for row in conn.execute(
            """SELECT id FROM lookup_job
               WHERE state <> 'completed' AND expires_at > datetime('now')
               ORDER BY created_at ASC LIMIT ?""",
            (max(1, int(limit)),),
        )
    ]


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _integer(value: Any, *, minimum: int = 0) -> int:
    if isinstance(value, bool):
        return minimum
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return minimum
    return max(minimum, number)


def _ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator > 0 else None


def _text(value: Any, *, maximum: int = 2048) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:maximum] if value else None


def _collection(rows: list[dict[str, Any]], *, as_of: str | None) -> dict[str, Any]:
    return {
        "as_of": as_of,
        "total": len(rows),
        "included": len(rows),
        "truncated": False,
        "partial": False,
        "rows": rows,
    }


def _catalog_projection(conn: sqlite3.Connection, alias: str = "u") -> tuple[str, set[str]]:
    available = {
        row["name"] for row in conn.execute("PRAGMA table_info(unit)")
    }
    selected = set(_CATALOG_COLUMNS) & available
    columns = [
        f"{alias}.{name} AS {name}" if name in selected else f"NULL AS {name}"
        for name in _CATALOG_COLUMNS
    ]
    return ", ".join(columns), selected


def _profile_packet(
    conn: sqlite3.Connection, userid: int
) -> dict[str, Any] | None:
    row = conn.execute(
        """SELECT u.id AS userid, u.nickname, u.clan_member_role_id,
                  u.last_day, u.register_day, u.icon_id, u.datetime,
                  c.tag AS clan_tag, c.name AS clan_name, c.type AS clan_type
           FROM user u LEFT JOIN clan c ON c.id = u.clan_id
           WHERE u.id = ?""",
        (userid,),
    ).fetchone()
    if row is None:
        return None
    clan_values = {
        "tag": _text(row["clan_tag"], maximum=80),
        "name": _text(row["clan_name"], maximum=160),
        "type": _text(row["clan_type"], maximum=80),
        "member_role": _text(row["clan_member_role_id"], maximum=80),
    }
    return {
        "userid": int(row["userid"]),
        "nickname": _text(row["nickname"], maximum=64),
        "clan": (
            clan_values
            if any(value is not None for value in clan_values.values())
            else None
        ),
        "last_day": _text(row["last_day"], maximum=40),
        "register_day": _text(row["register_day"], maximum=40),
        "icon": _text(row["icon_id"], maximum=512),
        "profile_updated_at": _text(row["datetime"], maximum=40),
    }


def _leaderboard_row(row: sqlite3.Row) -> dict[str, Any]:
    victories = _integer(row["victories"])
    sessions = _integer(row["sessions"])
    spawns = _integer(row["spawns"])
    kills = _integer(row["kills"])
    deaths = _integer(row["deaths"])
    score = _integer(row["score"])
    win_rate = _finite(row["win_rate"])
    kd = _finite(row["kd"])
    kr = _finite(row["kr"])
    average_score = _finite(row["average_score"])
    safe_win_rate = win_rate if win_rate is not None else _ratio(victories, sessions)
    return {
        "scope": _text(row["scope"], maximum=40),
        "period": _text(row["period"], maximum=40),
        "victories": victories,
        "sessions": sessions,
        "spawns": spawns,
        "kills": kills,
        "deaths": deaths,
        "score": score,
        "win_rate": safe_win_rate,
        "winrate_percent": safe_win_rate * 100 if safe_win_rate is not None else None,
        "kd": kd if kd is not None else _ratio(kills, deaths),
        "kr": kr if kr is not None else _ratio(kills, spawns),
        "average_score": (
            average_score
            if average_score is not None
            else _ratio(score, sessions)
        ),
        "datetime": _text(row["datetime"], maximum=40),
    }


def _total_scope_packets(
    conn: sqlite3.Connection,
    userid: int,
    requested_scope: str,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    rows = conn.execute(
        """WITH ranked AS (
             SELECT scope, period, victories, sessions, spawns, kills, deaths,
                    score, win_rate, kd, kr, average_score, datetime,
                    ROW_NUMBER() OVER (
                      PARTITION BY scope
                      ORDER BY datetime DESC, id DESC
                    ) AS rn
             FROM leaderboard_stat
             WHERE user_id = ? AND period = 'total'
           )
           SELECT scope, period, victories, sessions, spawns, kills, deaths,
                  score, win_rate, kd, kr, average_score, datetime
           FROM ranked WHERE rn = 1 ORDER BY scope""",
        (userid,),
    ).fetchall()
    full_rows = [
        _leaderboard_row(row)
        for row in rows
        if row["scope"] in SCOPE_CONTEXT
    ]
    requested = next(
        (row for row in full_rows if row["scope"] == requested_scope),
        None,
    )
    compact = [
        {
            key: row[key]
            for key in (
                "scope",
                "period",
                "sessions",
                "win_rate",
                "winrate_percent",
                "kd",
                "kr",
                "average_score",
                "datetime",
            )
        }
        for row in full_rows
    ]
    as_of = max(
        (row["datetime"] for row in compact if row["datetime"]),
        default=None,
    )
    return requested, _collection(compact, as_of=as_of)


def _top_vehicle_packet(
    conn: sqlite3.Connection,
    userid: int,
    *,
    domain: str,
    mode: str,
) -> dict[str, Any]:
    stamp_row = conn.execute(
        "SELECT MAX(datetime) AS stamp FROM unit_stat WHERE user_id = ?",
        (userid,),
    ).fetchone()
    stamp = _text(stamp_row["stamp"], maximum=40) if stamp_row else None
    catalog_sql, catalog_columns = _catalog_projection(conn)
    vehicle_types = eligible_vehicle_types(domain, mode)
    policy = vehicle_detail_policy(domain, mode)
    if not vehicle_types:
        return {
            **_collection([], as_of=stamp),
            "catalog_enriched": False,
            "filter_applied": False,
            "policy": policy,
            "reason": "naval vehicle details are disabled by product policy",
        }
    if "vehicle_type" not in catalog_columns:
        return {
            **_collection([], as_of=stamp),
            "catalog_enriched": False,
            "filter_applied": False,
            "partial": True,
            "policy": policy,
            "reason": "vehicle catalog type is unavailable; domain was not guessed",
        }
    if stamp is None:
        return {
            **_collection([], as_of=None),
            "catalog_enriched": True,
            "filter_applied": True,
            "policy": policy,
            "reason": None,
        }

    placeholders = ",".join("?" for _ in vehicle_types)
    shared_params = (userid, stamp, mode, *vehicle_types)
    total_row = conn.execute(
        f"""WITH ranked AS (
              SELECT *, ROW_NUMBER() OVER (
                PARTITION BY unit_id, gamemode_id
                ORDER BY datetime DESC, id DESC
              ) AS rn
              FROM unit_stat WHERE user_id = ? AND datetime = ?
            )
            SELECT COUNT(*) AS amount
            FROM ranked s
            JOIN unit u ON u.id = s.unit_id
            JOIN gamemode g ON g.id = s.gamemode_id
            WHERE s.rn = 1 AND g.name = ?
              AND u.vehicle_type IN ({placeholders})""",
        shared_params,
    ).fetchone()
    total = int(total_row["amount"] or 0) if total_row else 0
    rows = conn.execute(
        f"""WITH ranked AS (
              SELECT *, ROW_NUMBER() OVER (
                PARTITION BY unit_id, gamemode_id
                ORDER BY datetime DESC, id DESC
              ) AS rn
              FROM unit_stat WHERE user_id = ? AND datetime = ?
            )
            SELECT u.name AS unit, g.name AS mode, co.name AS country,
                   s.spawns, s.victories, s.defeats, s.deaths,
                   s.air_kills, s.ground_kills, s.naval_kills,
                   s.silver_lions, s.experience, s.was_in_lineup,
                   s.datetime, {catalog_sql}
            FROM ranked s
            JOIN unit u ON u.id = s.unit_id
            JOIN gamemode g ON g.id = s.gamemode_id
            LEFT JOIN country co ON co.id = u.country_id
            WHERE s.rn = 1 AND g.name = ?
              AND u.vehicle_type IN ({placeholders})
            ORDER BY COALESCE(s.spawns, 0) DESC, u.name
            LIMIT ?""",
        (*shared_params, TOP_VEHICLE_LIMIT),
    ).fetchall()
    output: list[dict[str, Any]] = []
    battle_rating_key = f"br_{mode}"
    for row in rows:
        spawns = _integer(row["spawns"])
        victories = _integer(row["victories"])
        defeats = _integer(row["defeats"])
        missions = victories + defeats
        deaths = _integer(row["deaths"])
        air_kills = _integer(row["air_kills"])
        ground_kills = _integer(row["ground_kills"])
        naval_kills = _integer(row["naval_kills"])
        kills = air_kills + ground_kills + naval_kills
        output.append(
            {
                "unit": _text(row["unit"], maximum=160),
                "mode": _text(row["mode"], maximum=40),
                "country": _text(row["country"], maximum=80),
                "spawns": spawns,
                "victories": victories,
                "defeats": defeats,
                "missions": missions,
                "deaths": deaths,
                "air_kills": air_kills,
                "ground_kills": ground_kills,
                "naval_kills": naval_kills,
                "kills": kills,
                "silver_lions": _integer(row["silver_lions"]),
                "experience": _integer(row["experience"]),
                "was_in_lineup": _integer(row["was_in_lineup"]),
                "win_rate": _ratio(victories, missions),
                "winrate_percent": (
                    100 * victories / missions if missions else None
                ),
                "kd": _ratio(kills, deaths),
                "kr": _ratio(kills, spawns),
                "datetime": _text(row["datetime"], maximum=40),
                "catalog": {
                    "display_name": _text(row["display_name"], maximum=256),
                    "display_name_full": _text(
                        row["display_name_full"], maximum=256
                    ),
                    "display_name_en": _text(
                        row["display_name_en"], maximum=256
                    ),
                    "vehicle_type": _text(row["vehicle_type"], maximum=40),
                    "vehicle_type_zh": _text(
                        row["vehicle_type_zh"], maximum=40
                    ),
                    "vehicle_class": _text(
                        row["vehicle_class"], maximum=80
                    ),
                    "vehicle_class_zh": _text(
                        row["vehicle_class_zh"], maximum=80
                    ),
                    "tech_rank": _finite(row["tech_rank"]),
                    "battle_rating": _finite(row[battle_rating_key]),
                },
            }
        )
    return {
        "as_of": stamp,
        "total": total,
        "included": len(output),
        "truncated": total > len(output),
        "partial": False,
        "rows": output,
        "catalog_enriched": True,
        "filter_applied": True,
        "policy": policy,
        "reason": None,
    }


def _player_match_packet(
    conn: sqlite3.Connection,
    userid: int,
    scope: str,
    *,
    identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    domain, mode = SCOPE_CONTEXT[scope]
    if identity is None:
        identity = _profile_packet(conn, userid)
    requested, total_summaries = _total_scope_packets(
        conn,
        userid,
        scope,
    )
    top_vehicles = _top_vehicle_packet(
        conn,
        userid,
        domain=domain,
        mode=mode,
    )
    return {
        "schema": PLAYER_PACKET_SCHEMA,
        "version": RESULT_PACKET_VERSION,
        "bounded": True,
        "identity": identity,
        "detail_path": f"/p/{userid}",
        "freshness": {
            "profile_as_of": (
                identity.get("profile_updated_at") if identity else None
            ),
            "requested_scope_as_of": (
                requested.get("datetime") if requested else None
            ),
            "vehicles_as_of": top_vehicles["as_of"],
        },
        "requested_scope": {
            "scope": scope,
            "domain": domain,
            "mode": mode,
            "aggregate": requested,
        },
        "total_scope_summaries": total_summaries,
        "top_vehicles": top_vehicles,
        "limits": {"top_vehicles": TOP_VEHICLE_LIMIT},
    }


def _overview_snapshot(
    conn: sqlite3.Connection,
    job: sqlite3.Row,
    *,
    base_url: str | None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    domain, mode = SCOPE_CONTEXT[job["scope"]]
    output: list[dict[str, Any]] = []
    terminal = resolved = ready = 0
    stat_cache: dict[int, dict[str, Any] | None] = {}
    notable_cache: dict[int, list[dict[str, Any]]] = {}
    rows = conn.execute(
        """SELECT le.*, u.nickname AS resolved_name,
                  u.datetime AS profile_updated_at
           FROM lookup_entry le
           LEFT JOIN user u ON u.id = le.user_id
           WHERE le.job_id = ? ORDER BY le.ordinal""",
        (job["id"],),
    ).fetchall()
    for row in rows:
        if _is_terminal(row):
            terminal += 1
        if row["user_id"]:
            resolved += 1
        userid = int(row["user_id"]) if row["user_id"] else None
        if userid is not None and userid not in stat_cache:
            stat_cache[userid] = leaderboard_summary(
                conn,
                userid,
                job["scope"],
            )
        stat = stat_cache.get(userid) if userid is not None else None
        has_stats = bool(stat and int(stat.get("sessions") or 0) > 0)
        if has_stats:
            ready += 1
        safe_stat = (
            {
                **stat,
                "win_rate": _finite(stat.get("win_rate")),
                "kd": _finite(stat.get("kd")),
                "kr": _finite(stat.get("kr")),
                "average_score": _finite(stat.get("average_score")),
            }
            if stat
            else None
        )
        if has_stats and userid is not None and userid not in notable_cache:
            notable_cache[userid] = notable_vehicles(
                conn,
                userid,
                domain=domain,
                mode=mode,
            )
        notable = notable_cache.get(userid, []) if userid is not None else []
        threat_score, threat_grade = threat(
            safe_stat if has_stats else None
        )
        detail_path = f"/p/{row['user_id']}" if row["user_id"] else None
        detail_url = (
            f"{base_url.rstrip('/')}{detail_path}"
            if detail_path and base_url
            else detail_path
        )
        output.append(
            {
                "entry_id": row["entry_id"],
                "nickname": row["nickname"],
                "name": row["resolved_name"] or row["nickname"],
                "resolution_state": row["resolution_state"],
                "stats_state": row["stats_state"],
                "refresh_state": row["refresh_state"],
                "userid": row["user_id"],
                "battles": stat["sessions"] if has_stats else None,
                "winrate": (
                    round(stat["win_rate"] * 100, 1)
                    if has_stats and _finite(stat["win_rate"]) is not None
                    else None
                ),
                "kd": (
                    round(stat["kd"], 2)
                    if has_stats and _finite(stat["kd"]) is not None
                    else None
                ),
                "kr": (
                    round(stat["kr"], 2)
                    if has_stats and _finite(stat["kr"]) is not None
                    else None
                ),
                "average_score": (
                    round(stat["average_score"])
                    if has_stats and _finite(stat["average_score"]) is not None
                    else None
                ),
                "data_age": stat["datetime"] if stat else None,
                "notable_vehicles": notable,
                "detail_url": detail_url,
                "threat_score": threat_score,
                "threat_grade": threat_grade,
                "metric_levels": {
                    key: metric_level(
                        key,
                        safe_stat.get(source)
                        if has_stats and safe_stat
                        else None,
                    )
                    for key, source in (
                        ("winrate", "win_rate"),
                        ("kd", "kd"),
                        ("kr", "kr"),
                        ("average_score", "average_score"),
                    )
                },
                "profile_updated_at": row["profile_updated_at"],
                "last_error": row["last_error"],
            }
        )
    return output, {
        "total": len(rows),
        "terminal": terminal,
        "resolved": resolved,
        "ready": ready,
    }


def _build_completed_result(
    conn: sqlite3.Connection,
    job_id: str,
    *,
    generated_at: str,
) -> tuple[str, str, str]:
    job = _job_row(conn, job_id)
    rows = _result_entry_rows(conn, job_id)
    if not rows or not all(_is_terminal(row) for row in rows):
        raise LookupResultPending(job_id)
    entry_digest = _entry_snapshot_digest(rows)
    overview, progress = _overview_snapshot(conn, job, base_url=None)
    entries: list[dict[str, Any]] = []
    players: dict[str, dict[str, Any]] = {}
    profile_cache: dict[int, dict[str, Any] | None] = {}
    for row, item in zip(rows, overview, strict=True):
        userid = int(row["user_id"]) if row["user_id"] else None
        detail_path = f"/p/{userid}" if userid is not None else None
        identity = None
        if userid is not None:
            if userid not in profile_cache:
                profile_cache[userid] = _profile_packet(conn, userid)
            identity = profile_cache[userid]
        player_ref = (
            f"{PLAYER_REF_PREFIX}{userid}"
            if userid is not None and identity is not None
            else None
        )
        item["detail_url"] = detail_path
        item["detail_path"] = detail_path
        item["player_ref"] = player_ref
        if player_ref is not None and player_ref not in players:
            player_packet = _player_match_packet(
                conn,
                userid,
                str(job["scope"]),
                identity=identity,
            )
            packet_identity = player_packet.get("identity")
            if (
                not isinstance(packet_identity, dict)
                or packet_identity.get("userid") != userid
            ):
                raise LookupResultCorrupt(job_id)
            players[player_ref] = {
                "player_ref": player_ref,
                "userid": userid,
                "player_packet": player_packet,
            }
        entries.append(item)
    payload = {
        "packet_version": RESULT_PACKET_VERSION,
        "packet_schema": RESULT_PACKET_SCHEMA,
        "job_id": job["id"],
        "client_request_id": job["client_request_id"],
        "scope": job["scope"],
        "state": "completed",
        "generated_at": generated_at,
        "expires_at": job["expires_at"],
        "progress": progress,
        "entries": entries,
        "players": list(players.values()),
    }
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    payload["packet_hash"] = digest
    stored = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return stored, digest, entry_digest


def _prepare_completed_result(
    conn: sqlite3.Connection,
    job_id: str,
    *,
    generated_at: str,
) -> tuple[str, str, str]:
    conn.execute("BEGIN")
    try:
        prepared = _build_completed_result(
            conn,
            job_id,
            generated_at=generated_at,
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return prepared


def _persist_completed_result(
    conn: sqlite3.Connection,
    job_id: str,
    *,
    fingerprint: str,
) -> None:
    for _attempt in range(_RESULT_PREPARE_ATTEMPTS):
        status = _result_status(conn, job_id, fingerprint)
        if status["state"] != "completed":
            raise LookupResultPending(job_id)
        if status["has_result"]:
            return

        generated_at = now_text()
        stored, digest, entry_digest = _prepare_completed_result(
            conn,
            job_id,
            generated_at=generated_at,
        )
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = _result_status(conn, job_id, fingerprint)
            if current["state"] != "completed":
                raise LookupResultPending(job_id)
            if current["has_result"]:
                conn.execute("ROLLBACK")
                return
            current_entry_digest = _entry_snapshot_digest(
                _result_entry_rows(conn, job_id)
            )
            if current_entry_digest != entry_digest:
                conn.execute("ROLLBACK")
                continue
            conn.execute(
                """UPDATE lookup_job
                   SET result_json = ?, result_hash = ?,
                       result_generated_at = ?
                   WHERE id = ? AND client_key_fingerprint = ?
                     AND state = 'completed' AND result_json IS NULL""",
                (stored, digest, generated_at, job_id, fingerprint),
            )
            conn.execute("COMMIT")
            return
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    raise LookupResultPending(job_id)


def _result_row(
    conn: sqlite3.Connection,
    job_id: str,
    *,
    fingerprint: str,
) -> sqlite3.Row:
    row = conn.execute(
        """SELECT id, state, result_json, result_hash, result_generated_at
           FROM lookup_job
           WHERE id = ? AND client_key_fingerprint = ?""",
        (job_id, fingerprint),
    ).fetchone()
    if row is None:
        raise LookupJobNotFound(job_id)
    return row


def completed_result(
    conn: sqlite3.Connection,
    job_id: str,
    *,
    fingerprint: str,
) -> dict[str, Any]:
    job = _job_row(conn, job_id, fingerprint)
    if job["state"] != "completed":
        raise LookupResultPending(job_id)
    status = _result_status(conn, job_id, fingerprint)
    if not status["has_result"]:
        _persist_completed_result(
            conn,
            job_id,
            fingerprint=fingerprint,
        )
    result_row = _result_row(
        conn,
        job_id,
        fingerprint=fingerprint,
    )
    try:
        result = json.loads(result_row["result_json"])
    except (TypeError, ValueError) as exc:
        raise LookupResultCorrupt(job_id) from exc
    if (
        not isinstance(result, dict)
        or result.get("packet_version") != RESULT_PACKET_VERSION
        or result.get("packet_schema") != RESULT_PACKET_SCHEMA
        or result.get("packet_hash") != result_row["result_hash"]
    ):
        raise LookupResultCorrupt(job_id)
    unsigned = dict(result)
    unsigned.pop("packet_hash", None)
    try:
        canonical = json.dumps(
            unsigned,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise LookupResultCorrupt(job_id) from exc
    if (
        hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        != result_row["result_hash"]
    ):
        raise LookupResultCorrupt(job_id)
    return result


def snapshot(
    conn: sqlite3.Connection,
    job_id: str,
    *,
    fingerprint: str,
    base_url: str | None = None,
) -> dict[str, Any]:
    job = _job_row(conn, job_id, fingerprint)
    output, progress = _overview_snapshot(conn, job, base_url=base_url)
    return {
        "job_id": job["id"],
        "client_request_id": job["client_request_id"],
        "scope": job["scope"],
        "state": job["state"],
        "progress": progress,
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
        "expires_at": job["expires_at"],
        "entries": output,
    }

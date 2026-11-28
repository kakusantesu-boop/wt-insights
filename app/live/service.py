from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from datetime import datetime, timezone
from typing import Any

from nickname_text import normalize_nickname

from ..db import now_text, parse_time
from ..web.queries import leaderboard_summary, notable_vehicles


class LiveSessionNotFound(LookupError):
    pass


class RosterConflict(ValueError):
    pass


SCOPE_PREFIX = {"air": "air", "ground": "tank", "naval": "naval"}
MODE_SCOPE = {"arcade": "arcade", "historical": "realistic", "simulation": "simulation"}
MODE_LABEL = {"arcade": "街机", "historical": "历史", "simulation": "全真"}
DOMAIN_LABEL = {"air": "空战", "ground": "陆战", "naval": "海战"}


def battle_scope(domain: str, mode: str) -> str | None:
    prefix = SCOPE_PREFIX.get(domain)
    suffix = MODE_SCOPE.get(mode)
    return f"{prefix}_{suffix}" if prefix and suffix else None


def normalize_name(value: str) -> str:
    return normalize_nickname(value)


def _session_row(conn: sqlite3.Connection, session_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM live_session WHERE id = ?", (session_id,)
    ).fetchone()
    if row is None:
        raise LiveSessionNotFound(session_id)
    return row


def create_session(
    conn: sqlite3.Connection,
    *,
    client_session_id: str,
    domain: str,
    mode: str,
    owner_user_id: int,
    map_name: str | None = None,
    device_id: str | None = None,
    companion_version: str | None = None,
    detection: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute(
            "SELECT id FROM live_session WHERE client_session_id = ?",
            (client_session_id,),
        ).fetchone()
        if existing:
            session_id = existing["id"]
            created = False
        else:
            session_id = "m_" + secrets.token_urlsafe(15)
            now = now_text()
            conn.execute(
                """INSERT INTO live_session
                   (id, client_session_id, state, domain, mode, map_name, version,
                    roster_revision, created_at, updated_at, last_seen_at, device_id,
                    companion_version, detection_json, owner_user_id, visibility)
                   VALUES (?,?, 'waiting_roster', ?,?,?, 1,0,?,?,?,?,?,?,?, 'members')""",
                (
                    session_id, client_session_id, domain, mode, map_name,
                    now, now, now, device_id, companion_version,
                    json.dumps(detection, ensure_ascii=False) if detection else None,
                    owner_user_id or None,
                ),
            )
            created = True
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return _snapshot_unchecked(conn, session_id), created


def heartbeat(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    _session_row(conn, session_id)
    now = now_text()
    conn.execute(
        "UPDATE live_session SET last_seen_at = ?, updated_at = ? WHERE id = ?",
        (now, now, session_id),
    )
    return _snapshot_unchecked(conn, session_id)


def _canonical_roster(teams: dict[str, list[dict[str, Any]]]) -> str:
    rows = {
        side: [
            {
                "row": int(player["row"]),
                "raw_name": normalize_name(player["raw_name"]),
                "confidence": round(float(player.get("confidence", 1.0)), 4),
                "userid": player.get("userid"),
            }
            for player in sorted(players, key=lambda item: int(item["row"]))
        ]
        for side, players in sorted(teams.items())
    }
    return json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _resolve_user(
    conn: sqlite3.Connection, raw_name: str, explicit_userid: int | None
) -> tuple[int | None, str]:
    if explicit_userid:
        row = conn.execute("SELECT id FROM user WHERE id = ?", (explicit_userid,)).fetchone()
        return explicit_userid, "resolved" if row else "uid_unseen"
    row = conn.execute(
        "SELECT id FROM user WHERE nickname = ? COLLATE NOCASE ORDER BY datetime DESC LIMIT 1",
        (raw_name,),
    ).fetchone()
    return (int(row["id"]), "resolved") if row else (None, "unresolved")


def submit_roster(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    revision: int,
    teams: dict[str, list[dict[str, Any]]],
    roster_hash: str | None,
    provider: str,
    captured_at: str | None,
    battle: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    canonical = _canonical_roster(teams)
    computed_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if roster_hash and roster_hash != computed_hash:
        raise RosterConflict("roster_hash 与名单内容不一致")

    conn.execute("BEGIN IMMEDIATE")
    try:
        current = _session_row(conn, session_id)
        if current["state"] == "ended":
            raise RosterConflict("战局已经结束，不能再更新名单")

        current_revision = int(current["roster_revision"] or 0)
        current_hash = current["roster_hash"]
        if revision < current_revision:
            raise RosterConflict("名单 revision 已过期")
        if revision == current_revision:
            if current_hash == computed_hash:
                conn.execute("COMMIT")
                return _snapshot_unchecked(conn, session_id), False
            raise RosterConflict("相同 revision 对应了不同名单")

        domain = (battle or {}).get("domain") or current["domain"]
        mode = (battle or {}).get("mode") or current["mode"]
        if current["domain"] != "unknown" and domain != current["domain"]:
            raise RosterConflict("名单中的战斗类型与会话不一致")
        if current["mode"] != "unknown" and mode != current["mode"]:
            raise RosterConflict("名单中的游戏模式与会话不一致")
        map_name = (battle or {}).get("map_name")
        if map_name is None:
            map_name = current["map_name"]

        conn.execute("DELETE FROM live_player WHERE session_id = ?", (session_id,))
        for side in ("friendly", "enemy"):
            for player in teams.get(side, []):
                raw_name = normalize_name(player["raw_name"])
                userid, resolution = _resolve_user(conn, raw_name, player.get("userid"))
                conn.execute(
                    """INSERT INTO live_player
                       (session_id, side, row_no, raw_name, normalized_name,
                        ocr_confidence, user_id, resolution_state, stats_state,
                        provider, captured_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        session_id, side, int(player["row"]), raw_name,
                        raw_name.casefold(), float(player.get("confidence", 1.0)),
                        userid, resolution,
                        "pending" if userid else "unresolved",
                        provider, captured_at,
                    ),
                )
        now = now_text()
        conn.execute(
            """UPDATE live_session
               SET state = 'processing', domain = ?, mode = ?, map_name = ?,
                   roster_revision = ?, roster_hash = ?, version = version + 1,
                   updated_at = ?
               WHERE id = ?""",
            (domain, mode, map_name, revision, computed_hash, now, session_id),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return _snapshot_unchecked(conn, session_id), True


def end_session(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    _session_row(conn, session_id)
    now = now_text()
    conn.execute(
        """UPDATE live_session
           SET state = 'ended', ended_at = ?, updated_at = ?, version = version + 1
           WHERE id = ? AND state <> 'ended'""",
        (now, now, session_id),
    )
    return _snapshot_unchecked(conn, session_id)


def _metric_level(metric: str, value: float | None) -> str | None:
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


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))


def _threat(stat: dict[str, Any] | None) -> tuple[float | None, str | None]:
    if not stat:
        return None, None
    winrate = stat.get("win_rate")
    kd = stat.get("kd")
    kr = stat.get("kr")
    average_score = stat.get("average_score")
    sessions = int(stat.get("sessions") or 0)
    raw_score = (
        20 * _clamp(((winrate or 0) - 0.45) / 0.25)
        + 25 * _clamp(((kd or 0) - 0.5) / 2.5)
        + 20 * _clamp(((kr or 0) - 0.5) / 2.0)
        + 25 * _clamp(((average_score or 0) - 500) / 2000)
    )
    confidence = _clamp((sessions / 200) ** 0.5)
    score = raw_score * confidence + 10 * _clamp(sessions / 500)
    grade = "S" if score >= 80 else "A" if score >= 65 else "B" if score >= 45 else "C"
    return round(score, 1), grade


def can_view(row: sqlite3.Row, viewer_user_id: int | None) -> bool:
    """谁能看这局。

    无主局（共享 key 时代的历史数据）对谁都不可见 —— 没有房主就没人能
    为它的可见性负责。
    """
    owner = row["owner_user_id"]
    if owner is None:
        return False
    if viewer_user_id is not None and owner == viewer_user_id:
        return True
    return row["visibility"] == "members" and viewer_user_id is not None


def snapshot(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    viewer_user_id: int | None,
) -> dict[str, Any]:
    """带权限的快照。无权访问与不存在给出同一个结果 —— 见 spec。"""

    row = _session_row(conn, session_id)
    if not can_view(row, viewer_user_id):
        raise LiveSessionNotFound(session_id)
    return _snapshot_unchecked(conn, session_id)


def _snapshot_unchecked(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    session = _session_row(conn, session_id)
    scope = battle_scope(session["domain"], session["mode"])
    teams: dict[str, list[dict[str, Any]]] = {"friendly": [], "enemy": []}
    recognized = resolved = ready = terminal = 0

    rows = conn.execute(
        """SELECT lp.*, u.nickname, u.datetime AS player_updated_at
           FROM live_player lp
           LEFT JOIN user u ON u.id = lp.user_id
           WHERE lp.session_id = ?
           ORDER BY lp.side, lp.row_no""",
        (session_id,),
    ).fetchall()
    for row in rows:
        recognized += 1
        userid = row["user_id"]
        if userid:
            resolved += 1
        stat = leaderboard_summary(conn, userid, scope) if userid and scope else None
        has_stats = bool(stat and int(stat.get("sessions") or 0) > 0)
        if has_stats:
            ready += 1
        notable = (
            notable_vehicles(
                conn,
                userid,
                domain=session["domain"],
                mode=session["mode"],
            )
            if has_stats and userid
            else []
        )
        threat_score, threat_grade = _threat(stat if has_stats else None)
        stats_state = (
            "ready"
            if has_stats
            else (
                "no_stats"
                if stat is not None or row["stats_state"] == "ready"
                else row["stats_state"]
            )
        )
        refresh_state = (
            "refresh_failed"
            if has_stats and row["stats_state"] == "failed"
            else ("ready" if has_stats else stats_state)
        )
        if stats_state in {
            "ready",
            "no_stats",
            "not_found",
            "ambiguous",
            "failed",
        }:
            terminal += 1
        item = {
            "row": row["row_no"],
            "raw_name": row["raw_name"],
            "name": row["nickname"] or row["raw_name"],
            "userid": userid,
            "resolution_state": row["resolution_state"],
            "stats_state": stats_state,
            "refresh_state": refresh_state,
            "last_error": row["last_error"],
            "ocr_confidence": row["ocr_confidence"],
            "battles": stat["sessions"] if has_stats else None,
            "winrate": round(stat["win_rate"] * 100, 1)
            if has_stats and stat["win_rate"] is not None else None,
            "kd": round(stat["kd"], 2)
            if has_stats and stat["kd"] is not None else None,
            "kr": round(stat["kr"], 2)
            if has_stats and stat["kr"] is not None else None,
            "average_score": round(stat["average_score"])
            if has_stats and stat["average_score"] is not None else None,
            "notable_vehicles": notable,
            "threat_score": threat_score,
            "threat_grade": threat_grade,
            "metric_levels": {
                key: _metric_level(
                    key, stat.get(source) if has_stats else None
                )
                for key, source in (
                    ("winrate", "win_rate"),
                    ("kd", "kd"),
                    ("kr", "kr"),
                    ("average_score", "average_score"),
                )
            },
            "data_age": stat["datetime"] if stat else None,
            "profile_updated_at": row["player_updated_at"],
            "detail_url": f"/p/{userid}" if userid else None,
        }
        teams[row["side"]].append(item)

    state = session["state"]
    if state != "ended" and recognized and terminal == recognized:
        state = "ready"
    label = "模式待确认"
    if session["domain"] in DOMAIN_LABEL and session["mode"] in MODE_LABEL:
        label = DOMAIN_LABEL[session["domain"]] + MODE_LABEL[session["mode"]]
    writer_seen = parse_time(session["last_seen_at"])
    writer_age = (
        max(0, int((datetime.now(timezone.utc) - writer_seen).total_seconds()))
        if writer_seen
        else None
    )
    if session["state"] == "ended":
        writer_state = "ended"
    elif writer_age is None or writer_age > 90:
        writer_state = "offline"
    elif writer_age > 30:
        writer_state = "stale"
    else:
        writer_state = "online"
    return {
        "version": session["version"],
        "session_id": session["id"],
        "state": state,
        "battle": {
            "domain": session["domain"],
            "mode": session["mode"],
            "scope": scope,
            "label": label,
            "map_name": session["map_name"],
        },
        "progress": {"recognized": recognized, "resolved": resolved, "ready": ready},
        "teams": teams,
        "analysis": None,
        "writer": {
            "state": writer_state,
            "last_seen_at": session["last_seen_at"],
            "age_seconds": writer_age,
        },
        "created_at": session["created_at"],
        "updated_at": session["updated_at"],
    }


def list_live(
    conn: sqlite3.Connection,
    *,
    viewer_user_id: int,
    fresh_seconds: int = 120,
) -> list[dict[str, Any]]:
    """正在进行的对局。

    收录规则分两类，不要合成一条：
    - 别人的局：未结束 + members + 心跳新鲜
    - 自己的局：未结束 + 心跳新鲜，无视 visibility，并置顶

    自己上锁的局仍要列出来 —— 否则一上锁，手机上就再没有入口进当前这局。
    僵尸局（companion 崩了没发 end）靠心跳新鲜度挡掉。
    """

    # 这里的 ready 和详情页 _snapshot_unchecked 算的 ready 是两套定义，
    # 故意不统一：这里直接数 live_player.stats_state='ready' 的行数，
    # 详情页则是在当前 battle_scope 下重新判定「有没有查到该玩家的
    # 战绩」。所以对局刚开始、domain/mode 还是 unknown（battle_scope
    # 算不出来）时，列表页可能显示 ready > 0 而详情页显示 0 —— 这是
    # 正常的早期状态，不是数据不一致。
    rows = conn.execute(
        """SELECT s.id, s.domain, s.mode, s.map_name, s.created_at,
                  s.visibility, s.owner_user_id, u.username AS owner_username,
                  (SELECT COUNT(*) FROM live_player p
                    WHERE p.session_id = s.id) AS recognized,
                  (SELECT COUNT(*) FROM live_player p
                    WHERE p.session_id = s.id AND p.stats_state = 'ready')
                    AS ready
             FROM live_session s
             JOIN account_user u ON u.id = s.owner_user_id
            WHERE s.state <> 'ended'
              AND s.owner_user_id IS NOT NULL
              AND s.last_seen_at IS NOT NULL
              AND s.last_seen_at >= datetime('now', ?)
              AND (s.visibility = 'members' OR s.owner_user_id = ?)
            ORDER BY (s.owner_user_id = ?) DESC, s.created_at DESC""",
        (f"-{int(fresh_seconds)} seconds", viewer_user_id, viewer_user_id),
    ).fetchall()

    result: list[dict[str, Any]] = []
    for row in rows:
        label = "模式待确认"
        if row["domain"] in DOMAIN_LABEL and row["mode"] in MODE_LABEL:
            label = DOMAIN_LABEL[row["domain"]] + MODE_LABEL[row["mode"]]
        result.append({
            "session_id": row["id"],
            "owner_username": row["owner_username"],
            "label": label,
            "map_name": row["map_name"],
            "recognized": row["recognized"],
            "ready": row["ready"],
            "started_at": row["created_at"],
            "visibility": row["visibility"],
            "is_mine": row["owner_user_id"] == viewer_user_id,
        })
    return result


def list_my_sessions(
    conn: sqlite3.Connection,
    *,
    user_id: int,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """我的对局，含已结束的 —— 结束后会从「正在进行」掉下来。"""

    rows = conn.execute(
        """SELECT id, domain, mode, map_name, state, visibility,
                  created_at, ended_at
             FROM live_session
            WHERE owner_user_id = ?
            ORDER BY created_at DESC
            LIMIT ?""",
        (user_id, int(limit)),
    ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        label = "模式待确认"
        if row["domain"] in DOMAIN_LABEL and row["mode"] in MODE_LABEL:
            label = DOMAIN_LABEL[row["domain"]] + MODE_LABEL[row["mode"]]
        result.append({
            "session_id": row["id"],
            "label": label,
            "map_name": row["map_name"],
            "state": row["state"],
            "started_at": row["created_at"],
            "ended_at": row["ended_at"],
            "visibility": row["visibility"],
        })
    return result


def purge_old_sessions(
    conn: sqlite3.Connection,
    *,
    retention_days: int,
) -> int:
    """删除超过保留期的对局。

    年龄按 COALESCE(ended_at, last_seen_at, updated_at) 算，而不是只看
    ended_at —— companion 崩溃或断网时不会发 end，那种局会永远停在
    active。一条规则同时覆盖正常结束的和卡死的，不必再单独做超时自动结束。

    live_player 靠外键 ON DELETE CASCADE 跟随删除（connect() 已开启
    PRAGMA foreign_keys）。
    """

    cursor = conn.execute(
        """DELETE FROM live_session
            WHERE COALESCE(ended_at, last_seen_at, updated_at)
                  <= datetime('now', ?)""",
        (f"-{int(retention_days)} days",),
    )
    return cursor.rowcount

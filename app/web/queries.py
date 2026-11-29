"""网站用的查询。全部返回普通 dict/list，模板里不碰 SQL。"""

from __future__ import annotations

import math
import sqlite3
from typing import Any

from ..db import parse_userid

MODES = ("arcade", "historical", "simulation")
MODE_LABEL = {"arcade": "街机", "historical": "历史", "simulation": "全真"}
MODE_SHORT = {"arcade": "AB", "historical": "RB", "simulation": "SB"}

#: 游戏内科技等级用罗马数字显示
RANK_ROMAN = {1: "I", 2: "II", 3: "III", 4: "IV", 5: "V",
              6: "VI", 7: "VII", 8: "VIII", 9: "IX"}


def _latest_stamp(conn: sqlite3.Connection, userid: int) -> str | None:
    row = conn.execute(
        "SELECT MAX(datetime) FROM unit_stat WHERE user_id = ?", (userid,)
    ).fetchone()
    return row[0] if row else None


def player_header(conn: sqlite3.Connection, userid: int) -> dict[str, Any] | None:
    row = conn.execute(
        """SELECT u.id, u.nickname, u.last_day, u.register_day, u.datetime,
                  c.tag AS clan_tag, c.name AS clan_name
           FROM user u LEFT JOIN clan c ON c.id = u.clan_id
           WHERE u.id = ?""",
        (userid,),
    ).fetchone()
    return dict(row) if row else None


def mode_totals(conn: sqlite3.Connection, userid: int) -> list[dict[str, Any]]:
    """每个模式的逐车汇总；胜率分母是胜场+败场，不是出击数。"""
    stamp = _latest_stamp(conn, userid)
    if not stamp:
        return []

    rows = conn.execute(
        """SELECT g.name AS mode,
                  COUNT(*)                AS vehicles,
                  SUM(s.spawns)           AS spawns,
                  SUM(s.victories)        AS victories,
                  SUM(s.defeats)          AS defeats,
                  SUM(s.deaths)           AS deaths,
                  SUM(s.air_kills)        AS air_kills,
                  SUM(s.ground_kills)     AS ground_kills,
                  SUM(s.naval_kills)      AS naval_kills,
                  SUM(s.silver_lions)     AS silver_lions,
                  SUM(s.experience)       AS experience
           FROM unit_stat s JOIN gamemode g ON g.id = s.gamemode_id
           WHERE s.user_id = ? AND s.datetime = ?
           GROUP BY g.name""",
        (userid, stamp),
    ).fetchall()

    out = []
    for row in rows:
        item = dict(row)
        kills = item["air_kills"] + item["ground_kills"] + item["naval_kills"]
        item["kills"] = kills
        item["kd"] = round(kills / item["deaths"], 2) if item["deaths"] else None
        item["missions"] = item["victories"] + item["defeats"]
        item["winrate"] = (round(100 * item["victories"] / item["missions"], 1)
                           if item["missions"] else None)
        item["kr"] = round(kills / item["spawns"], 2) if item["spawns"] else None
        item["label"] = MODE_LABEL.get(item["mode"], item["mode"])
        item["short"] = MODE_SHORT.get(item["mode"], item["mode"][:2].upper())
        out.append(item)
    # 固定顺序：颜色跟实体走，不能因为筛选而重新上色
    out.sort(key=lambda x: MODES.index(x["mode"]) if x["mode"] in MODES else 99)
    return out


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


#: 逐车表的行数上限。这是防失控的兜底，不是分页大小 —— 分页在前端做。
#: 曾经是 500，配合「按出击降序」导致历史模式吃掉几乎所有名额
#: （500 行里 456 行历史 / 41 街机 / 3 全真），切模式看着像没生效。
#: 单个玩家满打满算不过两千行，给足即可。
MAX_VEHICLE_ROWS = 4000


def vehicles(conn: sqlite3.Connection, userid: int,
             mode: str | None = None,
             limit: int = MAX_VEHICLE_ROWS) -> list[dict[str, Any]]:
    stamp = _latest_stamp(conn, userid)
    if not stamp:
        return []

    sql = """SELECT u.name AS unit, co.name AS country,
                    COALESCE(co.name_zh, REPLACE(co.name,'country_','')) AS country_zh,
                    u.display_name, u.display_name_full, u.display_name_en, u.display_name_ru,
                    u.vehicle_type, u.vehicle_type_zh, u.vehicle_class_zh,
                    u.tech_rank, u.br_arcade, u.br_historical, u.br_simulation,
                    g.name AS mode,
                    s.spawns, s.victories, s.defeats, s.deaths,
                    s.air_kills, s.ground_kills, s.naval_kills,
                    s.silver_lions, s.experience
             FROM unit_stat s
             JOIN unit u ON u.id = s.unit_id
             JOIN gamemode g ON g.id = s.gamemode_id
             LEFT JOIN country co ON co.id = u.country_id
             WHERE s.user_id = ? AND s.datetime = ?"""
    params: list[Any] = [userid, stamp]
    if mode:
        sql += " AND g.name = ?"
        params.append(mode)
    sql += " ORDER BY s.spawns DESC LIMIT ?"
    params.append(limit)

    out = []
    for row in conn.execute(sql, params):
        item = dict(row)
        item["kills"] = item["air_kills"] + item["ground_kills"] + item["naval_kills"]
        item["kd"] = round(item["kills"] / item["deaths"], 2) if item["deaths"] else None
        # 任务数 = 胜 + 负。一局可多次出击，出击数不能当分母（见 analysis._ratios）
        item["missions"] = item["victories"] + item["defeats"]
        item["winrate"] = (round(100 * item["victories"] / item["missions"], 1)
                           if item["missions"] else None)
        item["kr"] = round(item["kills"] / item["spawns"], 2) if item["spawns"] else None
        item["mode_short"] = MODE_SHORT.get(item["mode"], "?")
        item["mode_label"] = MODE_LABEL.get(item["mode"], item["mode"])
        item["country_short"] = (item["country"] or "").replace("country_", "")
        # 显示名三级回退：中文 → 英文 → 内部名。
        # 游戏每个版本都会加新载具，datamine 的本地化文件可能晚一步同步；
        # 宁可显示 us_m1a2_sep2_abrams_trophy 这种原始 id，也绝不留空白。
        item["title"] = (item["display_name"] or item["display_name_en"]
                         or item["unit"])
        # 标记出还没拿到中文名的，前端可以弱化显示
        item["untranslated"] = not item["display_name"]
        # 表里展示的 BR 要跟着该行的模式走，不能混用
        item["br"] = item.get(f"br_{item['mode']}")
        item["rank_label"] = RANK_ROMAN.get(item["tech_rank"], "")
        out.append(item)
    return out


LIVE_DOMAIN_TYPES = {
    "air": ("aircraft", "helicopter"),
    "ground": ("tank",),
    "naval": ("ship",),
}


def notable_vehicles(
    conn: sqlite3.Connection,
    userid: int,
    *,
    domain: str,
    mode: str,
    limit: int = 3,
    min_spawns: int = 20,
) -> list[dict[str, Any]]:
    """Pick statistically meaningful vehicles for the live/AI packet.

    This ranking is deliberately deterministic and server-owned.  The model
    may explain these rows, but it never chooses or reorders them.
    """

    stamp = _latest_stamp(conn, userid)
    vehicle_types = LIVE_DOMAIN_TYPES.get(domain)
    if not stamp or not vehicle_types or mode not in MODES or limit <= 0:
        return []
    unit_columns = {row["name"] for row in conn.execute("PRAGMA table_info(unit)")}
    if not {"display_name_en", "vehicle_type"}.issubset(unit_columns):
        # A fresh database can serve live aggregate stats before the optional
        # vehicle catalog migration has been applied.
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

        def clamp(value: float) -> float:
            return max(0.0, min(1.0, value))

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
                "name": row["display_name"] or row["display_name_en"] or row["unit"],
                "unit": row["unit"],
                "missions": missions,
                "spawns": spawns,
                "winrate": round(winrate, 1) if winrate is not None else None,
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


def vehicle_facets(rows: list[dict]) -> dict[str, list[dict]]:
    """从已查出的行里统计筛选维度，避免为了做筛选器再查一次库。"""
    def tally(key: str) -> list[dict]:
        counts: dict[str, int] = {}
        for row in rows:
            value = row.get(key)
            if value:
                counts[value] = counts.get(value, 0) + 1
        return [{"value": k, "count": v}
                for k, v in sorted(counts.items(), key=lambda kv: -kv[1])]

    def tally_rank() -> list[dict]:
        counts: dict[int, int] = {}
        for row in rows:
            rank = row.get("tech_rank")
            if rank:
                counts[rank] = counts.get(rank, 0) + 1
        # 等级按数字升序，不按数量 —— 等级是有序量，重排会反直觉
        return [{"value": RANK_ROMAN.get(k, str(k)), "raw": k, "count": v}
                for k, v in sorted(counts.items())]

    return {
        "types": tally("vehicle_type_zh"),
        "countries": tally("country_zh"),
        "classes": tally("vehicle_class_zh"),
        "ranks": tally_rank(),
    }


def modification_progress(conn: sqlite3.Connection, userid: int) -> list[dict[str, Any]]:
    """各国的精英车/总车数。code=2 为精英（已与 numEliteUnits 交叉验证）。"""
    rows = conn.execute(
        """WITH latest AS (
               SELECT unit_id, MAX(datetime) AS mx
               FROM user_modification_status WHERE user_id = ? GROUP BY unit_id
           )
           SELECT COALESCE(co.name, 'unknown') AS country,
                  COUNT(*) AS total,
                  SUM(CASE WHEN m.modification_status_id = 2 THEN 1 ELSE 0 END) AS elite,
                  SUM(CASE WHEN m.modification_status_id = 1 THEN 1 ELSE 0 END) AS partial
           FROM user_modification_status m
           JOIN latest ON latest.unit_id = m.unit_id AND latest.mx = m.datetime
           JOIN unit u ON u.id = m.unit_id
           LEFT JOIN country co ON co.id = u.country_id
           WHERE m.user_id = ?
           GROUP BY country ORDER BY total DESC""",
        (userid, userid),
    ).fetchall()

    out = []
    for row in rows:
        item = dict(row)
        item["country_short"] = item["country"].replace("country_", "")
        item["elite_pct"] = round(100 * item["elite"] / item["total"], 1) if item["total"] else 0
        out.append(item)
    return out


def history(conn: sqlite3.Connection, userid: int) -> dict[str, list[dict]]:
    """每个快照时点、每个模式的胜率与出击 —— 趋势线的数据源。

    这是相对鲨鱼网的核心差异：保留快照才能看出玩家在变好还是变差。
    """
    rows = conn.execute(
        """SELECT s.datetime AS stamp, g.name AS mode,
                  SUM(s.spawns) AS spawns, SUM(s.victories) AS victories,
                  SUM(s.defeats) AS defeats,
                  SUM(s.air_kills + s.ground_kills + s.naval_kills) AS kills,
                  SUM(s.deaths) AS deaths
           FROM unit_stat s JOIN gamemode g ON g.id = s.gamemode_id
           WHERE s.user_id = ?
           GROUP BY s.datetime, g.name ORDER BY s.datetime""",
        (userid,),
    ).fetchall()

    series: dict[str, list[dict]] = {}
    for row in rows:
        point = {
            "stamp": row["stamp"],
            "spawns": row["spawns"],
            "winrate": (round(100 * row["victories"] / (row["victories"] + row["defeats"]), 2)
                        if (row["victories"] + row["defeats"]) else None),
            "kd": round(row["kills"] / row["deaths"], 2) if row["deaths"] else None,
        }
        series.setdefault(row["mode"], []).append(point)
    return series


def search_players(conn: sqlite3.Connection, term: str, limit: int = 20) -> list[dict]:
    term = term.strip()
    if not term:
        return []
    userid = parse_userid(term)
    if userid is not None:
        rows = conn.execute(
            "SELECT id, nickname, datetime FROM user WHERE id = ?", (userid,)
        ).fetchall()
        if rows:
            return [dict(r) for r in rows]
    rows = conn.execute(
        """SELECT u.id, u.nickname, u.datetime, c.tag AS clan_tag
           FROM user u LEFT JOIN clan c ON c.id = u.clan_id
           WHERE u.nickname LIKE ? ORDER BY u.datetime DESC LIMIT ?""",
        (f"%{term}%", limit),
    ).fetchall()
    return [dict(r) for r in rows]


def known_players(conn: sqlite3.Connection, limit: int = 100) -> list[dict]:
    rows = conn.execute(
        """SELECT u.id, u.nickname, u.datetime, c.tag AS clan_tag,
                  (SELECT SUM(spawns) FROM unit_stat s
                   WHERE s.user_id = u.id
                     AND s.datetime = (SELECT MAX(datetime) FROM unit_stat
                                       WHERE user_id = u.id)) AS spawns
           FROM user u LEFT JOIN clan c ON c.id = u.clan_id
           WHERE u.datetime IS NOT NULL
           ORDER BY spawns DESC NULLS LAST LIMIT ?""",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def vehicle_leaderboard(conn: sqlite3.Connection, unit: str | None = None,
                        mode: str = "historical", min_spawns: int = 20,
                        limit: int = 50) -> list[dict]:
    """已抓玩家里，某辆车（或全部车）的表现排行。"""
    # 中文名相关列来自 catalog.py 的可选目录迁移，全新建的库只有 display_name。
    # 缺列时按缺的算，不能直接 SELECT —— 否则排行页在新部署上直接 500。
    unit_columns = {row["name"] for row in conn.execute("PRAGMA table_info(unit)")}
    has_full = "display_name_full" in unit_columns
    has_en = "display_name_en" in unit_columns
    has_ru = "display_name_ru" in unit_columns
    name_columns = "un.display_name" + (
        ", un.display_name_full" if has_full else ""
    ) + (", un.display_name_en" if has_en else "")
    if has_ru:
        name_columns += ", un.display_name_ru"

    sql = f"""SELECT u.nickname, u.id AS userid, un.name AS unit,
                    {name_columns},
                    s.spawns, s.victories, s.defeats, s.deaths,
                    s.air_kills + s.ground_kills + s.naval_kills AS kills
             FROM unit_stat s
             JOIN unit un ON un.id = s.unit_id
             JOIN user u ON u.id = s.user_id
             JOIN gamemode g ON g.id = s.gamemode_id
             WHERE g.name = ? AND s.spawns >= ?
               AND s.datetime = (SELECT MAX(datetime) FROM unit_stat
                                 WHERE user_id = s.user_id)"""
    params: list[Any] = [mode, min_spawns]
    if unit:
        # 允许填中文名。内部名保持精确匹配（老链接、书签不能失效）；中文按
        # 包含匹配，因为没人会去背「T-34-85 (D-5T)」这种带括号型号的全称。
        like = f"%{unit}%"
        clauses = ["un.name = ?", "un.display_name = ?", "un.display_name LIKE ?"]
        params += [unit, unit, like]
        if has_en:
            clauses.append("un.display_name_en = ?")
            params.append(unit)
        if has_ru:
            clauses.append("un.display_name_ru LIKE ?")
            params.append(like)
        if has_full:
            clauses.append("un.display_name_full LIKE ?")
            params.append(like)
        sql += " AND (" + " OR ".join(clauses) + ")"
    sql += (" ORDER BY (CAST(s.victories AS REAL) /"
            " NULLIF(s.victories + s.defeats, 0)) DESC LIMIT ?")
    params.append(limit)

    out = []
    for row in conn.execute(sql, params):
        item = dict(row)
        item["missions"] = item["victories"] + item["defeats"]
        item["winrate"] = (round(100 * item["victories"] / item["missions"], 1)
                           if item["missions"] else None)
        item["kd"] = round(item["kills"] / item["deaths"], 2) if item["deaths"] else None
        # 与玩家页同一套三级回退：中文 → 英文 → 内部名，绝不留空白
        item["title"] = (item["display_name"] or item.get("display_name_en")
                         or item["unit"])
        item["untranslated"] = not item["display_name"]
        out.append(item)
    return out

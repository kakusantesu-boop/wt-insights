"""聚合分析：热力图、兵种战力、各国概览。

和 queries.py 的分工：queries.py 负责「把行取出来」，这里负责「把行聚成结论」。

贯穿全模块的一条原则：**先把原始计数求和，再算比值**，不要对各车的比值取平均。
后者会让打了 2 场的车和打了 2000 场的车等权，算出来的 K/D 和胜率没有意义。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .queries import MODES, _latest_stamp, modification_progress

#: BR 分档：每档恰好 4 个 economicRank 值，对应游戏内 ±1.0 的匹配区间。
#: 因此档位是 1.0–2.0 / 2.3–3.3 / 3.7–4.7 / 5.0–6.0 …，档与档之间有 0.3 的间隙，
#: 而不是 1–2 / 2–3 这种连续切分 —— 后者会把同一个匹配池的车拆到两格里。
ER_PER_BAND = 4
BAND_COUNT = 11        # er 0..43，覆盖 BR 1.0 到 15.3


def er_to_br(er: int) -> float:
    return round(1.0 + er / 3.0, 1)


def band_label(band: int) -> str:
    low = er_to_br(band * ER_PER_BAND)
    high = er_to_br(band * ER_PER_BAND + ER_PER_BAND - 1)
    return f"{low:.1f}–{high:.1f}"

#: 国籍列的固定顺序。列位跟实体走，不因玩家有没有该国载具而改变。
COUNTRY_ORDER = [
    "country_usa", "country_germany", "country_ussr", "country_britain",
    "country_japan", "country_france", "country_italy", "country_china",
    "country_sweden", "country_israel",
]
COUNTRY_SHORT = {
    "country_usa": "美系", "country_germany": "德系", "country_ussr": "苏系",
    "country_britain": "英系", "country_japan": "日系", "country_france": "法系",
    "country_italy": "意系", "country_china": "中系", "country_sweden": "瑞系",
    "country_israel": "以系",
}

#: 热力图指标。scale 决定配色语义：
#:   sequential —— 单调量级，单一色相由浅到深
#:   diverging  —— 有天然中点（胜率 50%），双色相 + 中性中点。
#:                 这一点比参考图强：把 50% 钉成中性色，
#:                 一眼能看出哪些格子在拖后腿，而不是"颜色深浅"的模糊感觉。
METRICS = {
    "kd": {"label": "击杀 / 死亡", "short": "K/D", "scale": "sequential",
           "decimals": 2, "suffix": "", "formula": "格内总击杀 ÷ 总死亡"},
    "winrate": {"label": "胜率", "short": "胜率", "scale": "diverging",
                "decimals": 1, "suffix": "%", "midpoint": 50.0,
                "formula": "格内总胜场 ÷ 总任务数（胜+负）"},
    "missions": {"label": "任务数", "short": "场次", "scale": "sequential",
                 "decimals": 0, "suffix": "", "formula": "格内总任务数（胜+负）"},
    "kr": {"label": "击杀 / 出击", "short": "K/R", "scale": "sequential",
            "decimals": 2, "suffix": "", "formula": "格内总击杀 ÷ 总出击"},
}


def _ratios(spawns: int, victories: int, deaths: int, kills: int,
            defeats: int = 0) -> dict:
    """把原始计数换成比值。

    **口径**：胜率的分母是「任务数」= 胜场 + 败场，不是出击数。
    一局战斗里可以多次出击（重生/换车），实测出击数约为场次的 2 倍，
    拿场次当分子、出击当分母会把胜率系统性压低约 3 个百分点。
    出击数只用来算 K/R（每次出击的击杀数）。
    """
    missions = victories + defeats
    return {
        "missions": missions,
        "kd": round(kills / deaths, 2) if deaths else None,
        "winrate": round(100 * victories / missions, 1) if missions else None,
        "kr": round(kills / spawns, 2) if spawns else None,
    }


def heatmap(conn: sqlite3.Connection, userid: int, mode: str = "historical",
            min_spawns: int = 1) -> dict[str, Any]:
    """BR 档 × 国籍 的战绩聚合。"""
    stamp = _latest_stamp(conn, userid)
    empty = {"rows": [], "countries": [], "metrics": METRICS, "spawns": 0}
    if not stamp or mode not in MODES:
        return empty

    er_column = f"er_{mode}"
    if er_column not in {row[1] for row in conn.execute("PRAGMA table_info(unit)")}:
        return {**empty, "error": "载具目录还没导入 BR，先跑 manage.py apply-catalog"}

    raw = conn.execute(
        f"""SELECT co.name AS country,
                   u.{er_column} / {ER_PER_BAND} AS band,
                   COUNT(*) AS vehicles,
                   SUM(s.spawns) AS spawns, SUM(s.victories) AS victories,
                   SUM(s.defeats) AS defeats, SUM(s.deaths) AS deaths,
                   SUM(s.air_kills + s.ground_kills + s.naval_kills) AS kills
            FROM unit_stat s
            JOIN unit u ON u.id = s.unit_id
            JOIN gamemode g ON g.id = s.gamemode_id
            LEFT JOIN country co ON co.id = COALESCE(u.tree_country_id, u.country_id)
            WHERE s.user_id = ? AND s.datetime = ? AND g.name = ?
              AND u.{er_column} IS NOT NULL AND s.spawns >= ?
            GROUP BY co.name, band""",
        (userid, stamp, mode, min_spawns),
    ).fetchall()

    cells: dict[tuple[int, str], dict] = {}
    present: set[str] = set()
    total = 0
    for row in raw:
        if not row["country"]:
            continue
        present.add(row["country"])
        total += row["spawns"] or 0
        cells[(row["band"], row["country"])] = {
            "vehicles": row["vehicles"],
            "spawns": row["spawns"] or 0,
            "victories": row["victories"] or 0,
            "defeats": row["defeats"] or 0,
            "deaths": row["deaths"] or 0,
            "kills": row["kills"] or 0,
        }

    countries = [{"key": c, "label": COUNTRY_SHORT.get(c, c.replace("country_", ""))}
                 for c in COUNTRY_ORDER if c in present]

    rows = []
    for band in reversed(range(BAND_COUNT)):    # 高 BR 在上
        line = []
        for country in countries:
            data = cells.get((band, country["key"]))
            if not data:
                line.append(None)
                continue
            line.append({**data, **_ratios(data["spawns"], data["victories"],
                                           data["deaths"], data["kills"],
                                           data["defeats"])})
        if any(line):
            rows.append({"label": band_label(band), "band": band, "cells": line})

    # 每个指标各自的取值范围，前端据此把数值映射成颜色深浅
    ranges = {}
    for key in METRICS:
        values = [c[key] for r in rows for c in r["cells"] if c and c[key] is not None]
        ranges[key] = {"min": min(values), "max": max(values)} if values else None

    return {"rows": rows, "countries": countries, "metrics": METRICS,
            "spawns": total, "ranges": ranges}


def class_breakdown(conn: sqlite3.Connection, userid: int,
                    mode: str = "historical") -> list[dict[str, Any]]:
    """按兵种聚合，看玩家擅长什么。"""
    stamp = _latest_stamp(conn, userid)
    if not stamp:
        return []

    rows = conn.execute(
        """SELECT COALESCE(u.vehicle_class_zh, '未分类') AS cls,
                  COALESCE(u.vehicle_type_zh, '其他') AS domain,
                  COUNT(*) AS vehicles,
                  SUM(s.spawns) AS spawns, SUM(s.victories) AS victories,
                  SUM(s.defeats) AS defeats, SUM(s.deaths) AS deaths,
                  SUM(s.air_kills + s.ground_kills + s.naval_kills) AS kills
           FROM unit_stat s
           JOIN unit u ON u.id = s.unit_id
           JOIN gamemode g ON g.id = s.gamemode_id
           WHERE s.user_id = ? AND s.datetime = ? AND g.name = ? AND s.spawns > 0
           GROUP BY cls, domain
           ORDER BY SUM(s.spawns) DESC""",
        (userid, stamp, mode),
    ).fetchall()

    out = []
    for row in rows:
        item = dict(row)
        item.update(_ratios(item["spawns"] or 0, item["victories"] or 0,
                            item["deaths"] or 0, item["kills"] or 0,
                            item["defeats"] or 0))
        out.append(item)
    return out


def nation_breakdown(conn: sqlite3.Connection, userid: int) -> list[dict[str, Any]]:
    """各国的拥有量 / 精英化 / 战绩。"""
    mods = {m["country"]: m for m in modification_progress(conn, userid)}
    stamp = _latest_stamp(conn, userid)

    battle: dict[str, dict] = {}
    if stamp:
        for row in conn.execute(
            """SELECT co.name AS country, SUM(s.spawns) AS spawns,
                      SUM(s.victories) AS victories, SUM(s.defeats) AS defeats,
                      SUM(s.deaths) AS deaths,
                      SUM(s.air_kills + s.ground_kills + s.naval_kills) AS kills
               FROM unit_stat s
               JOIN unit u ON u.id = s.unit_id
               LEFT JOIN country co ON co.id = u.country_id
               WHERE s.user_id = ? AND s.datetime = ?
               GROUP BY co.name""",
            (userid, stamp),
        ):
            if row["country"]:
                battle[row["country"]] = dict(row)

    out = []
    for country in COUNTRY_ORDER:
        mod, war = mods.get(country), battle.get(country)
        if not mod and not war:
            continue
        war = war or {}
        item = {
            "country": country,
            "label": COUNTRY_SHORT.get(country, country.replace("country_", "")),
            "total": (mod or {}).get("total", 0),
            "elite": (mod or {}).get("elite", 0),
            "elite_pct": (mod or {}).get("elite_pct", 0),
            "spawns": war.get("spawns") or 0,
        }
        item.update(_ratios(item["spawns"], war.get("victories") or 0,
                            war.get("deaths") or 0, war.get("kills") or 0,
                            war.get("defeats") or 0))
        out.append(item)
    return out


def top_vehicles(conn: sqlite3.Connection, userid: int, mode: str = "historical",
                 limit: int = 5, min_spawns: int = 30) -> list[dict[str, Any]]:
    """主力载具：出击数最高的几辆，总览页做「名片」用。"""
    stamp = _latest_stamp(conn, userid)
    if not stamp:
        return []
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(unit)")}
    localized_names = "".join(f"u.{column}, " for column in ("display_name_en", "display_name_ru")
                              if column in columns)
    rows = conn.execute(
        f"""SELECT {localized_names}u.display_name, u.name AS unit, u.vehicle_class_zh,
                  COALESCE(co.name_zh, REPLACE(co.name,'country_','')) AS country_zh,
                  s.spawns, s.victories, s.defeats, s.deaths,
                  s.air_kills + s.ground_kills + s.naval_kills AS kills
           FROM unit_stat s
           JOIN unit u ON u.id = s.unit_id
           JOIN gamemode g ON g.id = s.gamemode_id
           LEFT JOIN country co ON co.id = u.country_id
           WHERE s.user_id = ? AND s.datetime = ? AND g.name = ? AND s.spawns >= ?
           ORDER BY s.spawns DESC LIMIT ?""",
        (userid, stamp, mode, min_spawns, limit),
    ).fetchall()

    out = []
    for row in rows:
        item = dict(row)
        item["title"] = item["display_name"] or item["unit"]
        item.update(_ratios(item["spawns"] or 0, item["victories"] or 0,
                            item["deaths"] or 0, item["kills"] or 0,
                            item["defeats"] or 0))
        out.append(item)
    return out

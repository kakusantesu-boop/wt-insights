"""把载具目录（中文名 / 国籍 / 兵种）应用到数据库。

目录由 tools/build_catalog.py 从 datamine 生成。
新载具随游戏更新出现时，重跑构建脚本再 apply 一次即可 —— 运行时不联网。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

logger = logging.getLogger(__name__)

CATALOG_PATH = Path(__file__).resolve().parent.parent / "data" / "vehicles.json"

#: 加到 unit 表上的列。SQLite 不支持 ADD COLUMN IF NOT EXISTS，得先查 pragma。
UNIT_COLUMNS = {
    "display_name": "TEXT",         # 中文简称，表格里显示这个
    "display_name_full": "TEXT",    # 中文全称，悬浮提示
    "display_name_en": "TEXT",
    "display_name_ru": "TEXT",
    "vehicle_type": "TEXT",         # tank / aircraft / ship / helicopter
    "vehicle_type_zh": "TEXT",      # 地面 / 空中 / 海军 / 直升机
    "vehicle_class": "TEXT",        # type_light_tank …
    "vehicle_class_zh": "TEXT",     # 轻型坦克 …
    "tech_rank": "INTEGER",         # 科技树等级 1-8
    # 三个模式的 BR 互不相同（同一辆车街机和历史的 BR 常差 0.3~1.0），必须分开存
    "br_arcade": "REAL",
    "br_historical": "REAL",
    "br_simulation": "REAL",
    # economicRank 整数原值。热力图按 er//4 分档（每档 4 个 er = 游戏内 ±1.0 匹配区间）
    "er_arcade": "INTEGER",
    "er_historical": "INTEGER",
    "er_simulation": "INTEGER",
    # 科技树归属。子国家（荷兰/芬兰等）的载具挂在主树下，
    # 热力图按这一列分列，按 country_id 分会让子国家单独占列。
    "tree_country_id": "INTEGER",
}


def load_catalog(path: Path | None = None) -> dict:
    path = path or CATALOG_PATH
    if not path.exists():
        raise FileNotFoundError(
            f"载具目录不存在：{path}\n先跑 python tools/build_catalog.py --download"
        )
    return json.loads(path.read_text(encoding="utf-8"))


def ensure_columns(conn: sqlite3.Connection) -> list[str]:
    existing = {row[1] for row in conn.execute("PRAGMA table_info(unit)")}
    added = []
    for column, sql_type in UNIT_COLUMNS.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE unit ADD COLUMN {column} {sql_type}")
            added.append(column)
    if "name_zh" not in {row[1] for row in conn.execute("PRAGMA table_info(country)")}:
        conn.execute("ALTER TABLE country ADD COLUMN name_zh TEXT")
        added.append("country.name_zh")
    return added


def apply(conn: sqlite3.Connection, catalog: dict | None = None) -> dict:
    """把目录写进 unit / country 表。已存在的行原地更新。"""
    catalog = catalog if catalog is not None else load_catalog()
    ensure_columns(conn)

    rows = list(conn.execute("SELECT id, name FROM unit"))
    updates, missing = [], []
    countries: dict[str, str] = {}
    trees: dict[int, str] = {}      # unit_id -> tree 的国家 key

    for unit_id, name in rows:
        entry = catalog.get(name)
        if not entry:
            missing.append(name)
            continue
        updates.append((
            entry.get("zh"), entry.get("zh_full"), entry.get("en"), entry.get("ru"),
            entry.get("type"), entry.get("type_zh"),
            entry.get("cls"), entry.get("cls_zh"),
            entry.get("rank"),
            entry.get("br_arcade"), entry.get("br_historical"),
            entry.get("br_simulation"),
            entry.get("er_arcade"), entry.get("er_historical"),
            entry.get("er_simulation"),
            unit_id,
        ))
        if entry.get("country") and entry.get("country_zh"):
            countries[entry["country"]] = entry["country_zh"]
        if entry.get("tree"):
            trees[unit_id] = entry["tree"]

    conn.execute("BEGIN")
    try:
        conn.executemany(
            """UPDATE unit SET display_name = ?, display_name_full = ?,
                               display_name_en = ?, display_name_ru = ?, vehicle_type = ?,
                               vehicle_type_zh = ?, vehicle_class = ?,
                               vehicle_class_zh = ?, tech_rank = ?,
                               br_arcade = ?, br_historical = ?, br_simulation = ?,
                               er_arcade = ?, er_historical = ?, er_simulation = ?
               WHERE id = ?""",
            updates,
        )
        # 国籍中文名
        conn.executemany(
            "UPDATE country SET name_zh = ? WHERE name = ?",
            [(zh, en) for en, zh in countries.items()],
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    _apply_trees(conn, trees)
    backfilled = _backfill_countries(conn, catalog)

    result = {
        "units": len(rows),
        "updated": len(updates),
        "missing": len(missing),
        "countries": len(countries),
        "country_backfilled": backfilled,
    }
    if missing:
        logger.warning("目录里没有这 %d 个载具（示例 %s），"
                       "多半是新版本新增的，重跑 build_catalog.py 即可",
                       len(missing), missing[:5])
    return result


def _apply_trees(conn: sqlite3.Connection, trees: dict[int, str]) -> int:
    """写入科技树归属。树本身也是 country 表里的一行。"""
    if not trees:
        return 0
    ids = {name: ident for name, ident in conn.execute("SELECT name, id FROM country")}
    missing = sorted(set(trees.values()) - ids.keys())
    if missing:
        conn.executemany("INSERT OR IGNORE INTO country (name) VALUES (?)",
                         [(m,) for m in missing])
        ids = {name: ident for name, ident in conn.execute("SELECT name, id FROM country")}
    pending = [(ids[tree], uid) for uid, tree in trees.items() if tree in ids]
    conn.execute("BEGIN")
    try:
        conn.executemany("UPDATE unit SET tree_country_id = ? WHERE id = ?", pending)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return len(pending)


def _backfill_countries(conn: sqlite3.Connection, catalog: dict) -> int:
    """给 country_id 为空的载具补上国籍。

    逐车战绩里的载具不带国家信息，只有改装记录才带；目录能把两边都补齐。
    """
    country_ids = {name: ident for name, ident in
                   conn.execute("SELECT name, id FROM country")}
    pending = []
    for unit_id, name in conn.execute(
        "SELECT id, name FROM unit WHERE country_id IS NULL"
    ):
        country = (catalog.get(name) or {}).get("country")
        if not country:
            continue
        if country not in country_ids:
            cur = conn.execute("INSERT OR IGNORE INTO country (name) VALUES (?)",
                               (country,))
            country_ids[country] = cur.lastrowid or conn.execute(
                "SELECT id FROM country WHERE name = ?", (country,)).fetchone()[0]
        pending.append((country_ids[country], unit_id))

    if pending:
        conn.execute("BEGIN")
        try:
            conn.executemany("UPDATE unit SET country_id = ? WHERE id = ?", pending)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return len(pending)

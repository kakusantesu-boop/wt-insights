"""排行页的载具中文名与筛选。

两个都是静默失效型的坑，所以单独测：

1. 中文名相关列（display_name_full / display_name_en）来自 catalog.py 的
   **可选**目录迁移。全新建的库只有 display_name —— 直接 SELECT 缺的列会让
   排行页在新部署上 500，而本地开发库正好有列时根本发现不了。
2. 筛选框现在收中文，但内部名必须继续精确匹配，否则老链接和书签全失效。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import connect, init_schema  # noqa: E402
from app.web import queries  # noqa: E402

CATALOG_COLUMNS = ("display_name_full", "display_name_en", "vehicle_type")


def _seed(conn, *, with_catalog_columns: bool) -> None:
    if with_catalog_columns:
        for column in CATALOG_COLUMNS:
            conn.execute(f"ALTER TABLE unit ADD COLUMN {column} TEXT")
    conn.execute("INSERT INTO gamemode (id, name) VALUES (1, 'historical')")
    conn.execute(
        "INSERT INTO user (id, nickname, datetime)"
        " VALUES (7, '某玩家', '2026-08-08 00:00:00')"
    )
    if with_catalog_columns:
        conn.execute(
            """INSERT INTO unit
               (id, name, display_name, display_name_full, display_name_en)
               VALUES (1, 'germ_pzkpfw_VI_ausf_e_tiger', '虎式',
                       '虎式 H1 (P)', 'Tiger H1')"""
        )
    else:
        conn.execute(
            "INSERT INTO unit (id, name, display_name)"
            " VALUES (1, 'germ_pzkpfw_VI_ausf_e_tiger', '虎式')"
        )
    # 第二辆没有中文名，用来验证回退到内部名而不是留空
    conn.execute("INSERT INTO unit (id, name, display_name) VALUES (2, 'no_zh_yet', NULL)")
    for unit_id in (1, 2):
        conn.execute(
            """INSERT INTO unit_stat
               (datetime, user_id, unit_id, gamemode_id, spawns, victories,
                defeats, deaths, air_kills, ground_kills, naval_kills)
               VALUES ('2026-08-08 00:00:00', 7, ?, 1, 50, 30, 20, 25, 0, 40, 0)""",
            (unit_id,),
        )


@pytest.fixture
def catalog_db(tmp_path):
    conn = connect(tmp_path / "catalog.sqlite3")
    init_schema(conn)
    _seed(conn, with_catalog_columns=True)
    yield conn
    conn.close()


def test_leaderboard_survives_a_database_without_the_catalog_columns(tmp_path):
    """全新库缺 display_name_full/_en —— 排行页必须照常出结果，不能 500。"""

    conn = connect(tmp_path / "fresh.sqlite3")
    init_schema(conn)
    _seed(conn, with_catalog_columns=False)

    columns = {row["name"] for row in conn.execute("PRAGMA table_info(unit)")}
    assert "display_name_full" not in columns  # 前提成立，否则这条测试没意义
    assert "display_name_en" not in columns

    rows = queries.vehicle_leaderboard(conn, mode="historical", min_spawns=1)
    titles = {row["title"] for row in rows}
    assert titles == {"虎式", "no_zh_yet"}
    # 筛选路径同样不能碰不存在的列
    assert [r["title"] for r in queries.vehicle_leaderboard(
        conn, unit="虎", mode="historical", min_spawns=1)] == ["虎式"]
    conn.close()


def test_leaderboard_shows_chinese_names_and_falls_back_to_the_internal_id(
    catalog_db,
):
    rows = queries.vehicle_leaderboard(catalog_db, mode="historical", min_spawns=1)
    by_unit = {row["unit"]: row for row in rows}

    tiger = by_unit["germ_pzkpfw_VI_ausf_e_tiger"]
    assert tiger["title"] == "虎式"
    assert tiger["untranslated"] is False

    # 没中文名的绝不留空白 —— 宁可显示原始 id，并标记出来供前端弱化
    missing = by_unit["no_zh_yet"]
    assert missing["title"] == "no_zh_yet"
    assert missing["untranslated"] is True


@pytest.mark.parametrize(
    "needle",
    [
        "虎式",                              # 中文精确
        "虎",                                # 中文片段
        "H1 (P)",                            # 中文全称里的型号片段
        "Tiger H1",                          # 英文精确
        "germ_pzkpfw_VI_ausf_e_tiger",       # 内部名精确：老链接不能失效
    ],
)
def test_leaderboard_filter_accepts_every_name_a_user_might_type(
    catalog_db, needle
):
    rows = queries.vehicle_leaderboard(
        catalog_db, unit=needle, mode="historical", min_spawns=1
    )
    assert [row["title"] for row in rows] == ["虎式"]


def test_leaderboard_filter_still_excludes_what_does_not_match(catalog_db):
    """过滤得真的会过滤 —— 否则上面那组用例全是假绿。"""

    assert queries.vehicle_leaderboard(
        catalog_db, unit="豹式", mode="historical", min_spawns=1
    ) == []


def test_russian_catalog_name_is_available_for_display_and_search(tmp_path, catalog_db):
    from app.catalog import apply
    from tools.build_catalog import build, load_names

    csv_path = tmp_path / "units.csv"
    csv_path.write_text(
        "<ID>;<English>;<Russian>;<Chinese>\n"
        "germ_pzkpfw_VI_ausf_e_tiger_shop;Tiger H1;Тигр H1;虎式\n",
        encoding="utf-8",
    )
    units = build(load_names(csv_path), {}, {})
    apply(catalog_db, units)
    rows = queries.vehicle_leaderboard(catalog_db, unit="Тигр", mode="historical", min_spawns=1)
    assert len(rows) == 1
    assert rows[0]["display_name_ru"] == "Тигр H1"
    assert queries.vehicles(catalog_db, 7)[0]["display_name_ru"] == "Тигр H1"

"""Extraction from generated FAT BLK test data."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ingest.extract import GAME_MODES  # noqa: E402

from tests.fictional_wt import sample_stats  # noqa: E402


def test_user_identity() -> None:
    data = sample_stats("bravo")
    assert data.user.userid == 10000002
    assert data.user.nickname == "ExamplePilotBravo"
    assert data.user.register_day is not None
    assert data.user.register_day.year == 2020


def test_unit_stats_have_explicit_gamemode() -> None:
    """模式必须来自树的路径，不能是猜的。"""
    data = sample_stats("bravo")
    assert data.unit_stats, "没抽出逐车战绩"
    modes = {s.gamemode for s in data.unit_stats}
    assert modes <= set(GAME_MODES), f"出现了未知模式: {modes - set(GAME_MODES)}"


def test_stats_are_internally_consistent() -> None:
    """胜+负不该超过出击数；解析错位这条必然崩。"""
    data = sample_stats("bravo")
    for stat in data.unit_stats:
        assert stat.victories <= stat.spawns, f"{stat.unit}: 胜 > 出击"
        assert stat.defeats <= stat.spawns, f"{stat.unit}: 负 > 出击"


def test_no_negative_counters() -> None:
    data = sample_stats("bravo")
    for stat in data.unit_stats:
        for name in ("spawns", "deaths", "victories", "defeats",
                     "air_kills", "ground_kills", "naval_kills"):
            assert getattr(stat, name) >= 0, f"{stat.unit}.{name} 为负"


def test_modifications_carry_country() -> None:
    data = sample_stats("bravo")
    assert data.modifications, "没抽出改装记录"
    countries = {m.country for m in data.modifications}
    assert any(c.startswith("country_") for c in countries), (
        f"改装记录没带上国家: {sorted(countries)[:5]}"
    )


def test_每辆车每模式只出现一次() -> None:
    """同一辆车在同一模式下重复出现，说明遍历路径写重了。"""
    data = sample_stats("bravo")
    seen = [(s.unit, s.gamemode) for s in data.unit_stats]
    assert len(seen) == len(set(seen)), "出现重复的 (车, 模式) 组合"


def test_leaderboard_metrics_are_extracted_by_battle_scope() -> None:
    data = sample_stats()
    rows = {(s.scope, s.period): s for s in data.leaderboard_stats}

    ground_rb = rows[("tank_realistic", "total")]
    assert ground_rb.sessions == 125
    assert ground_rb.victories == 75
    assert ground_rb.spawns == 200
    assert ground_rb.kills == 240
    assert ground_rb.deaths == 150
    assert ground_rb.average_score == pytest.approx(1200, rel=1e-5)
    assert ground_rb.win_rate == pytest.approx(0.6, rel=1e-5)
    assert ground_rb.kr == pytest.approx(240 / 200, rel=1e-5)
    assert ground_rb.kd == pytest.approx(240 / 150, rel=1e-5)

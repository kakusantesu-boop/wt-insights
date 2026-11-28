"""块树 → 结构化行。

纯函数，不碰数据库，所以能拿样本直接测。

树的形状（实测确认）::

    ROOT                                  身份字段：nick / userid / clanTag / lastDay …
    ├── era              > country_*      每国的最高等级
    ├── unitsPerCountry  > country_*      每国车辆数 / 精英车数
    ├── aircrafts        > country_*      每国【逐车改装进度】
    ├── slots            > country_*
    ├── summary
    ├── userstat         > arcade|historical|simulation > total > <车辆内部名>
    │                                     ↑ 这条路径就是【逐车战绩】
    └── leaderboard / unlocks / titles …

模式名到通用叫法：arcade=街机(AB)，historical=历史(RB)，simulation=全真(SB)。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..decode.charblk import Block

#: userstat 下的模式块名。Gaijin 内部用 historical 表示 RB。
GAME_MODES = ("arcade", "historical", "simulation")

# leaderboard 使用另一套模式名。海战模式在响应里仍沿用早期的 test_ship_* 命名，
# 入库前统一成对外更清楚的 naval_*。
LEADERBOARD_SCOPES = {
    "air_arcade": "air_arcade",
    "air_realistic": "air_realistic",
    "air_simulation": "air_simulation",
    "tank_arcade": "tank_arcade",
    "tank_realistic": "tank_realistic",
    "tank_simulation": "tank_simulation",
    "test_ship_arcade": "naval_arcade",
    "test_ship_realistic": "naval_realistic",
}

LEADERBOARD_PERIODS = {
    "value_total": "total",
    "value_inhistory": "history",
}

#: 逐车战绩块里我们关心的整数字段 -> DB 列名
UNIT_STAT_FIELDS = {
    "flyouts": "spawns",
    "deaths": "deaths",
    "victories": "victories",
    "defeats": "defeats",
    "air_kills": "air_kills",
    "ground_kills": "ground_kills",
    "naval_kills": "naval_kills",
    "wp_total": "silver_lions",
    "online_exp_total": "experience",
    "was_in_session": "was_in_lineup",
}


@dataclass
class UserRecord:
    userid: int
    nickname: str | None = None
    clan_id: int | None = None
    clan_tag: str | None = None
    clan_name: str | None = None
    clan_type: str | None = None
    clan_member_role: str | None = None
    last_day: datetime | None = None
    register_day: datetime | None = None
    title: str | None = None
    icon: str | None = None
    frame: str | None = None
    background: str | None = None


@dataclass
class UnitStat:
    unit: str
    gamemode: str
    spawns: int = 0
    deaths: int = 0
    victories: int = 0
    defeats: int = 0
    air_kills: int = 0
    ground_kills: int = 0
    naval_kills: int = 0
    silver_lions: int = 0
    experience: int = 0
    was_in_lineup: int = 0

    @property
    def kills(self) -> int:
        return self.air_kills + self.ground_kills + self.naval_kills


@dataclass
class ModificationStatus:
    unit: str
    country: str
    status: int


@dataclass
class LeaderboardStat:
    scope: str
    period: str
    victories: int = 0
    sessions: int = 0
    spawns: int = 0
    kills: int = 0
    deaths: int = 0
    score: int = 0
    win_rate: float | None = None
    kd: float | None = None
    kr: float | None = None
    average_score: float | None = None


@dataclass
class Extracted:
    user: UserRecord
    unit_stats: list[UnitStat] = field(default_factory=list)
    modifications: list[ModificationStatus] = field(default_factory=list)
    leaderboard_stats: list[LeaderboardStat] = field(default_factory=list)


def _as_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _as_ts(value: object) -> datetime | None:
    """Gaijin 用 Unix 秒。0 表示没有。"""
    seconds = _as_int(value)
    if not seconds:
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _as_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _as_number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def extract_user(root: Block) -> UserRecord:
    f = root.fields
    userid = _as_int(f.get("userid"))
    if userid is None:
        # userid 在响应里是字符串
        raw = _as_str(f.get("userid"))
        userid = int(raw) if raw and raw.isdigit() else 0
    return UserRecord(
        userid=userid,
        nickname=_as_str(f.get("nick")),
        clan_id=_as_int(f.get("clanId")) or (
            int(f["clanId"]) if isinstance(f.get("clanId"), str)
            and str(f["clanId"]).isdigit() else None
        ),
        clan_tag=_as_str(f.get("clanTag")),
        clan_name=_as_str(f.get("clanName")),
        clan_type=_as_str(f.get("clanType")),
        clan_member_role=_as_str(f.get("clanMemberRole")),
        last_day=_as_ts(f.get("lastDay")),
        register_day=_as_ts(f.get("registerDay")),
        title=_as_str(f.get("title")),
        icon=_as_str(f.get("icon")),
        frame=_as_str(f.get("frame")),
        background=_as_str(f.get("background")),
    )


def extract_unit_stats(root: Block) -> list[UnitStat]:
    """走 userstat > 模式 > total > 车辆 这条路径，模式归属是显式的，不靠猜。"""
    stats: list[UnitStat] = []

    for userstat in root.find("userstat"):
        for mode_block in userstat.children:
            mode = mode_block.name
            if mode not in GAME_MODES:
                continue
            for total_block in mode_block.children:
                if total_block.name != "total":
                    continue
                for unit_block in total_block.children:
                    if not unit_block.name or "flyouts" not in unit_block.fields:
                        continue
                    row = UnitStat(unit=unit_block.name, gamemode=mode)
                    for src, dst in UNIT_STAT_FIELDS.items():
                        value = _as_int(unit_block.fields.get(src))
                        if value is not None:
                            setattr(row, dst, value)
                    stats.append(row)
    return stats


def extract_modifications(root: Block) -> list[ModificationStatus]:
    """aircrafts > country_* > {车名: 改装状态}。"""
    out: list[ModificationStatus] = []
    for aircrafts in root.find("aircrafts"):
        for country_block in aircrafts.children:
            country = country_block.name or "unknown"
            for unit, status in country_block.fields.items():
                value = _as_int(status)
                if value is not None:
                    out.append(ModificationStatus(unit=unit, country=country, status=value))
    return out


def extract_leaderboard_stats(root: Block) -> list[LeaderboardStat]:
    """抽取官网排行榜口径的模式汇总。

    这里使用明确标为 ``*_kills_player`` 的字段计算 KD/KR，排除 AI 和 bot。
    Gaijin 同时返回部分比率；缺失时才用原始计数回算。
    """
    out: list[LeaderboardStat] = []
    for leaderboard in root.find("leaderboard"):
        for scope_block in leaderboard.children:
            scope = LEADERBOARD_SCOPES.get(scope_block.name or "")
            if scope is None:
                continue
            for period_block in scope_block.children:
                period = LEADERBOARD_PERIODS.get(period_block.name or "")
                if period is None:
                    continue

                values: dict[str, int | float] = {}
                value_key = period_block.name
                for metric in period_block.children:
                    value = metric.fields.get(value_key)
                    if metric.name and isinstance(value, (int, float)) and not isinstance(value, bool):
                        values[metric.name] = value

                victories = int(values.get("each_player_victories", 0))
                sessions = int(values.get("each_player_session", 0))
                spawns = sum(
                    int(values.get(name, 0))
                    for name in ("air_spawn", "ground_spawn", "naval_spawn")
                )
                kills = sum(
                    int(values.get(name, 0))
                    for name in (
                        "air_kills_player",
                        "ground_kills_player",
                        "naval_kills_player",
                    )
                )
                deaths = sum(
                    int(values.get(name, 0))
                    for name in ("air_death", "ground_death", "naval_death")
                )
                score = int(values.get("score", 0))

                win_rate = _as_number(values.get("victories_battles"))
                average_score = _as_number(values.get("averageScore"))
                if win_rate is None and sessions:
                    win_rate = victories / sessions
                if average_score is None and sessions:
                    average_score = score / sessions

                out.append(
                    LeaderboardStat(
                        scope=scope,
                        period=period,
                        victories=victories,
                        sessions=sessions,
                        spawns=spawns,
                        kills=kills,
                        deaths=deaths,
                        score=score,
                        win_rate=win_rate,
                        kd=(kills / deaths) if deaths else None,
                        kr=(kills / spawns) if spawns else None,
                        average_score=average_score,
                    )
                )
    return out


def extract(root: Block) -> Extracted:
    return Extracted(
        user=extract_user(root),
        unit_stats=extract_unit_stats(root),
        modifications=extract_modifications(root),
        leaderboard_stats=extract_leaderboard_stats(root),
    )

"""把抽取结果写进 SQLite。

快照式：每次抓取插一批新行，靠 datetime 做时间序列，不覆盖历史，
这样才能看出「这个玩家上个月胜率变了多少」——恰好是鲨鱼网做不到的。
6 小时 TTL 只决定何时重抓（见 app.db.freshness），不删旧快照。

改装状态例外：只在状态变化时插新行，否则每次抓取都会为上千辆车各插一行。

## 性能

朴素写法是「每行一次往返」：每条战绩查一次 unit、查一次 gamemode、再 INSERT 一次，
一个玩家 1645 条战绩 + 1758 条改装要跑五千多次往返，MariaDB 上实测约 17 秒。

这里改成三步：维度表一次性读进内存 → 缺失值批量补写 → 事实表 executemany 批量插，
往返次数从 O(行数) 降到 O(1)。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone

from ..db import TIME_FMT, now_text
from .extract import Extracted

logger = logging.getLogger(__name__)


class Store:
    """维度缓存挂在实例上，连续处理多个玩家时只在第一个身上付一次加载成本。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._units: dict[str, int] | None = None
        #: 库里还没记国家的车。只有这些需要补写 country_id——
        #: 无条件为上千辆车跑 UPDATE 会把批量优化的收益全吃掉。
        self._units_missing_country: set[str] = set()
        self._gamemodes: dict[str, int] | None = None
        self._countries: dict[str, int] | None = None

    # ---------------------------------------------------------------- 维度表

    def _load(self, table: str, column: str) -> dict[str, int]:
        rows = self.conn.execute(f"SELECT {column}, id FROM {table}").fetchall()
        return {row[0]: row[1] for row in rows}

    def _load_units(self) -> dict[str, int]:
        mapping: dict[str, int] = {}
        for name, ident, country_id in self.conn.execute(
            "SELECT name, id, country_id FROM unit"
        ):
            mapping[name] = ident
            if country_id is None:
                self._units_missing_country.add(name)
        return mapping

    def _resolve(self, table: str, column: str, cache_attr: str,
                 names: set[str]) -> dict[str, int]:
        cache: dict[str, int] | None = getattr(self, cache_attr)
        if cache is None:
            cache = self._load(table, column)
            setattr(self, cache_attr, cache)

        missing = sorted(names - cache.keys())
        if missing:
            self.conn.executemany(
                f"INSERT OR IGNORE INTO {table} ({column}) VALUES (?)",
                [(name,) for name in missing],
            )
            placeholders = ",".join("?" * len(missing))
            for name, ident in self.conn.execute(
                f"SELECT {column}, id FROM {table} WHERE {column} IN ({placeholders})",
                missing,
            ):
                cache[name] = ident
        return cache

    def _resolve_units(self, units: dict[str, str | None]) -> dict[str, int]:
        """载具按名字唯一。country 只在该车还没记国家时补上。

        不按 (name, country) 联合查：unit_stat 里的车不带国家信息，
        联合查会为同一辆车造出两行。
        """
        if self._units is None:
            self._units = self._load_units()

        missing = sorted(set(units) - self._units.keys())
        if missing:
            countries = self._resolve(
                "country", "name", "_countries",
                {c for c in units.values() if c},
            )
            self.conn.executemany(
                "INSERT OR IGNORE INTO unit (name, country_id) VALUES (?, ?)",
                [(name, countries.get(units[name] or "")) for name in missing],
            )
            placeholders = ",".join("?" * len(missing))
            for name, ident in self.conn.execute(
                f"SELECT name, id FROM unit WHERE name IN ({placeholders})", missing
            ):
                self._units[name] = ident
                if not units.get(name):
                    self._units_missing_country.add(name)

        backfill = {n: c for n, c in units.items()
                    if c and n in self._units_missing_country}
        if backfill:
            countries = self._resolve(
                "country", "name", "_countries", set(backfill.values())
            )
            self.conn.executemany(
                "UPDATE unit SET country_id = ? WHERE id = ? AND country_id IS NULL",
                [(countries[c], self._units[n]) for n, c in backfill.items()],
            )
            self._units_missing_country -= backfill.keys()

        return self._units

    # ---------------------------------------------------------------- 写入

    def _ensure_clan(self, user, when: str) -> int | None:
        if not user.clan_id:
            return None
        self.conn.execute(
            """INSERT INTO clan (id, tag, name, type, datetime) VALUES (?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
                   tag = excluded.tag, name = excluded.name,
                   type = excluded.type, datetime = excluded.datetime""",
            (user.clan_id, user.clan_tag, user.clan_name, user.clan_type, when),
        )
        return user.clan_id

    def save(self, data: Extracted, *, when: datetime | str | None = None) -> dict[str, int]:
        if isinstance(when, datetime):
            when_text = when.astimezone(timezone.utc).strftime(TIME_FMT)
        else:
            when_text = when or now_text()

        user = data.user
        if not user.userid:
            raise ValueError("抽取结果里没有 userid，拒绝写入")

        self.conn.execute("BEGIN")
        try:
            # 中队必须先落库：user.clan_id 有外键指向 clan(id)
            clan_id = self._ensure_clan(user, when_text)

            self.conn.execute(
                """INSERT INTO user (id, nickname, clan_id, clan_member_role_id,
                                     last_day, register_day, icon_id, datetime,
                                     fetch_failed_at, fetch_error, fetch_fail_count)
                   VALUES (?,?,?,?,?,?,?,?,NULL,NULL,0)
                   ON CONFLICT(id) DO UPDATE SET
                       nickname = excluded.nickname,
                       clan_id = excluded.clan_id,
                       clan_member_role_id = excluded.clan_member_role_id,
                       last_day = excluded.last_day,
                       register_day = excluded.register_day,
                       icon_id = excluded.icon_id,
                       datetime = excluded.datetime,
                       fetch_failed_at = NULL,
                       fetch_error = NULL,
                       fetch_fail_count = 0""",
                (user.userid, user.nickname, clan_id, user.clan_member_role,
                 _fmt(user.last_day), _fmt(user.register_day), user.icon, when_text),
            )

            written = {
                "unit_stat": self._save_unit_stats(data, user.userid, when_text),
                "modification": self._save_modifications(data, user.userid, when_text),
                "leaderboard_stat": self._save_leaderboard_stats(
                    data, user.userid, when_text
                ),
            }
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

        logger.info(
            "userid=%s 写入 %d 条逐车战绩、%d 条改装变更",
            user.userid, written["unit_stat"], written["modification"],
        )
        return written

    def _save_unit_stats(self, data: Extracted, userid: int, when: str) -> int:
        if not data.unit_stats:
            return 0

        # 一并把改装记录里的车/国家解析掉，省一轮往返
        units: dict[str, str | None] = {s.unit: None for s in data.unit_stats}
        for mod in data.modifications:
            units.setdefault(mod.unit, None)
            if mod.country:
                units[mod.unit] = mod.country
        unit_ids = self._resolve_units(units)
        mode_ids = self._resolve(
            "gamemode", "name", "_gamemodes", {s.gamemode for s in data.unit_stats}
        )

        rows = [
            (when, userid, unit_ids[s.unit], mode_ids[s.gamemode], s.spawns,
             s.deaths, s.experience, s.silver_lions, s.ground_kills, s.air_kills,
             s.naval_kills, s.was_in_lineup, s.defeats, s.victories)
            for s in data.unit_stats
        ]
        self.conn.executemany(
            """INSERT INTO unit_stat
               (datetime, user_id, unit_id, gamemode_id, spawns, deaths,
                experience, silver_lions, ground_kills, air_kills, naval_kills,
                was_in_lineup, defeats, victories)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )
        return len(rows)

    def _save_modifications(self, data: Extracted, userid: int, when: str) -> int:
        if not data.modifications:
            return 0

        unit_ids = self._resolve_units({m.unit: m.country for m in data.modifications})

        # 一条查询取回该玩家每辆车最近一次的改装状态
        current = {
            row[0]: row[1]
            for row in self.conn.execute(
                """SELECT ums.unit_id, ums.modification_status_id
                   FROM user_modification_status ums
                   JOIN (SELECT unit_id, MAX(datetime) AS mx
                         FROM user_modification_status
                         WHERE user_id = ? GROUP BY unit_id) latest
                     ON latest.unit_id = ums.unit_id AND latest.mx = ums.datetime
                   WHERE ums.user_id = ?""",
                (userid, userid),
            )
        }

        changed = []
        for mod in data.modifications:
            unit_id = unit_ids[mod.unit]
            if current.get(unit_id) != mod.status:
                changed.append((when, userid, unit_id, mod.status))
                # 同一辆车在多个国家块里重复出现时，避免同批插两次
                current[unit_id] = mod.status

        if changed:
            self.conn.executemany(
                """INSERT INTO user_modification_status
                   (datetime, user_id, unit_id, modification_status_id)
                   VALUES (?,?,?,?)""",
                changed,
            )
        return len(changed)

    def _save_leaderboard_stats(self, data: Extracted, userid: int, when: str) -> int:
        if not data.leaderboard_stats:
            return 0
        rows = [
            (
                when, userid, stat.scope, stat.period, stat.victories, stat.sessions,
                stat.spawns, stat.kills, stat.deaths, stat.score, stat.win_rate,
                stat.kd, stat.kr, stat.average_score,
            )
            for stat in data.leaderboard_stats
        ]
        self.conn.executemany(
            """INSERT INTO leaderboard_stat
               (datetime, user_id, scope, period, victories, sessions, spawns,
                kills, deaths, score, win_rate, kd, kr, average_score)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )
        return len(rows)


def _fmt(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).strftime(TIME_FMT) if value else None

from __future__ import annotations

import ast
from datetime import datetime, timezone
import json
from pathlib import Path
import threading

from app.db import TIME_FMT, connect, init_schema
from app.decode.charblk import parse
from app.gaijin.client import UserSearchResult
from app.ingest.extract import extract
from app.ingest.store import Store
from app.lookup import service
from app.lookup import stats as lookup_stats
from app.lookup import worker as worker_module
from app.lookup.worker import LookupWorker


from tests.fictional_wt import sample_stats  # noqa: E402
LOOKUP_PACKAGE = Path(__file__).resolve().parents[1] / "app" / "lookup"


def test_lookup_result_storage_migrates_existing_database(tmp_path) -> None:
    path = tmp_path / "lookup-migration.sqlite3"
    conn = connect(path)
    conn.execute(
        """CREATE TABLE lookup_job (
             id TEXT PRIMARY KEY,
             client_key_fingerprint TEXT NOT NULL,
             client_request_id TEXT NOT NULL,
             request_hash TEXT NOT NULL,
             scope TEXT NOT NULL,
             state TEXT NOT NULL,
             created_at TEXT NOT NULL,
             updated_at TEXT NOT NULL,
             expires_at TEXT NOT NULL,
             completed_at TEXT,
             UNIQUE (client_key_fingerprint, client_request_id)
           )"""
    )
    init_schema(conn)
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(lookup_job)")
    }
    conn.close()
    assert {
        "result_json",
        "result_hash",
        "result_generated_at",
    } <= columns


def test_lookup_package_does_not_import_web_or_live_modules() -> None:
    violations: list[str] = []
    for path in sorted(LOOKUP_PACKAGE.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if node.level == 2:
                    module = f"app.{module}"
                modules = [module]
            else:
                continue
            for module in modules:
                if module == "app.web" or module.startswith("app.web."):
                    violations.append(f"{path.name}:{node.lineno}:{module}")
                if module == "app.live" or module.startswith("app.live."):
                    violations.append(f"{path.name}:{node.lineno}:{module}")
    assert violations == []


def test_lookup_vehicle_projection_keeps_missions_and_spawns_distinct(
    tmp_path,
) -> None:
    path = tmp_path / "lookup-stats.sqlite3"
    conn = connect(path)
    init_schema(conn)
    conn.execute("ALTER TABLE unit ADD COLUMN display_name_en TEXT")
    conn.execute("ALTER TABLE unit ADD COLUMN vehicle_type TEXT")
    conn.execute("INSERT INTO user (id, nickname) VALUES (1, 'FormulaPilot')")
    conn.execute(
        "INSERT INTO gamemode (id, name) VALUES (1, 'historical')"
    )
    conn.execute(
        """INSERT INTO unit
           (id, name, display_name, display_name_en, vehicle_type)
           VALUES (1, 'test_tank', 'Test Tank', 'Test Tank', 'tank')"""
    )
    conn.execute(
        """INSERT INTO unit_stat
           (datetime, user_id, unit_id, gamemode_id, spawns, deaths,
            ground_kills, air_kills, naval_kills, defeats, victories)
           VALUES ('2026-08-07 00:00:00', 1, 1, 1, 40, 8,
                   20, 0, 0, 5, 10)"""
    )
    rows = lookup_stats.notable_vehicles(
        conn,
        1,
        domain="ground",
        mode="historical",
        min_spawns=1,
    )
    conn.close()

    assert len(rows) == 1
    assert rows[0]["missions"] == 15
    assert rows[0]["spawns"] == 40
    assert rows[0]["winrate"] == 66.7
    assert rows[0]["kd"] == 2.5
    assert rows[0]["kr"] == 0.5


def test_requested_scope_uses_its_own_leaderboard_timestamp(tmp_path) -> None:
    path = tmp_path / "lookup-requested-asof.sqlite3"
    conn = connect(path)
    init_schema(conn)
    conn.execute(
        """INSERT INTO user (id, nickname, datetime)
           VALUES (1, 'AsOfPilot', '2026-08-07 00:00:00')"""
    )
    for scope, stamp in (
        ("tank_realistic", "2026-08-07 01:00:00"),
        ("air_realistic", "2026-08-07 02:00:00"),
    ):
        conn.execute(
            """INSERT INTO leaderboard_stat
               (datetime, user_id, scope, period, victories, sessions,
                spawns, kills, deaths, score, win_rate, kd, kr,
                average_score)
               VALUES (?, 1, ?, 'total', 5, 10, 20, 8, 4, 10000,
                       0.5, 2.0, 0.4, 1000)""",
            (stamp, scope),
        )
    packet = service._player_match_packet(
        conn,
        1,
        "tank_realistic",
    )
    conn.close()

    assert packet["schema"] == "wt-player-match-packet.v1"
    assert (
        packet["freshness"]["requested_scope_as_of"]
        == "2026-08-07 01:00:00"
    )
    assert (
        packet["total_scope_summaries"]["as_of"]
        == "2026-08-07 02:00:00"
    )
    requested = packet["requested_scope"]["aggregate"]
    assert requested["scope"] == "tank_realistic"
    assert requested["period"] == "total"


def test_player_match_packet_limits_requested_mode_vehicles_by_spawns(
    tmp_path,
) -> None:
    path = tmp_path / "lookup-top-vehicles.sqlite3"
    conn = connect(path)
    init_schema(conn)
    conn.execute("ALTER TABLE unit ADD COLUMN vehicle_type TEXT")
    conn.execute("ALTER TABLE unit ADD COLUMN display_name_en TEXT")
    conn.execute(
        """INSERT INTO user (id, nickname, datetime)
           VALUES (1, 'TopPilot', '2026-08-07 00:00:00')"""
    )
    conn.execute("INSERT INTO country (id, name) VALUES (1, 'test')")
    conn.execute(
        "INSERT INTO gamemode (id, name) VALUES (1, 'historical')"
    )
    for index in range(25):
        unit_id = index + 1
        spawns = 100 - index
        conn.execute(
            """INSERT INTO unit
               (id, name, country_id, display_name, vehicle_type)
               VALUES (?, ?, 1, ?, 'tank')""",
            (unit_id, f"unit-{unit_id:02d}", f"Vehicle {unit_id:02d}"),
        )
        conn.execute(
            """INSERT INTO unit_stat
               (datetime, user_id, unit_id, gamemode_id, spawns, deaths,
                experience, silver_lions, ground_kills, air_kills,
                naval_kills, was_in_lineup, defeats, victories)
               VALUES ('2026-08-07 01:00:00', 1, ?, 1, ?, 10,
                       1234, 5678, 20, 1, 2, 1, 5, 15)""",
            (unit_id, spawns),
        )

    packet = service._player_match_packet(conn, 1, "tank_realistic")
    conn.close()

    vehicles = packet["top_vehicles"]
    assert vehicles["total"] == 25
    assert vehicles["included"] == 20
    assert vehicles["truncated"] is True
    assert vehicles["partial"] is False
    assert [row["spawns"] for row in vehicles["rows"]] == list(
        range(100, 80, -1)
    )
    first = vehicles["rows"][0]
    assert first["missions"] == first["victories"] + first["defeats"]
    assert first["kills"] == (
        first["air_kills"] + first["ground_kills"] + first["naval_kills"]
    )
    assert first["experience"] == 1234
    assert first["silver_lions"] == 5678
    assert first["catalog"]["display_name"] == "Vehicle 01"


def test_player_match_packet_enforces_scope_vehicle_product_policy(
    tmp_path,
) -> None:
    path = tmp_path / "lookup-vehicle-policy.sqlite3"
    conn = connect(path)
    init_schema(conn)
    conn.execute("ALTER TABLE unit ADD COLUMN vehicle_type TEXT")
    conn.execute("ALTER TABLE unit ADD COLUMN display_name_en TEXT")
    conn.execute(
        """INSERT INTO user (id, nickname, datetime)
           VALUES (1, 'PolicyPilot', '2026-08-07 00:00:00')"""
    )
    conn.executemany(
        "INSERT INTO gamemode (id, name) VALUES (?, ?)",
        [(1, "historical"), (2, "arcade")],
    )
    units = [
        (1, "z_tank", "Tank", "tank"),
        (2, "a_aircraft", "Aircraft", "aircraft"),
        (3, "m_helicopter", "Helicopter", "helicopter"),
        (4, "s_ship", "Ship", "ship"),
    ]
    conn.executemany(
        """INSERT INTO unit (id, name, display_name, vehicle_type)
           VALUES (?, ?, ?, ?)""",
        units,
    )
    stats = [
        # Historical: helicopter first; aircraft wins the 50-spawn unit tie.
        (1, 1, 50),
        (2, 1, 50),
        (3, 1, 60),
        (4, 1, 200),
        # Arcade aircraft/helicopter must not leak into ground arcade.
        (1, 2, 40),
        (2, 2, 100),
        (3, 2, 90),
        (4, 2, 300),
    ]
    conn.executemany(
        """INSERT INTO unit_stat
           (datetime, user_id, unit_id, gamemode_id, spawns, deaths,
            experience, silver_lions, ground_kills, air_kills,
            naval_kills, was_in_lineup, defeats, victories)
           VALUES ('2026-08-07 01:00:00', 1, ?, ?, ?, 5,
                   100, 200, 10, 2, 1, 1, 4, 6)""",
        stats,
    )

    ground_realistic = service._player_match_packet(
        conn, 1, "tank_realistic"
    )["top_vehicles"]
    ground_arcade = service._player_match_packet(
        conn, 1, "tank_arcade"
    )["top_vehicles"]
    air_realistic = service._player_match_packet(
        conn, 1, "air_realistic"
    )["top_vehicles"]
    naval_realistic = service._player_match_packet(
        conn, 1, "naval_realistic"
    )["top_vehicles"]
    notable_ground_realistic = lookup_stats.notable_vehicles(
        conn,
        1,
        domain="ground",
        mode="historical",
        limit=20,
        min_spawns=1,
    )
    notable_ground_arcade = lookup_stats.notable_vehicles(
        conn,
        1,
        domain="ground",
        mode="arcade",
        limit=20,
        min_spawns=1,
    )
    notable_air_realistic = lookup_stats.notable_vehicles(
        conn,
        1,
        domain="air",
        mode="historical",
        limit=20,
        min_spawns=1,
    )
    notable_naval_realistic = lookup_stats.notable_vehicles(
        conn,
        1,
        domain="naval",
        mode="historical",
        limit=20,
        min_spawns=1,
    )
    conn.close()

    assert ground_realistic["policy"] == "ground_mixed_top20"
    assert [row["unit"] for row in ground_realistic["rows"]] == [
        "m_helicopter",
        "a_aircraft",
        "z_tank",
    ]
    assert ground_realistic["total"] == 3
    assert ground_arcade["policy"] == "ground_arcade_tank_top20"
    assert [row["unit"] for row in ground_arcade["rows"]] == ["z_tank"]
    assert air_realistic["policy"] == "air_aircraft_top20"
    assert [row["unit"] for row in air_realistic["rows"]] == ["a_aircraft"]
    assert naval_realistic["policy"] == "disabled_by_product"
    assert naval_realistic["total"] == 0
    assert naval_realistic["included"] == 0
    assert naval_realistic["truncated"] is False
    assert naval_realistic["rows"] == []
    assert {row["unit"] for row in notable_ground_realistic} == {
        "z_tank",
        "a_aircraft",
        "m_helicopter",
    }
    assert [row["unit"] for row in notable_ground_arcade] == ["z_tank"]
    assert [row["unit"] for row in notable_air_realistic] == ["a_aircraft"]
    assert notable_naval_realistic == []


def _create_job(path: Path, *, request_id: str = "worker-request-01"):
    data = sample_stats()
    conn = connect(path)
    init_schema(conn)
    job_id, created = service.create_job(
        conn,
        fingerprint="key-fingerprint",
        client_request_id=request_id,
        scope="tank_realistic",
        entries=[{"entry_id": "row-0", "nickname": data.user.nickname}],
        ttl_seconds=3600,
    )
    conn.close()
    assert created
    return job_id, data


def test_lookup_worker_resolves_all_ids_before_fetching_stats(tmp_path) -> None:
    path = tmp_path / "lookup-resolve-first.sqlite3"
    conn = connect(path)
    init_schema(conn)
    job_id, created = service.create_job(
        conn,
        fingerprint="key-fingerprint",
        client_request_id="resolve-first",
        scope="tank_realistic",
        entries=[
            {"entry_id": "enemy-0", "nickname": "EnemyFirst"},
            {"entry_id": "friendly-0", "nickname": "FriendlySecond"},
        ],
        ttl_seconds=3600,
    )
    conn.close()
    assert created
    events: list[str] = []

    def resolve(nickname: str):
        events.append(f"resolve:{nickname}")
        return UserSearchResult(100 + len(events), nickname)

    def fetch(userid: int):
        events.append(f"fetch:{userid}")
        raise AssertionError("stats fetch started before all IDs resolved")

    worker = LookupWorker(
        db_path=str(path),
        resolve=resolve,
        fetch=fetch,
        retry_delay_seconds=0,
    )

    assert worker._process_job_turn(job_id)
    assert worker._process_job_turn(job_id)

    assert events == [
        "resolve:EnemyFirst",
        "resolve:FriendlySecond",
    ]
    conn = connect(path)
    rows = conn.execute(
        """SELECT nickname, user_id, resolution_state, stats_state
           FROM lookup_entry WHERE job_id = ? ORDER BY ordinal""",
        (job_id,),
    ).fetchall()
    conn.close()
    assert [tuple(row) for row in rows] == [
        ("EnemyFirst", 101, "resolved", "pending"),
        ("FriendlySecond", 102, "resolved", "pending"),
    ]


def test_lookup_worker_lifecycle_resolves_fetches_and_builds_frontend_dto(
    tmp_path,
) -> None:
    path = tmp_path / "lookup-worker.sqlite3"
    job_id, data = _create_job(path)
    resolved: list[str] = []
    fetched: list[int] = []
    completed: list[str] = []

    def resolve(nickname: str):
        resolved.append(nickname)
        return UserSearchResult(data.user.userid, data.user.nickname)

    def fetch(userid: int):
        fetched.append(userid)
        return data

    worker = LookupWorker(
        db_path=str(path),
        resolve=resolve,
        fetch=fetch,
        retry_delay_seconds=0,
        on_job_terminal=completed.append,
    )
    worker.start()
    try:
        assert worker.wait_idle()
    finally:
        worker.stop()

    conn = connect(path)
    try:
        result = service.snapshot(
            conn,
            job_id,
            fingerprint="key-fingerprint",
            base_url="https://wt.example",
        )
        full_result = service.completed_result(
            conn,
            job_id,
            fingerprint="key-fingerprint",
        )
    finally:
        conn.close()
    assert resolved == [data.user.nickname]
    assert fetched == [data.user.userid]
    assert completed == ["key-fingerprint"]
    assert result["state"] == "completed"
    assert result["progress"] == {
        "total": 1,
        "terminal": 1,
        "resolved": 1,
        "ready": 1,
    }
    entry = result["entries"][0]
    assert entry["resolution_state"] == "resolved"
    assert entry["stats_state"] == "ready"
    assert entry["refresh_state"] == "refreshed"
    assert entry["userid"] == data.user.userid
    assert entry["battles"] == 125
    assert entry["battles"] != 200
    assert entry["winrate"] is not None
    assert entry["kd"] is not None
    assert entry["kr"] is not None
    assert entry["average_score"] is not None
    assert entry["threat_score"] is not None
    assert entry["threat_grade"] in {"S", "A", "B", "C"}
    assert set(entry["metric_levels"]) == {
        "winrate",
        "kd",
        "kr",
        "average_score",
    }
    assert entry["data_age"]
    assert entry["profile_updated_at"]
    assert entry["detail_url"] == f"https://wt.example/p/{data.user.userid}"

    assert full_result["packet_version"] == 1
    assert full_result["packet_schema"] == "wt-player-match-result.v1"
    assert len(full_result["packet_hash"]) == 64
    full_entry = full_result["entries"][0]
    assert full_entry["detail_url"] == f"/p/{data.user.userid}"
    assert full_entry["detail_path"] == f"/p/{data.user.userid}"
    assert full_entry["player_ref"] == f"user:{data.user.userid}"
    assert "player_data" not in full_entry
    assert len(full_result["players"]) == 1
    player = full_result["players"][0]
    assert player["player_ref"] == full_entry["player_ref"]
    assert player["userid"] == data.user.userid
    player_packet = player["player_packet"]
    assert player_packet["schema"] == "wt-player-match-packet.v1"
    assert player_packet["identity"]["userid"] == data.user.userid
    assert player_packet["identity"]["nickname"] == data.user.nickname
    requested = player_packet["requested_scope"]["aggregate"]
    assert requested["scope"] == "tank_realistic"
    assert requested["period"] == "total"
    assert requested["victories"] >= 0
    assert requested["sessions"] == 125
    summaries = player_packet["total_scope_summaries"]
    assert summaries["truncated"] is False
    assert summaries["total"] == summaries["included"] == len(
        {row.scope for row in data.leaderboard_stats if row.period == "total"}
    )
    vehicles = player_packet["top_vehicles"]
    assert vehicles["included"] <= 20
    assert vehicles["truncated"] == (vehicles["total"] > vehicles["included"])
    assert "vehicles" not in player_packet
    assert "modifications" not in player_packet
    serialized = repr(full_result)
    assert "client_key_fingerprint" not in serialized
    assert "password" not in serialized
    assert (
        len(
            json.dumps(
                full_result,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        < 256 * 1024
    )

    conn = connect(path)
    conn.execute(
        "UPDATE user SET nickname = 'ChangedAfterCompletion' WHERE id = ?",
        (data.user.userid,),
    )
    repeated = service.completed_result(
        conn,
        job_id,
        fingerprint="key-fingerprint",
    )
    conn.close()
    assert repeated == full_result


def test_completed_result_deduplicates_64_repeated_userids_and_poll_is_light(
    tmp_path,
    monkeypatch,
) -> None:
    path = tmp_path / "lookup-64-duplicates.sqlite3"
    conn = connect(path)
    init_schema(conn)
    job_id, _created = service.create_job(
        conn,
        fingerprint="key-fingerprint",
        client_request_id="duplicates-64",
        scope="tank_realistic",
        entries=[
            {"entry_id": f"row-{index}", "nickname": "RepeatedPilot"}
            for index in range(64)
        ],
        ttl_seconds=3600,
    )
    conn.execute(
        """INSERT INTO user (id, nickname, datetime)
           VALUES (99, 'RepeatedPilot', '2026-08-07 00:00:00')"""
    )
    for index in range(64):
        service.set_entry(
            conn,
            job_id=job_id,
            entry_id=f"row-{index}",
            user_id=99,
            resolution_state="resolved",
            stats_state="no_stats",
            refresh_state="ready",
        )

    entered_with_write_transaction: list[bool] = []
    original_prepare = service._prepare_completed_result

    def observed_prepare(*args, **kwargs):
        entered_with_write_transaction.append(bool(args[0].in_transaction))
        return original_prepare(*args, **kwargs)

    monkeypatch.setattr(
        service,
        "_prepare_completed_result",
        observed_prepare,
    )
    state, newly_complete = service.update_job_state(conn, job_id)
    assert state == "completed"
    assert newly_complete is True
    assert entered_with_write_transaction == [False]

    packet = service.completed_result(
        conn,
        job_id,
        fingerprint="key-fingerprint",
    )
    assert len(packet["entries"]) == 64
    assert len(packet["players"]) == 1
    assert {entry["player_ref"] for entry in packet["entries"]} == {
        "user:99"
    }
    assert all("player_packet" not in entry for entry in packet["entries"])
    stored_bytes = len(
        json.dumps(
            packet,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    assert stored_bytes < 512 * 1024

    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    overview = service.snapshot(
        conn,
        job_id,
        fingerprint="key-fingerprint",
    )
    conn.set_trace_callback(None)
    conn.close()
    assert overview["state"] == "completed"
    assert all(
        "result_json" not in statement.lower()
        for statement in statements
        if statement.lstrip().lower().startswith("select")
    )


def test_completed_result_keeps_failed_resolved_entry_without_fake_profile(
    tmp_path,
) -> None:
    path = tmp_path / "lookup-failed-no-profile.sqlite3"
    conn = connect(path)
    init_schema(conn)
    job_id, _created = service.create_job(
        conn,
        fingerprint="key-fingerprint",
        client_request_id="failed-no-profile",
        scope="tank_realistic",
        entries=[{"entry_id": "row-0", "nickname": "ResolvedPilot"}],
        ttl_seconds=3600,
    )
    service.set_entry(
        conn,
        job_id=job_id,
        entry_id="row-0",
        user_id=404404,
        resolution_state="resolved",
        stats_state="failed",
        refresh_state="refresh_failed",
        last_error="upstream profile fetch failed",
    )

    state, newly_complete = service.update_job_state(conn, job_id)
    packet = service.completed_result(
        conn,
        job_id,
        fingerprint="key-fingerprint",
    )
    repeated = service.completed_result(
        conn,
        job_id,
        fingerprint="key-fingerprint",
    )
    conn.close()

    assert state == "completed"
    assert newly_complete is True
    assert repeated == packet
    assert packet["players"] == []
    entry = packet["entries"][0]
    assert entry["userid"] == 404404
    assert entry["resolution_state"] == "resolved"
    assert entry["stats_state"] == "failed"
    assert entry["last_error"] == "upstream profile fetch failed"
    assert entry["player_ref"] is None


def test_completed_result_rebuilds_after_terminal_entry_binding_race(
    tmp_path,
    monkeypatch,
) -> None:
    path = tmp_path / "lookup-terminal-binding-race.sqlite3"
    conn = connect(path)
    init_schema(conn)
    conn.executemany(
        """INSERT INTO user (id, nickname, datetime)
           VALUES (?, ?, '2026-08-07 00:00:00')""",
        [(1, "FirstIdentity"), (2, "SecondIdentity")],
    )
    job_id, _created = service.create_job(
        conn,
        fingerprint="key-fingerprint",
        client_request_id="terminal-binding-race",
        scope="tank_realistic",
        entries=[{"entry_id": "row-0", "nickname": "ResolvedPilot"}],
        ttl_seconds=3600,
    )
    service.set_entry(
        conn,
        job_id=job_id,
        entry_id="row-0",
        user_id=1,
        resolution_state="resolved",
        stats_state="no_stats",
        refresh_state="ready",
    )

    original_prepare = service._prepare_completed_result
    prepare_calls = 0

    def mutate_binding_after_first_prepare(*args, **kwargs):
        nonlocal prepare_calls
        prepared = original_prepare(*args, **kwargs)
        prepare_calls += 1
        if prepare_calls == 1:
            race_conn = connect(path)
            try:
                service.set_entry(
                    race_conn,
                    job_id=job_id,
                    entry_id="row-0",
                    user_id=2,
                    resolution_state="resolved",
                    stats_state="no_stats",
                    refresh_state="ready",
                )
            finally:
                race_conn.close()
        return prepared

    monkeypatch.setattr(
        service,
        "_prepare_completed_result",
        mutate_binding_after_first_prepare,
    )
    state, newly_complete = service.update_job_state(conn, job_id)
    packet = service.completed_result(
        conn,
        job_id,
        fingerprint="key-fingerprint",
    )
    stored_userid = conn.execute(
        """SELECT user_id FROM lookup_entry
           WHERE job_id = ? AND entry_id = 'row-0'""",
        (job_id,),
    ).fetchone()["user_id"]
    conn.close()

    assert state == "completed"
    assert newly_complete is True
    assert prepare_calls == 2
    assert stored_userid == 2
    assert packet["entries"][0]["userid"] == 2
    assert packet["entries"][0]["player_ref"] == "user:2"
    assert [player["userid"] for player in packet["players"]] == [2]
    assert (
        packet["players"][0]["player_packet"]["identity"]["nickname"]
        == "SecondIdentity"
    )


def test_completed_result_64_unique_players_stays_below_client_byte_limit(
    tmp_path,
) -> None:
    path = tmp_path / "lookup-64-unique.sqlite3"
    conn = connect(path)
    init_schema(conn)
    conn.execute("ALTER TABLE unit ADD COLUMN vehicle_type TEXT")
    conn.execute("ALTER TABLE unit ADD COLUMN display_name_en TEXT")
    conn.execute(
        "INSERT INTO gamemode (id, name) VALUES (1, 'historical')"
    )
    conn.executemany(
        """INSERT INTO unit
           (id, name, display_name, display_name_en, vehicle_type)
           VALUES (?, ?, ?, ?, ?)""",
        [
            (
                index,
                f"unit-{index:02d}",
                f"Vehicle {index:02d}",
                f"Vehicle {index:02d}",
                ("tank", "aircraft", "helicopter")[index % 3],
            )
            for index in range(1, 21)
        ],
    )
    conn.executemany(
        """INSERT INTO user (id, nickname, datetime)
           VALUES (?, ?, '2026-08-07 00:00:00')""",
        [(userid, f"Pilot{userid:02d}") for userid in range(1, 65)],
    )
    conn.executemany(
        """INSERT INTO leaderboard_stat
           (datetime, user_id, scope, period, victories, sessions,
            spawns, kills, deaths, score, win_rate, kd, kr, average_score)
           VALUES ('2026-08-07 01:00:00', ?, 'tank_realistic', 'total',
                   60, 100, 200, 150, 75, 150000, 0.6, 2.0, 0.75, 1500)""",
        [(userid,) for userid in range(1, 65)],
    )
    conn.executemany(
        """INSERT INTO unit_stat
           (datetime, user_id, unit_id, gamemode_id, spawns, deaths,
            experience, silver_lions, ground_kills, air_kills,
            naval_kills, was_in_lineup, defeats, victories)
           VALUES ('2026-08-07 01:00:00', ?, ?, 1, ?, 10,
                   1000, 2000, 12, 3, 1, 1, 4, 6)""",
        [
            (userid, unit_id, 100 - unit_id)
            for userid in range(1, 65)
            for unit_id in range(1, 21)
        ],
    )
    job_id, _created = service.create_job(
        conn,
        fingerprint="key-fingerprint",
        client_request_id="unique-64",
        scope="tank_realistic",
        entries=[
            {"entry_id": f"row-{index}", "nickname": f"Pilot{index + 1:02d}"}
            for index in range(64)
        ],
        ttl_seconds=3600,
    )
    for index, userid in enumerate(range(1, 65)):
        service.set_entry(
            conn,
            job_id=job_id,
            entry_id=f"row-{index}",
            user_id=userid,
            resolution_state="resolved",
            stats_state="ready",
            refresh_state="ready",
        )
    service.update_job_state(conn, job_id)
    packet = service.completed_result(
        conn,
        job_id,
        fingerprint="key-fingerprint",
    )
    conn.close()

    encoded = json.dumps(
        packet,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    assert len(packet["players"]) == 64
    assert all(
        player["player_packet"]["top_vehicles"]["included"] == 20
        for player in packet["players"]
    )
    assert len(encoded) < 8 * 1024 * 1024


def test_lookup_worker_retries_resolution_a_finite_number_of_times(
    tmp_path,
) -> None:
    path = tmp_path / "lookup-retry.sqlite3"
    job_id, data = _create_job(path, request_id="worker-retry-01")
    calls = 0

    def flaky_resolve(_nickname: str):
        nonlocal calls
        calls += 1
        raise RuntimeError("temporary resolver failure")

    worker = LookupWorker(
        db_path=str(path),
        resolve=flaky_resolve,
        fetch=lambda _userid: data,
        max_attempts=3,
        retry_delay_seconds=0,
        on_job_terminal=lambda _fingerprint: None,
    )
    worker._process_job(job_id)

    conn = connect(path)
    try:
        result = service.snapshot(
            conn, job_id, fingerprint="key-fingerprint"
        )
    finally:
        conn.close()
    assert calls == 3
    assert result["state"] == "completed"
    assert result["entries"][0]["resolution_state"] == "failed"
    assert result["entries"][0]["stats_state"] == "failed"


def test_lookup_worker_serves_stale_stats_when_refresh_fails(tmp_path) -> None:
    path = tmp_path / "lookup-stale.sqlite3"
    job_id, data = _create_job(path, request_id="worker-stale-01")
    conn = connect(path)
    Store(conn).save(data, when="2020-01-01 00:00:00")
    conn.close()

    worker = LookupWorker(
        db_path=str(path),
        resolve=lambda _nickname: UserSearchResult(
            data.user.userid, data.user.nickname
        ),
        fetch=lambda _userid: (_ for _ in ()).throw(
            RuntimeError("upstream unavailable")
        ),
        max_attempts=2,
        retry_delay_seconds=0,
        on_job_terminal=lambda _fingerprint: None,
    )
    worker._process_job(job_id)

    conn = connect(path)
    try:
        entry = service.snapshot(
            conn, job_id, fingerprint="key-fingerprint"
        )["entries"][0]
    finally:
        conn.close()
    assert entry["stats_state"] == "ready"
    assert entry["refresh_state"] == "refresh_failed"
    assert entry["battles"] == 125
    assert entry["data_age"] == "2020-01-01 00:00:00"


def test_lookup_job_ttl_cleanup_removes_input_rows(tmp_path) -> None:
    path = tmp_path / "lookup-expiry.sqlite3"
    job_id, _data = _create_job(path, request_id="worker-expiry-01")
    conn = connect(path)
    conn.execute(
        "UPDATE lookup_job SET expires_at = ? WHERE id = ?",
        (
            datetime(2000, 1, 1, tzinfo=timezone.utc).strftime(TIME_FMT),
            job_id,
        ),
    )
    assert service.cleanup_expired_jobs(conn) == ["key-fingerprint"]
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM lookup_entry WHERE job_id = ?", (job_id,)
        ).fetchone()[0]
        == 0
    )
    conn.close()


def test_lookup_job_ttl_cleanup_has_one_release_owner_under_concurrency(
    tmp_path,
) -> None:
    path = tmp_path / "lookup-expiry-concurrent.sqlite3"
    expired_id, data = _create_job(
        path, request_id="worker-expiry-concurrent-01"
    )
    conn = connect(path)
    active_id, created = service.create_job(
        conn,
        fingerprint="key-fingerprint",
        client_request_id="worker-expiry-concurrent-02",
        scope="tank_realistic",
        entries=[{"entry_id": "row-0", "nickname": data.user.nickname}],
        ttl_seconds=3600,
    )
    assert created
    conn.execute(
        "UPDATE lookup_job SET expires_at = ? WHERE id = ?",
        (
            datetime(2000, 1, 1, tzinfo=timezone.utc).strftime(TIME_FMT),
            expired_id,
        ),
    )
    conn.close()

    start = threading.Barrier(2)
    results: list[list[str]] = []

    def clean() -> None:
        worker_conn = connect(path)
        try:
            start.wait(timeout=5)
            results.append(service.cleanup_expired_jobs(worker_conn))
        finally:
            worker_conn.close()

    threads = [threading.Thread(target=clean) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads)
    assert sorted(len(result) for result in results) == [0, 1]
    assert [item for result in results for item in result] == [
        "key-fingerprint"
    ]
    conn = connect(path)
    try:
        assert service.active_job_counts(conn) == {"key-fingerprint": 1}
        assert conn.execute(
            "SELECT COUNT(*) FROM lookup_job WHERE id = ?", (active_id,)
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_expiring_completed_job_does_not_release_another_active_job(
    tmp_path,
) -> None:
    path = tmp_path / "lookup-expiry-completed.sqlite3"
    completed_id, data = _create_job(
        path, request_id="worker-expiry-completed-01"
    )
    conn = connect(path)
    active_id, created = service.create_job(
        conn,
        fingerprint="key-fingerprint",
        client_request_id="worker-expiry-completed-02",
        scope="tank_realistic",
        entries=[{"entry_id": "row-0", "nickname": data.user.nickname}],
        ttl_seconds=3600,
    )
    assert created
    conn.execute(
        """UPDATE lookup_job
           SET state = 'completed', completed_at = ?, expires_at = ?
           WHERE id = ?""",
        (
            datetime.now(timezone.utc).strftime(TIME_FMT),
            datetime(2000, 1, 1, tzinfo=timezone.utc).strftime(TIME_FMT),
            completed_id,
        ),
    )

    assert service.cleanup_expired_jobs(conn) == []
    assert service.active_job_counts(conn) == {"key-fingerprint": 1}
    assert conn.execute(
        "SELECT COUNT(*) FROM lookup_job WHERE id = ?", (active_id,)
    ).fetchone()[0] == 1
    conn.close()


def _make_terminal_entry(path: Path, job_id: str) -> None:
    conn = connect(path)
    conn.execute(
        """UPDATE lookup_entry
           SET resolution_state = 'not_found',
               stats_state = 'not_found',
               refresh_state = 'not_found'
           WHERE job_id = ?""",
        (job_id,),
    )
    conn.close()


def test_completion_and_delete_have_one_release_owner(tmp_path) -> None:
    path = tmp_path / "lookup-complete-delete-race.sqlite3"
    job_id, _data = _create_job(
        path, request_id="worker-complete-delete-race"
    )
    _make_terminal_entry(path, job_id)
    start = threading.Barrier(2)
    claims: list[bool] = []

    def complete() -> None:
        worker_conn = connect(path)
        try:
            start.wait(timeout=5)
            try:
                _state, newly_complete = service.update_job_state(
                    worker_conn, job_id
                )
            except service.LookupJobNotFound:
                newly_complete = False
            claims.append(newly_complete)
        finally:
            worker_conn.close()

    def delete() -> None:
        request_conn = connect(path)
        try:
            start.wait(timeout=5)
            request_conn.execute("BEGIN IMMEDIATE")
            try:
                row = service._job_row(
                    request_conn, job_id, fingerprint="key-fingerprint"
                )
                was_active = row["state"] != "completed"
                request_conn.execute(
                    "DELETE FROM lookup_job WHERE id = ?", (job_id,)
                )
                request_conn.execute("COMMIT")
            except service.LookupJobNotFound:
                request_conn.execute("ROLLBACK")
                was_active = False
            claims.append(was_active)
        finally:
            request_conn.close()

    threads = [
        threading.Thread(target=complete),
        threading.Thread(target=delete),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads)
    assert sum(claims) == 1


def test_completion_and_expiry_have_one_release_owner(tmp_path) -> None:
    path = tmp_path / "lookup-complete-expiry-race.sqlite3"
    job_id, _data = _create_job(
        path, request_id="worker-complete-expiry-race"
    )
    _make_terminal_entry(path, job_id)
    conn = connect(path)
    conn.execute(
        "UPDATE lookup_job SET expires_at = ? WHERE id = ?",
        (
            datetime(2000, 1, 1, tzinfo=timezone.utc).strftime(TIME_FMT),
            job_id,
        ),
    )
    conn.close()
    start = threading.Barrier(2)
    claims: list[bool] = []

    def complete() -> None:
        worker_conn = connect(path)
        try:
            start.wait(timeout=5)
            try:
                _state, newly_complete = service.update_job_state(
                    worker_conn, job_id
                )
            except service.LookupJobNotFound:
                newly_complete = False
            claims.append(newly_complete)
        finally:
            worker_conn.close()

    def expire() -> None:
        cleanup_conn = connect(path)
        try:
            start.wait(timeout=5)
            claims.append(bool(service.cleanup_expired_jobs(cleanup_conn)))
        finally:
            cleanup_conn.close()

    threads = [
        threading.Thread(target=complete),
        threading.Thread(target=expire),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads)
    assert sum(claims) == 1


def test_lookup_worker_deduplicates_repeated_nickname_and_user_fetch(
    tmp_path,
) -> None:
    path = tmp_path / "lookup-deduplicate.sqlite3"
    data = sample_stats()
    conn = connect(path)
    init_schema(conn)
    job_id, _created = service.create_job(
        conn,
        fingerprint="key-fingerprint",
        client_request_id="worker-deduplicate",
        scope="tank_realistic",
        entries=[
            {"entry_id": "row-0", "nickname": data.user.nickname},
            {"entry_id": "row-1", "nickname": data.user.nickname},
        ],
        ttl_seconds=3600,
    )
    conn.close()
    resolve_calls = 0
    fetch_calls = 0

    def resolve(_nickname: str):
        nonlocal resolve_calls
        resolve_calls += 1
        return UserSearchResult(data.user.userid, data.user.nickname)

    def fetch(_userid: int):
        nonlocal fetch_calls
        fetch_calls += 1
        return data

    worker = LookupWorker(
        db_path=str(path),
        resolve=resolve,
        fetch=fetch,
        retry_delay_seconds=0,
        on_job_terminal=lambda _fingerprint: None,
    )
    worker._process_job(job_id)

    conn = connect(path)
    try:
        result = service.snapshot(
            conn, job_id, fingerprint="key-fingerprint"
        )
    finally:
        conn.close()
    assert resolve_calls == 1
    assert fetch_calls == 1
    assert result["state"] == "completed"
    assert [entry["stats_state"] for entry in result["entries"]] == [
        "ready",
        "ready",
    ]


def test_deleting_inflight_job_does_not_stop_the_next_job(tmp_path) -> None:
    path = tmp_path / "lookup-delete-inflight.sqlite3"
    data = sample_stats()
    conn = connect(path)
    init_schema(conn)
    first_id, _ = service.create_job(
        conn,
        fingerprint="key-fingerprint",
        client_request_id="delete-inflight-01",
        scope="tank_realistic",
        entries=[{"entry_id": "row-0", "nickname": "DeleteMe"}],
        ttl_seconds=3600,
    )
    second_id, _ = service.create_job(
        conn,
        fingerprint="key-fingerprint",
        client_request_id="delete-inflight-02",
        scope="tank_realistic",
        entries=[{"entry_id": "row-0", "nickname": data.user.nickname}],
        ttl_seconds=3600,
    )
    conn.close()
    entered = threading.Event()
    resume = threading.Event()

    def resolve(nickname: str):
        if nickname == "DeleteMe":
            entered.set()
            assert resume.wait(timeout=5)
            return None
        return UserSearchResult(data.user.userid, data.user.nickname)

    worker = LookupWorker(
        db_path=str(path),
        resolve=resolve,
        fetch=lambda _userid: data,
        retry_delay_seconds=0,
        on_job_terminal=lambda _fingerprint: None,
    )
    worker.start()
    try:
        assert entered.wait(timeout=5)
        conn = connect(path)
        service.delete_job(
            conn, job_id=first_id, fingerprint="key-fingerprint"
        )
        conn.close()
        resume.set()
        assert worker.wait_idle(timeout=10)
        assert worker._thread.is_alive()
    finally:
        resume.set()
        worker.stop()

    conn = connect(path)
    try:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM lookup_job WHERE id = ?", (first_id,)
            ).fetchone()[0]
            == 0
        )
        second = service.snapshot(
            conn, second_id, fingerprint="key-fingerprint"
        )
    finally:
        conn.close()
    assert second["state"] == "completed"
    assert second["entries"][0]["stats_state"] == "ready"


def test_lookup_worker_round_robins_large_jobs_between_entries(tmp_path) -> None:
    path = tmp_path / "lookup-fairness.sqlite3"
    data = sample_stats()
    conn = connect(path)
    init_schema(conn)
    first_id, _ = service.create_job(
        conn,
        fingerprint="first-key",
        client_request_id="fairness-first",
        scope="tank_realistic",
        entries=[
            {"entry_id": "first-0", "nickname": "FirstOne"},
            {"entry_id": "first-1", "nickname": "FirstTwo"},
        ],
        ttl_seconds=3600,
    )
    second_id, _ = service.create_job(
        conn,
        fingerprint="second-key",
        client_request_id="fairness-second",
        scope="tank_realistic",
        entries=[
            {"entry_id": "second-0", "nickname": "SecondOne"},
            {"entry_id": "second-1", "nickname": "SecondTwo"},
        ],
        ttl_seconds=3600,
    )
    conn.execute(
        "UPDATE lookup_job SET created_at = ? WHERE id = ?",
        ("2026-08-07 00:00:00", first_id),
    )
    conn.execute(
        "UPDATE lookup_job SET created_at = ? WHERE id = ?",
        ("2026-08-07 00:00:01", second_id),
    )
    conn.close()

    resolved: list[str] = []

    def resolve(nickname: str):
        resolved.append(nickname)
        return UserSearchResult(data.user.userid, nickname)

    worker = LookupWorker(
        db_path=str(path),
        resolve=resolve,
        fetch=lambda _userid: data,
        retry_delay_seconds=0,
        on_job_terminal=lambda _fingerprint: None,
    )
    worker.start()
    try:
        assert worker.wait_idle(timeout=10)
    finally:
        worker.stop()

    # One batch cannot resolve all 64 possible rows before the next client's
    # first row gets a turn.
    assert resolved[:2] == ["FirstOne", "SecondOne"]
    conn = connect(path)
    try:
        assert service.snapshot(
            conn, first_id, fingerprint="first-key"
        )["state"] == "completed"
        assert service.snapshot(
            conn, second_id, fingerprint="second-key"
        )["state"] == "completed"
    finally:
        conn.close()


def test_default_lookup_client_has_one_bounded_upstream_attempt(
    monkeypatch,
) -> None:
    captured: dict[str, object] = {}

    class FakeCharClient:
        def __init__(self, pool, *, timeout, host_retries):
            captured.update(
                pool=pool,
                timeout=timeout,
                host_retries=host_retries,
            )

    lookup_pool = object()
    from app.accounts import pool as pool_module
    from app.web import site as site_module

    pool_module.reset_shared_pool()
    monkeypatch.setattr(site_module, "_client", None)
    monkeypatch.setattr(
        "app.accounts.pool.load_accounts",
        lambda _path: ["lookup-account"],
    )
    monkeypatch.setattr(
        "app.accounts.pool.AccountPool",
        lambda accounts: lookup_pool
        if accounts == ["lookup-account"]
        else None,
    )
    monkeypatch.setattr("app.gaijin.client.CharClient", FakeCharClient)
    monkeypatch.delenv("WT_LOOKUP_UPSTREAM_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setattr(worker_module, "_lookup_client", None)

    assert worker_module._get_lookup_client() is not None
    assert captured == {
        "pool": lookup_pool,
        "timeout": 10.0,
        "host_retries": 1,
    }
    pool_module.reset_shared_pool()
    worker = LookupWorker(
        db_path="unused.sqlite3",
        resolve=lambda _nickname: None,
        fetch=lambda _userid: sample_stats(),
    )
    assert worker.max_attempts == 1


def test_lookup_client_shares_process_account_pool_with_site(monkeypatch) -> None:
    from app.accounts import pool as pool_module
    from app.web import site as site_module

    created_pools: list[object] = []

    class FakeCharClient:
        def __init__(self, pool, **_kwargs):
            self.pool = pool

    def make_pool(accounts):
        instance = object()
        created_pools.append(instance)
        return instance

    pool_module.reset_shared_pool()
    monkeypatch.setattr(site_module, "_client", None)
    monkeypatch.setattr(worker_module, "_lookup_client", None)
    monkeypatch.setattr("app.accounts.pool.load_accounts", lambda _path: ["acc"])
    monkeypatch.setattr("app.accounts.pool.AccountPool", make_pool)
    monkeypatch.setattr("app.gaijin.client.CharClient", FakeCharClient)
    try:
        site_client = site_module.get_client()
        lookup_client = worker_module._get_lookup_client()
        assert len(created_pools) == 1
        assert site_client.pool is lookup_client.pool
    finally:
        pool_module.reset_shared_pool()

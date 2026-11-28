"""Generated FAT BLK responses for tests. All players and statistics are fictional."""

from collections import deque
from struct import pack

from app.decode.charblk import Block, parse
from app.ingest.extract import Extracted, extract


def _uleb(number: int) -> bytes:
    result = bytearray()
    while number >= 128:
        result.append((number & 127) | 128)
        number >>= 7
    result.append(number)
    return bytes(result)


def _encode(root: Block) -> bytes:
    names: dict[str, int] = {}
    fields = bytearray()
    payload = bytearray()
    table = bytearray()
    queue = deque([root])
    seen = 0

    def name_id(name: str) -> int:
        return names.setdefault(name, len(names))

    while queue:
        block = queue.popleft()
        seen += 1
        table.extend(_uleb(name_id(block.name) + 1 if block.name else 0))
        table.extend(_uleb(len(block.fields)))
        table.extend(_uleb(len(block.children)))
        if block.children:
            table.extend(_uleb(seen + len(queue)))
            queue.extend(block.children)
        for key, value in block.fields.items():
            fields.extend(name_id(key).to_bytes(3, "little"))
            if isinstance(value, str):
                fields.extend(pack("<BI", 1, len(payload)))
                payload.extend(value.encode("utf-8") + b"\0")
            else:
                fields.extend(pack("<Bi", 2, value))

    name_blob = b"".join(name.encode("ascii") + b"\0" for name in names)
    header = _uleb(seen) + _uleb(len(fields) // 8) + _uleb(len(payload))
    name_header = _uleb(len(names)) + _uleb(len(name_blob))
    return b"\x01" + name_header + name_blob + header + payload + fields + table


def sample_response(pilot: str = "alpha") -> bytes:
    userid, nickname = {
        "alpha": ("10000001", "ExamplePilotAlpha"),
        "bravo": ("10000002", "ExamplePilotBravo"),
        "charlie": ("10000003", "ExamplePilotCharlie"),
    }[pilot]
    countries = ["country_usa", "country_germany", "country_ussr", "country_britain"]
    modes = ["arcade", "historical", "simulation"]
    vehicles = ["il_demo", *(f"demo_tank_{i:02d}" for i in range(8))]
    modifications = {unit: i % 3 for i, unit in enumerate(vehicles)}
    stats = {
        "flyouts": 42, "deaths": 21, "victories": 20, "defeats": 15,
        "air_kills": 4, "ground_kills": 32, "naval_kills": 0,
    }
    metrics = {
        "each_player_session": 125, "each_player_victories": 75,
        "ground_spawn": 200, "ground_kills_player": 240,
        "ground_death": 150, "score": 150000,
    }
    total = Block("value_total", children=[
        Block(name, {"value_total": value}) for name, value in metrics.items()
    ])
    root = Block(None, {
        "userid": userid, "nick": nickname, "registerDay": 1577836800,
        "clanId": "101", "clanTag": "DEMO", "clanName": "Example Squadron",
    }, [
        Block("era", children=[Block(country) for country in countries]),
        Block("single_played", children=[
            Block(mode, {"missionsComplete": 2500, "victories": 1350, "il_demo": 5})
            for mode in ("arcade", "realistic", "hardcore")
        ]),
        Block("unitsPerCountry", children=[Block("country_usa", {
            "numUnits": 9, "numEliteUnits": 3,
        })]),
        Block("aircrafts", children=[Block("country_usa", modifications)]),
        Block("userstat", children=[
            Block(mode, children=[Block("total", children=[
                Block(unit, stats) for unit in vehicles
            ])]) for mode in modes
        ]),
        Block("leaderboard", children=[
            Block("tank_realistic", children=[total]),
            Block("tank_simulation", children=[
                Block("value_total", children=[Block("each_player_session", {"value_total": 0})]),
            ]),
        ]),
    ])
    return _encode(root)


def sample_stats(pilot: str = "alpha") -> Extracted:
    return extract(parse(sample_response(pilot)))

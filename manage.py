"""项目管理命令。

    python manage.py init-db
    python manage.py import-sample samples/12345678.bin
    python manage.py fetch 12345678
    python manage.py refresh            # 手动跑一轮过期刷新
    python manage.py stats
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

from app.db import DEFAULT_TTL_HOURS, connect, freshness, init_schema  # noqa: E402
from app.decode.charblk import parse  # noqa: E402
from app.ingest.extract import extract  # noqa: E402
from app.ingest.store import Store  # noqa: E402


def cmd_init_db(args) -> int:
    conn = connect(args.db)
    init_schema(conn)
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    conn.close()
    print(f"已建表 {len(tables)} 张: {', '.join(tables)}")
    return 0


def cmd_import_sample(args) -> int:
    conn = connect(args.db)
    init_schema(conn)
    try:
        total = 0
        for path in args.paths:
            data = extract(parse(Path(path).read_bytes()))
            written = Store(conn).save(data, when=args.when)
            print(f"{Path(path).name}: {data.user.nickname} "
                  f"(id={data.user.userid}) 战绩 {written['unit_stat']} 条 / "
                  f"改装 {written['modification']} 条")
            total += written["unit_stat"]
        print(f"合计写入 {total} 条逐车战绩")
    finally:
        conn.close()
    return 0


def cmd_fetch(args) -> int:
    from app.web.site import get_client
    conn = connect(args.db)
    init_schema(conn)
    try:
        client = get_client()
        for userid in args.userids:
            state = freshness(conn, userid)
            if not state["stale"] and not args.force:
                print(f"{userid}: 跳过 —— {state['reason']}")
                continue
            data = extract(client.fetch_userstat(userid))
            written = Store(conn).save(data)
            print(f"{userid}: {data.user.nickname} 写入 {written['unit_stat']} 条")
    finally:
        conn.close()
    return 0


def cmd_refresh(args) -> int:
    from app.scheduler import refresh_round
    print(refresh_round(limit=args.limit))
    return 0


def cmd_apply_catalog(args) -> int:
    from pathlib import Path as _P

    from app.catalog import apply, load_catalog
    conn = connect(args.db)
    init_schema(conn)
    try:
        catalog = load_catalog(_P(args.catalog) if args.catalog else None)
        result = apply(conn, catalog)
        print(f"载具 {result['units']} 个 → 更新 {result['updated']}，"
              f"未命中 {result['missing']}")
        print(f"国籍中文名 {result['countries']} 个，补齐国籍 {result['country_backfilled']} 辆")
        print("\n分类分布：")
        for row in conn.execute(
            """SELECT COALESCE(vehicle_type_zh,'未分类') AS t, COUNT(*) AS n
               FROM unit GROUP BY t ORDER BY n DESC"""
        ):
            print(f"  {row['t']:<8} {row['n']}")
    finally:
        conn.close()
    return 0


def cmd_stats(args) -> int:
    conn = connect(args.db)
    init_schema(conn)
    try:
        players = conn.execute(
            "SELECT COUNT(*) FROM user WHERE datetime IS NOT NULL").fetchone()[0]
        rows = conn.execute("SELECT COUNT(*) FROM unit_stat").fetchone()[0]
        units = conn.execute("SELECT COUNT(*) FROM unit").fetchone()[0]
        size = Path(args.db or "data/wt.sqlite3")
        print(f"玩家 {players} · 逐车战绩 {rows:,} 行 · 载具 {units} 种 · "
              f"TTL {DEFAULT_TTL_HOURS} 小时")
        if size.exists():
            print(f"数据库文件 {size} = {size.stat().st_size / 1024 / 1024:.2f} MB")
        print("\n收录的玩家：")
        for row in conn.execute(
            """SELECT u.id, u.nickname, u.datetime,
                      (SELECT COUNT(*) FROM unit_stat s WHERE s.user_id = u.id) AS n
               FROM user u WHERE u.datetime IS NOT NULL ORDER BY n DESC"""
        ):
            print(f"  {row['id']:<12} {row['nickname'] or '?':<20} "
                  f"{row['n']:>6} 行  更新于 {row['datetime']}")
    finally:
        conn.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="wt-insights 管理命令")
    ap.add_argument("--db", default=None, help="SQLite 路径，默认 data/wt.sqlite3")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init-db").set_defaults(func=cmd_init_db)

    p = sub.add_parser("import-sample", help="把抓好的原始响应导入数据库")
    p.add_argument("paths", nargs="+")
    p.add_argument("--when", default=None, help="覆盖快照时间，如 '2026-08-01 00:00:00'")
    p.set_defaults(func=cmd_import_sample)

    p = sub.add_parser("fetch", help="从 Gaijin 抓取并入库")
    p.add_argument("userids", nargs="+", type=int)
    p.add_argument("--force", action="store_true", help="忽略 TTL 强制重抓")
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("refresh", help="跑一轮过期玩家刷新")
    p.add_argument("--limit", type=int, default=40)
    p.set_defaults(func=cmd_refresh)

    p = sub.add_parser("apply-catalog", help="把载具中文名/国籍/兵种写进数据库")
    p.add_argument("--catalog", default=None, help="vehicles.json 路径")
    p.set_defaults(func=cmd_apply_catalog)

    sub.add_parser("stats").set_defaults(func=cmd_stats)

    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

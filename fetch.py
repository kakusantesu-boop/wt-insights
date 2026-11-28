"""端到端抓取：号池 → char 服务器 → 解码 → 逐车战绩表。

用法：
    python fetch.py 12345678
    python fetch.py 12345678 --save samples/foo.bin
    python fetch.py 12345678 --top 30
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

# Windows 控制台默认 GBK，玩家昵称/中队名常含它编不出的字符
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

from app.accounts.pool import AccountPool, load_accounts  # noqa: E402
from app.decode.charblk import Block  # noqa: E402
from app.gaijin.client import CharClient  # noqa: E402

STAT_FIELDS = (
    "flyouts", "victories", "defeats", "deaths",
    "air_kills", "ground_kills", "naval_kills",
    "wp_total", "online_exp_total", "was_in_session",
)


def vehicle_rows(root: Block) -> list[dict]:
    """把块树里所有带 flyouts 的块摊平成逐车记录。"""
    rows = []
    for blk in root.walk():
        if "flyouts" not in blk.fields or not blk.name:
            continue
        row = {"unit": blk.name}
        for key in STAT_FIELDS:
            value = blk.fields.get(key, 0)
            row[key] = value if isinstance(value, (int, float)) else 0
        row["kills"] = row["air_kills"] + row["ground_kills"] + row["naval_kills"]
        rows.append(row)
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description="抓取战雷玩家逐车战绩")
    ap.add_argument("userid", help="Gaijin userid")
    ap.add_argument("--accounts", default="accounts.yaml")
    ap.add_argument("--save", help="把原始响应存到这个路径")
    ap.add_argument("--top", type=int, default=20, help="按出击数展示前 N 辆")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )

    pool = AccountPool(load_accounts(args.accounts))
    print(f"号池装载 {len(pool.accounts)} 个账号: "
          f"{', '.join(a.label for a in pool.accounts)}")

    client = CharClient(pool)
    raw = client.fetch_userstat_raw(args.userid)
    print(f"响应 {len(raw)} 字节")

    if args.save:
        Path(args.save).parent.mkdir(parents=True, exist_ok=True)
        Path(args.save).write_bytes(raw)
        print(f"原始响应已存 {args.save}")

    from app.decode.charblk import parse
    root = parse(raw)

    print(f"\n玩家: {root.fields.get('nick')}  "
          f"userid: {root.fields.get('userid')}  "
          f"中队: {root.fields.get('clanTag') or '无'}")

    rows = vehicle_rows(root)
    print(f"逐车记录 {len(rows)} 条\n")

    rows.sort(key=lambda r: r["flyouts"], reverse=True)
    print(f"{'载具':<32}{'出击':>6}{'胜':>6}{'负':>6}{'死':>6}{'击杀':>7}{'银狮':>10}")
    print("-" * 73)
    for row in rows[: args.top]:
        print(f"{row['unit']:<32}{row['flyouts']:>6}{row['victories']:>6}"
              f"{row['defeats']:>6}{row['deaths']:>6}{row['kills']:>7}"
              f"{row['wp_total']:>10}")

    total_sorties = sum(r["flyouts"] for r in rows)
    total_kills = sum(r["kills"] for r in rows)
    print("-" * 73)
    print(f"{'合计':<32}{total_sorties:>6}{'':>6}{'':>6}{'':>6}{total_kills:>7}")

    print("\n号池状态:")
    for st in pool.status():
        print(f"  {st['label']:<10} token 剩余 {st['token_seconds_left']:>7.0f}s  "
              f"失败 {st['failures']}  隔离 {'是' if st['quarantined'] else '否'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

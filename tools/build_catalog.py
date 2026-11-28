"""构建载具目录：内部名 → 中英文及俄文名称 / 国籍 / 兵种。

数据源（都是公开的 datamine，不爬 wiki —— wiki 要解析网页且没有内部名映射）：

  units.csv     gszabi99/War-Thunder-Datamine 的官方本地化文件。
                ID 形如 `<内部名>_shop` / `_0` / `_1`：
                  _shop  简短显示名，适合表格
                  _0     全称，适合悬浮提示
  unittags.json 每个载具的 type（tank/aircraft/ship/helicopter）、
                tags.country_*（国籍）、tags.type_*（细分兵种）。

输出 data/vehicles.json。每个部署单独生成，运行时可直接读取本地文件。

    python tools/build_catalog.py --download     # 下载源文件并构建
    python tools/build_catalog.py                # 用已下载的源文件构建
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "data" / "_datamine"
OUT = ROOT / "data" / "vehicles.json"

UNITS_CSV_URL = ("https://raw.githubusercontent.com/gszabi99/War-Thunder-Datamine/"
                 "master/lang.vromfs.bin_u/lang/units.csv")
# 三份数据源全部取自 gszabi99 的 datamine —— 它每个游戏版本都更新。
# 曾经 tags/BR 取自 djandDK/thunderinsights 的快照（最后更新 2026-04），
# 结果是新载具（战利品 M1、豹 2A4NL 等）有中文名却没有国籍和 BR。
UNITTAGS_URL = ("https://raw.githubusercontent.com/gszabi99/War-Thunder-Datamine/"
                "master/char.vromfs.bin_u/config/unittags.blkx")
WPCOST_URL = ("https://raw.githubusercontent.com/gszabi99/War-Thunder-Datamine/"
              "master/char.vromfs.bin_u/config/wpcost.blkx")

#: economicRank 是 0 起的整数，每 +1 等于 BR +1/3。
#: 验证：f4u-4b erRB=14 → 5.7（实际 5.7）；海伦娜 erRB=16 → 6.3（实际 6.3）。
BR_STEP = 1.0 / 3.0

#: 三个模式各有独立 BR，字段名对应 queries.MODES
ECONOMIC_RANK_FIELDS = {
    "arcade": "economicRankArcade",
    "historical": "economicRankHistorical",
    "simulation": "economicRankSimulation",
}


def economic_rank_to_br(rank) -> float | None:
    if not isinstance(rank, (int, float)):
        return None
    return round(1.0 + rank * BR_STEP, 1)

#: Gaijin 在中文名里插零宽空格控制换行，展示前必须清掉
ZERO_WIDTH = re.compile(r"[​‌‍﻿]")

COUNTRY_ZH = {
    # 十个主科技树
    "country_usa": "美国", "country_germany": "德国", "country_ussr": "苏联",
    "country_britain": "英国", "country_japan": "日本", "country_china": "中国",
    "country_italy": "意大利", "country_france": "法国", "country_sweden": "瑞典",
    "country_israel": "以色列",
    # 子国家：载具挂在别国科技树下，但标签是自己的国名。
    # 少了这些映射，新版本加入的载具（如荷兰的豹 2A4NL）会显示成"缺国籍"。
    "country_finland": "芬兰", "country_hungary": "匈牙利",
    "country_australia": "澳大利亚", "country_south_africa": "南非",
    "country_thailand": "泰国", "country_netherlands": "荷兰",
    "country_belgium": "比利时", "country_switzerland": "瑞士",
    "country_indonesia": "印尼", "country_malaysia": "马来西亚",
}

#: 子国家归属哪棵主科技树。热力图按科技树分列，不能按国籍分
#: —— 否则荷兰的豹 2 会单独占一列而不是落在法系里。
#: 归属由 datamine 里的内部名前缀实测得出，不是凭印象：
#: finland→sw(24) hungary→it(18) australia→uk(11) south_africa→uk(19)
#: thailand→jp(5) netherlands→fr(5) belgium→fr(3) indonesia→jp(1)
TREE_OF = {
    "country_finland": "country_sweden",
    "country_hungary": "country_italy",
    "country_australia": "country_britain",
    "country_south_africa": "country_britain",
    "country_malaysia": "country_britain",
    "country_thailand": "country_japan",
    "country_indonesia": "country_japan",
    "country_netherlands": "country_france",
    "country_belgium": "country_france",
    "country_switzerland": "country_germany",
}

TYPE_ZH = {"tank": "地面", "aircraft": "空中", "ship": "海军",
           "helicopter": "直升机", "boat": "海军"}

CLASS_ZH = {
    # 地面
    "type_light_tank": "轻型坦克", "type_medium_tank": "中型坦克",
    "type_heavy_tank": "重型坦克", "type_tank_destroyer": "坦克歼击车",
    "type_spaa": "防空车辆",
    # 空中
    "type_fighter": "战斗机", "type_assault": "攻击机", "type_bomber": "轰炸机",
    "type_strike_fighter": "多用途战机", "type_naval_aircraft": "舰载机",
    "type_interceptor": "截击机", "type_frontline_bomber": "前线轰炸机",
    "type_long_range_bomber": "远程轰炸机", "type_util_helicopter": "通用直升机",
    "type_attack_helicopter": "攻击直升机",
    # 海军
    "type_destroyer": "驱逐舰", "type_light_cruiser": "轻巡洋舰",
    "type_heavy_cruiser": "重巡洋舰", "type_battleship": "战列舰",
    "type_battlecruiser": "战列巡洋舰", "type_frigate": "护卫舰",
    "type_torpedo_boat": "鱼雷艇", "type_gun_boat": "炮艇",
    "type_torpedo_gun_boat": "鱼雷炮艇", "type_submarine_chaser": "猎潜艇",
    "type_armored_boat": "装甲艇", "type_barge": "驳船",
    "type_naval_ferry_barge": "运输驳船", "type_minelayer": "布雷舰",
    "type_boat": "快艇",
    # 其他
    "type_utility_helicopter": "通用直升机", "type_drone": "无人机",
    "type_human": "步兵",
}


def clean(text: str) -> str:
    return ZERO_WIDTH.sub("", text or "").strip()


def download(url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"下载 {url.rsplit('/', 1)[-1]} …", end="", flush=True)
    with urllib.request.urlopen(url, timeout=120) as resp, open(dest, "wb") as out:
        out.write(resp.read())
    print(f" {dest.stat().st_size / 1024 / 1024:.1f} MB")
    return dest


def load_names(path: Path) -> dict[str, dict]:
    """从本地化 CSV 抽出每个载具的显示名。"""
    names: dict[str, dict] = {}
    with open(path, encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle, delimiter=";")
        header = next(reader)
        col = {name.strip("<>").split("|")[0]: i for i, name in enumerate(header)}
        i_en, i_zh = col.get("English", 1), col.get("Chinese", 10)
        i_ru = col.get("Russian")

        for row in reader:
            if len(row) <= max(i_en, i_zh):
                continue
            ident = row[0]
            for suffix, key in (("_shop", "short"), ("_0", "full")):
                if ident.endswith(suffix):
                    unit = ident[: -len(suffix)]
                    entry = names.setdefault(unit, {})
                    entry[f"zh_{key}"] = clean(row[i_zh])
                    entry[f"en_{key}"] = clean(row[i_en])
                    if i_ru is not None and i_ru < len(row):
                        entry[f"ru_{key}"] = clean(row[i_ru])
                    break
    return names


def load_costs(path: Path) -> dict[str, dict]:
    """从 wpcost 抽 BR 和科技等级。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: dict[str, dict] = {}
    for unit, info in raw.items():
        if not isinstance(info, dict):
            continue
        entry = {"rank": info.get("rank")}
        for mode, field in ECONOMIC_RANK_FIELDS.items():
            raw = info.get(field)
            entry[f"br_{mode}"] = economic_rank_to_br(raw)
            # 同时留下整数原值：BR 分档按 economicRank//4 切，
            # 用浮点 BR 反推会有舍入误差（如 3.67 → 3.7 → 再乘 3 得 8.1）
            entry[f"er_{mode}"] = raw if isinstance(raw, int) else None
        out[unit] = entry
    return out


def load_tags(path: Path) -> dict[str, dict]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: dict[str, dict] = {}
    for unit, info in raw.items():
        if not isinstance(info, dict):
            continue
        tags = info.get("tags") or {}
        country = next((t for t in tags if t.startswith("country_")), None)
        classes = [t for t in tags if t.startswith("type_")]
        out[unit] = {
            "type": info.get("type"),
            "country": country,
            "classes": classes,
        }
    return out


def pick_class(classes: list[str]) -> str | None:
    """一个载具可能带多个 type_ 标签（如舰载机同时是 fighter）。
    取有中文译名的第一个，保证展示一致。"""
    for tag in classes:
        if tag in CLASS_ZH:
            return tag
    return classes[0] if classes else None


def build(names: dict, tags: dict, costs: dict) -> dict:
    catalog = {}
    for unit in sorted(set(names) | set(tags)):
        name = names.get(unit, {})
        tag = tags.get(unit, {})
        cost = costs.get(unit, {})
        cls = pick_class(tag.get("classes") or [])
        catalog[unit] = {
            "zh": name.get("zh_short") or name.get("zh_full"),
            "zh_full": name.get("zh_full"),
            "en": name.get("en_short") or name.get("en_full"),
            "ru": name.get("ru_short") or name.get("ru_full"),
            "country": tag.get("country"),
            "country_zh": COUNTRY_ZH.get(tag.get("country") or ""),
            # tree 是科技树归属，主国家等于自己，子国家指向所属主树
            "tree": TREE_OF.get(tag.get("country") or "", tag.get("country")),
            "type": tag.get("type"),
            "type_zh": TYPE_ZH.get(tag.get("type") or ""),
            "cls": cls,
            "cls_zh": CLASS_ZH.get(cls or ""),
            "rank": cost.get("rank"),
            "br_arcade": cost.get("br_arcade"),
            "br_historical": cost.get("br_historical"),
            "br_simulation": cost.get("br_simulation"),
            "er_arcade": cost.get("er_arcade"),
            "er_historical": cost.get("er_historical"),
            "er_simulation": cost.get("er_simulation"),
        }
    return catalog


def main() -> int:
    ap = argparse.ArgumentParser(description="构建载具中文名/分类目录")
    ap.add_argument("--download", action="store_true", help="重新下载源文件")
    args = ap.parse_args()

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    csv_path = CACHE / "units.csv"
    tags_path = CACHE / "unittags.blkx"
    cost_path = CACHE / "wpcost.blkx"
    if args.download or not csv_path.exists():
        download(UNITS_CSV_URL, csv_path)
    if args.download or not tags_path.exists():
        download(UNITTAGS_URL, tags_path)
    if args.download or not cost_path.exists():
        download(WPCOST_URL, cost_path)

    names = load_names(csv_path)
    tags = load_tags(tags_path)
    costs = load_costs(cost_path)
    catalog = build(names, tags, costs)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(catalog, ensure_ascii=False, separators=(",", ":")),
                   encoding="utf-8")

    with_zh = sum(1 for v in catalog.values() if v["zh"])
    with_country = sum(1 for v in catalog.values() if v["country_zh"])
    with_cls = sum(1 for v in catalog.values() if v["cls_zh"])
    with_br = sum(1 for v in catalog.values() if v["br_historical"])
    unmapped = sorted({v["cls"] for v in catalog.values()
                       if v["cls"] and not v["cls_zh"]})

    print(f"\n共 {len(catalog)} 个载具 → {OUT} "
          f"({OUT.stat().st_size / 1024:.0f} KB)")
    print(f"  有中文名   {with_zh:>5} ({100*with_zh/len(catalog):.1f}%)")
    print(f"  有国籍     {with_country:>5} ({100*with_country/len(catalog):.1f}%)")
    print(f"  有兵种译名 {with_cls:>5} ({100*with_cls/len(catalog):.1f}%)")
    print(f"  有 BR      {with_br:>5} ({100*with_br/len(catalog):.1f}%)")
    if unmapped:
        print(f"  未翻译的兵种标签（补进 CLASS_ZH 即可）: {unmapped[:20]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

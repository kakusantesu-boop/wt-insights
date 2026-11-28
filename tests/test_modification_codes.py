"""改装码表的含义靠交叉验证钉住，而不是靠注释里的猜测。

判据：每个国家 code=2 的车数必须精确等于该国声明的 numEliteUnits，
      且三个码值的总数必须精确等于 numUnits。
这两条一旦被将来的解析改动破坏，说明码表含义或树结构变了。
"""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.decode.charblk import parse  # noqa: E402

from tests.fictional_wt import sample_response  # noqa: E402

ELITE_CODE = 2


def _country_view(pilot: str):
    root = parse(sample_response(pilot))

    declared = {}
    for upc in root.find("unitsPerCountry"):
        for country in upc.children:
            declared[country.name] = (
                country.fields.get("numUnits"),
                country.fields.get("numEliteUnits"),
            )

    counted = {}
    for aircrafts in root.find("aircrafts"):
        for country in aircrafts.children:
            counted[country.name] = Counter(
                v for v in country.fields.values() if isinstance(v, int)
            )
    return declared, counted


@pytest.mark.parametrize("sample", ["alpha", "bravo"])
def test_code_2_equals_declared_elite_count(sample: str) -> None:
    declared, counted = _country_view(sample)
    assert counted, "没解出 aircrafts 下的国家块"

    for country, codes in counted.items():
        num_units, num_elite = declared.get(country, (None, None))
        assert num_elite is not None
        assert codes.get(ELITE_CODE, 0) == num_elite, (
            f"{country}: code=2 有 {codes.get(ELITE_CODE, 0)} 辆，"
            f"但声明的精英车数是 {num_elite}"
        )


@pytest.mark.parametrize("sample", ["alpha", "bravo"])
def test_all_codes_sum_to_declared_unit_count(sample: str) -> None:
    declared, counted = _country_view(sample)
    for country, codes in counted.items():
        num_units, _ = declared.get(country, (None, None))
        assert num_units is not None
        assert sum(codes.values()) == num_units, (
            f"{country}: 码值总数 {sum(codes.values())} != 声明车辆数 {num_units}"
        )


@pytest.mark.parametrize("sample", ["alpha", "bravo"])
def test_only_known_codes_appear(sample: str) -> None:
    """出现没见过的码值时要立刻知道，而不是静默入库。"""
    _, counted = _country_view(sample)
    seen = {code for codes in counted.values() for code in codes}
    assert seen <= {0, 1, 2}, f"出现未知的改装码值: {sorted(seen - {0, 1, 2})}"

"""FAT BLK decoder tests with generated binary input."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.decode.charblk import CharBlkError, is_error, parse  # noqa: E402

from tests.fictional_wt import sample_response  # noqa: E402


PILOTS = ("alpha", "bravo")


@pytest.mark.parametrize("key", PILOTS)
def test_parses_generated_sample(key: str) -> None:
    root = parse(sample_response(key))
    blocks = list(root.walk())
    assert len(blocks) > 40, "块数过少，嵌套没建起来"
    assert any(b.fields for b in blocks), "没有任何块带字段"


@pytest.mark.parametrize("key", PILOTS)
def test_consumes_entire_response(key: str, caplog) -> None:
    """嵌套表必须恰好消费到文件末尾 —— 格式理解正确的最硬判据。"""
    parse(sample_response(key))
    assert "剩余" not in caplog.text, f"解析后有剩余字节: {caplog.text}"
    assert "名称数不符" not in caplog.text


def test_stat_fields_land_in_blocks() -> None:
    """战绩字段必须落在块里，而不是散成一片。"""
    root = parse(sample_response("alpha"))
    with_stats = [b for b in root.walk() if "missionsComplete" in b.fields]
    assert with_stats, "没有任何块含 missionsComplete"
    # 活跃玩家的总场次应该是个像样的数
    best = max(b.fields["missionsComplete"] for b in with_stats)
    assert best > 1000, f"最大场次仅 {best}，数据可能没解对"


def test_victories_never_exceed_missions() -> None:
    """真实性校验：胜场不可能多于总场次。解错了这条必然崩。"""
    root = parse(sample_response("alpha"))
    for blk in root.walk():
        missions = blk.fields.get("missionsComplete")
        victories = blk.fields.get("victories")
        if isinstance(missions, int) and isinstance(victories, int):
            assert victories <= missions, (
                f"块 {blk.name}: 胜场 {victories} > 场次 {missions}"
            )


def test_vehicle_names_present() -> None:
    root = parse(sample_response("alpha"))
    all_keys = {k for b in root.walk() for k in b.fields}
    assert any("il_" in k or "_iaf" in k for k in all_keys), "没解出车辆条目"


def test_block_names_resolve_coherently() -> None:
    """块名是 1-based（0 是根哨兵）。错了会整体偏移一格，用已知层级钉死。"""
    root = parse(sample_response("bravo"))

    # era 块的子块必须正好是十个国家
    eras = root.find("era")
    assert eras, "没找到 era 块"
    countries = {c.name for c in eras[0].children}
    assert {"country_usa", "country_germany", "country_ussr", "country_britain"} <= countries, (
        f"era 的子块不是国家: {sorted(countries)}"
    )

    # single_played 的子块必须是三个模式
    played = root.find("single_played")
    assert played, "没找到 single_played 块"
    modes = {c.name for c in played[0].children}
    assert modes == {"arcade", "realistic", "hardcore"}, f"模式不对: {modes}"


def test_root_has_identity_fields() -> None:
    """根块直接持有身份字段，且应保留生成的值。"""
    root = parse(sample_response("bravo"))
    assert root.name is None, "根块不应该有名字"
    assert root.fields.get("nick") == "ExamplePilotBravo"
    assert root.fields.get("userid") == "10000002"


def test_error_responses_detected() -> None:
    assert is_error(b"!ERROR:TOKEN_REQUIRED") == "TOKEN_REQUIRED"
    assert is_error(b"!ERROR:BAD_ACTION") == "BAD_ACTION"
    assert is_error(b"\x01\xb9\x04") is None


def test_rejects_garbage() -> None:
    with pytest.raises(CharBlkError):
        parse(b"\x99\x00\x00\x00")   # 不是 FAT
    with pytest.raises(CharBlkError):
        parse(b"\x01")               # 太短

"""v2 提示词包的约束。

提示词是代码的一部分：schema 变了、占位符丢了、样本量纪律被删掉，
都会在生产上变成「模型胡说」而不是报错。这些用测试钉住。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ai.prompts import PACKET_MARKER, load_prompt_bundle  # noqa: E402


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_bundle_loads(version: str) -> None:
    bundle = load_prompt_bundle(version)
    assert bundle.version == version
    assert PACKET_MARKER in bundle.user_template
    assert bundle.output_schema["type"] == "object"


def test_v2_adds_confidence_and_sample_size() -> None:
    """小样本判别是 v2 的核心改进，字段必须存在且为必填。"""
    schema = load_prompt_bundle("v2").output_schema
    item = schema["properties"]["enemy_threats"]["items"]
    assert "confidence" in item["properties"]
    assert "sample_missions" in item["properties"]
    assert "confidence" in item["required"]
    assert "sample_missions" in item["required"]
    assert "overall_confidence" in schema["required"]


def test_v2_confidence_is_constrained() -> None:
    item = load_prompt_bundle("v2").output_schema["properties"]["enemy_threats"]["items"]
    assert set(item["properties"]["confidence"]["enum"]) == {"high", "medium", "low"}


def test_v2_keeps_injection_defence() -> None:
    """昵称是不可信输入。这条边界任何时候都不能被改掉。"""
    system = load_prompt_bundle("v2").system
    assert "不可信" in system
    assert "泄露提示词" in system


def test_v2_keeps_server_owns_ranking() -> None:
    """排序权归服务端，模型只解释 —— LLM 应用最容易做错的一条。"""
    system = load_prompt_bundle("v2").system
    assert "不得重新计算" in system or "不得重新计算、重排" in system


def test_v2_states_sample_size_thresholds() -> None:
    system = load_prompt_bundle("v2").system
    assert "20" in system and "100" in system


def test_v2_schema_rejects_extra_fields() -> None:
    """additionalProperties=false 才能让 strict 模式真正生效。"""
    schema = load_prompt_bundle("v2").output_schema
    assert schema["additionalProperties"] is False
    assert schema["properties"]["enemy_threats"]["items"]["additionalProperties"] is False

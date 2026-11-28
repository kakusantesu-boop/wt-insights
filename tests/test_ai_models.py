"""可选模型清单与白名单。

`is_allowed` 是安全边界：调用方能选模型，但不能选到 vertex 之外的渠道
。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ai import models  # noqa: E402


def test_only_vertex_models_allowed() -> None:
    assert models.is_allowed("vertex-gemini-3-flash-preview")
    assert models.is_allowed("vertex-channel-gemini-3.1-pro-preview")
    assert not models.is_allowed("gpt-4o")
    assert not models.is_allowed("gemini-2.5-flash")
    assert not models.is_allowed("")
    assert not models.is_allowed("claude-opus-4")


def test_resolve_falls_back_for_disallowed() -> None:
    assert models.resolve("gpt-4o") == models.DEFAULT_MODEL
    assert models.resolve(None) == models.DEFAULT_MODEL
    assert models.resolve("") == models.DEFAULT_MODEL


def test_resolve_keeps_allowed_choice() -> None:
    choice = "vertex-channel-gemini-3.5-flash"
    assert models.resolve(choice) == choice


def test_describe_strips_channel_decoration() -> None:
    assert models.describe("vertex-gemini-3-flash-preview") == "gemini-3-flash-preview"
    assert models.describe("vertex-channel-gemini-3.1-pro-preview") == "gemini-3.1-pro-preview"
    assert models.describe("something-else") == "something-else"


def test_available_models_without_config_returns_default() -> None:
    """没配 base_url / key 时不该抛异常，退回默认单项即可。"""
    assert models.available_models("", "") == [models.DEFAULT_MODEL]


def test_available_models_filters_and_sorts(monkeypatch) -> None:
    monkeypatch.setattr(models, "_cache", None)
    monkeypatch.setattr(models, "_fetch", lambda *a, **k: [
        "gpt-4o", "vertex-gemini-3.5-flash", "gemini-2.5-flash",
        "vertex-gemini-3-flash-preview",
    ])
    got = models.available_models("https://x/v1", "k", force=True)
    assert got == ["vertex-gemini-3-flash-preview", "vertex-gemini-3.5-flash"]


def test_fetch_failure_degrades_to_default(monkeypatch) -> None:
    """拉不到清单不该让整个功能不可用。"""
    monkeypatch.setattr(models, "_cache", None)
    def boom(*a, **k):
        raise TimeoutError("upstream down")
    monkeypatch.setattr(models, "_fetch", boom)
    assert models.available_models("https://x/v1", "k", force=True) == [models.DEFAULT_MODEL]


def test_model_prefix_env_allows_custom_or_wildcard(monkeypatch) -> None:
    monkeypatch.setattr(models, "_cache", None)
    monkeypatch.setattr(
        models,
        "_fetch",
        lambda *a, **k: ["gpt-4o", "deepseek-chat", "vertex-gemini-3-flash-preview"],
    )

    monkeypatch.setenv("WT_AI_MODEL_PREFIX", "*")
    assert models.is_allowed("gpt-4o")
    assert models.is_allowed("deepseek-chat")
    assert not models.is_allowed("   ")
    assert models.available_models("https://x/v1", "k") == [
        "deepseek-chat",
        "gpt-4o",
        "vertex-gemini-3-flash-preview",
    ]

    monkeypatch.setenv("WT_AI_MODEL_PREFIX", "deepseek")
    assert models.is_allowed("deepseek-chat")
    assert not models.is_allowed("gpt-4o")
    assert models.available_models("https://x/v1", "k") == ["deepseek-chat"]

"""可选模型清单。通过部署者配置的 OpenAI 兼容网关读取模型，保留 vertex 前缀。

清单在进程内缓存 30 分钟。网关不可用时使用部署者配置的默认模型。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.request

logger = logging.getLogger(__name__)

VERTEX_PREFIX = "vertex"
CACHE_TTL_SECONDS = 30 * 60

#: 默认模型。gemini-3-flash 在这个场景够用：输入是结构化 packet、
#: 输出是短 JSON，用 pro 只是更贵更慢。
DEFAULT_MODEL = os.environ.get("WT_AI_MODEL", "").strip() or "vertex-gemini-3-flash-preview"

_cache: tuple[float, list[str]] | None = None
_lock = threading.Lock()


def _fetch(base_url: str, api_key: str, timeout: int = 20) -> list[str]:
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/models",
        headers={"Authorization": f"Bearer {api_key}"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.load(response)
    return [item["id"] for item in payload.get("data", []) if item.get("id")]


def available_models(base_url: str = "", api_key: str = "",
                     force: bool = False) -> list[str]:
    """带 vertex 前缀的模型，按名称排序。取不到时回退到默认单项。"""
    global _cache

    base_url = base_url or os.environ.get("WT_AI_BASE_URL", "")
    api_key = api_key or os.environ.get("WT_AI_API_KEY", "")
    if not base_url or not api_key:
        return [DEFAULT_MODEL]

    with _lock:
        if not force and _cache and time.monotonic() - _cache[0] < CACHE_TTL_SECONDS:
            return _cache[1]

    try:
        ids = _fetch(base_url, api_key)
    except Exception as exc:  # noqa: BLE001
        # 取不到不该让功能整个不可用 —— 退回默认模型，下次再试
        logger.warning("拉取模型列表失败，回退到默认模型：%s", exc)
        return [DEFAULT_MODEL]

    models = sorted(m for m in ids if m.lower().startswith(VERTEX_PREFIX))
    if not models:
        logger.warning("new-api 没有 vertex 前缀的模型，回退到默认")
        models = [DEFAULT_MODEL]

    with _lock:
        _cache = (time.monotonic(), models)
    return models


def is_allowed(model: str) -> bool:
    """只允许 vertex 渠道，防止调用方传入任意模型名。"""
    return bool(model) and model.lower().startswith(VERTEX_PREFIX)


def resolve(requested: str | None) -> str:
    """把用户选择解析成最终模型名。非法或未指定时用默认值。"""
    if requested and is_allowed(requested):
        return requested
    if requested:
        logger.info("拒绝非 vertex 渠道的模型请求：%r", requested)
    return DEFAULT_MODEL


def describe(model: str) -> str:
    """给界面用的短标签：去掉 vertex 前缀和渠道修饰，只留模型本体。"""
    parts = model.split("-")
    # 形如 vertex-gemini-3-flash-preview → gemini-3-flash-preview
    for index, part in enumerate(parts):
        if part.startswith("gemini") or part.startswith("claude") or part.startswith("gpt"):
            return "-".join(parts[index:])
    return model

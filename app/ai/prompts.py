"""Load and render versioned match-summary prompts."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROMPTS_ROOT = Path(__file__).resolve().parent / "prompts" / "match_summary"
PACKET_MARKER = "{{MATCH_PACKET_JSON}}"


class PromptError(RuntimeError):
    """A versioned prompt bundle is absent or malformed."""


@dataclass(frozen=True)
class PromptBundle:
    version: str
    system: str
    user_template: str
    output_schema: dict[str, Any]


def load_prompt_bundle(version: str = "v1") -> PromptBundle:
    if not version or any(character not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for character in version):
        raise PromptError("invalid prompt version")
    directory = PROMPTS_ROOT / version
    try:
        system = (directory / "system.md").read_text(encoding="utf-8").strip()
        user = (directory / "user.md").read_text(encoding="utf-8").strip()
        schema = json.loads(
            (directory / "output.schema.json").read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError) as exc:
        raise PromptError(f"cannot load prompt bundle {version}") from exc
    if not system or user.count(PACKET_MARKER) != 1:
        raise PromptError(f"prompt bundle {version} has an invalid packet marker")
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise PromptError(f"prompt bundle {version} has an invalid output schema")
    return PromptBundle(version, system, user, schema)


def render_user_prompt(bundle: PromptBundle, packet: dict[str, Any]) -> str:
    compact_json = json.dumps(
        packet,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return bundle.user_template.replace(PACKET_MARKER, compact_json)

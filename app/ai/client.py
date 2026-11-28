"""OpenAI-compatible HTTP adapter for match summaries."""

from __future__ import annotations

import json
import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlparse

import requests

from .packet import build_match_packet
from .prompts import PromptBundle, load_prompt_bundle, render_user_prompt

APIStyle = Literal["responses", "chat_completions"]
#: 结构化输出的 schema 名。必须跟着提示词版本走 —— 写死成 _v1 时，
#: 切到 v2 的 schema 仍会用 v1 的名字上报，排查时对不上号。
SCHEMA_NAME_PREFIX = "wt_match_summary"


class AIClientError(RuntimeError):
    """Base class for safe-to-report AI adapter failures."""


class AIConfigurationError(AIClientError):
    pass


class AITransportError(AIClientError):
    pass


class AIHTTPError(AIClientError):
    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        super().__init__(f"AI provider returned HTTP {status_code}: {detail}")


class AIResponseError(AIClientError):
    pass


@dataclass(frozen=True)
class MatchSummaryConfig:
    """Explicit provider settings; no environment variables are read here."""

    base_url: str
    api_key: str
    model: str
    api_style: APIStyle = "responses"
    timeout_seconds: float = 30.0
    prompt_version: str = "v1"

    def __post_init__(self) -> None:
        if not isinstance(self.base_url, str):
            raise AIConfigurationError("base_url must be an absolute HTTP(S) URL")
        base_url = self.base_url.strip().rstrip("/")
        parsed = urlparse(base_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.query
            or parsed.fragment
        ):
            raise AIConfigurationError("base_url must be an absolute HTTP(S) URL")
        try:
            hostname = (parsed.hostname or "").casefold()
            parsed.port
        except ValueError as exc:
            raise AIConfigurationError(
                "base_url must be an absolute HTTP(S) URL"
            ) from exc
        if parsed.scheme == "http" and hostname not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            raise AIConfigurationError(
                "plain HTTP base_url is only allowed for loopback providers"
            )
        if not isinstance(self.api_key, str) or not self.api_key.strip():
            raise AIConfigurationError("api_key must be explicitly configured")
        if not isinstance(self.model, str) or not self.model.strip():
            raise AIConfigurationError("model must be explicitly configured")
        if self.api_style not in {"responses", "chat_completions"}:
            raise AIConfigurationError(
                "api_style must be 'responses' or 'chat_completions'"
            )
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or self.timeout_seconds <= 0
            or not math.isfinite(self.timeout_seconds)
        ):
            raise AIConfigurationError("timeout_seconds must be positive")
        object.__setattr__(self, "base_url", base_url)
        object.__setattr__(self, "api_key", self.api_key.strip())
        object.__setattr__(self, "model", self.model.strip())


def _schema_descriptor(bundle: PromptBundle) -> dict[str, Any]:
    return {
        "type": "json_schema",
        "name": f"{SCHEMA_NAME_PREFIX}_{bundle.version}",
        "strict": True,
        "schema": bundle.output_schema,
    }


def _request_body(
    config: MatchSummaryConfig,
    bundle: PromptBundle,
    packet: dict[str, Any],
) -> dict[str, Any]:
    user_prompt = render_user_prompt(bundle, packet)
    if config.api_style == "responses":
        return {
            "model": config.model,
            "input": [
                {
                    "role": "system",
                    "content": [{"type": "input_text", "text": bundle.system}],
                },
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": user_prompt}],
                },
            ],
            "text": {"format": _schema_descriptor(bundle)},
        }
    descriptor = _schema_descriptor(bundle)
    return {
        "model": config.model,
        "messages": [
            {"role": "system", "content": bundle.system},
            {"role": "user", "content": user_prompt},
        ],
        "response_format": {
            "type": descriptor["type"],
            "json_schema": {
                "name": descriptor["name"],
                "strict": descriptor["strict"],
                "schema": descriptor["schema"],
            },
        },
    }


def _decode_json_text(text: Any) -> dict[str, Any]:
    if not isinstance(text, str) or not text.strip():
        raise AIResponseError("AI response did not contain JSON text")
    candidate = text.lstrip("\ufeff").strip()
    fenced = re.fullmatch(
        r"```(?:json)?\s*(.*?)\s*```",
        candidate,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if fenced:
        candidate = fenced.group(1).strip()
    try:
        decoded = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise AIResponseError("AI response was not valid JSON") from exc
    if not isinstance(decoded, dict):
        raise AIResponseError("AI response JSON must be an object")
    return decoded


def _extract_responses_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if isinstance(payload.get("output_parsed"), dict):
        return payload["output_parsed"]
    if isinstance(payload.get("output_text"), str):
        return _decode_json_text(payload["output_text"])

    output = payload.get("output")
    if isinstance(output, list):
        text_parts: list[str] = []
        for item in output:
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict):
                    continue
                for key in ("parsed", "json"):
                    if isinstance(part.get(key), dict):
                        return part[key]
                text = part.get("text")
                if isinstance(text, str):
                    text_parts.append(text)
        if text_parts:
            return _decode_json_text("".join(text_parts))
    raise AIResponseError("Responses API payload did not contain model output")


def _extract_chat_payload(payload: dict[str, Any]) -> dict[str, Any]:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise AIResponseError("chat/completions payload had no choices")
    choice = choices[0]
    message = choice.get("message") if isinstance(choice, dict) else None
    if not isinstance(message, dict):
        raise AIResponseError("chat/completions choice had no message")
    if isinstance(message.get("parsed"), dict):
        return message["parsed"]
    content = message.get("content")
    if isinstance(content, str):
        return _decode_json_text(content)
    if isinstance(content, list):
        text_parts = [
            part["text"]
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]
        if text_parts:
            return _decode_json_text("".join(text_parts))
    raise AIResponseError("chat/completions message did not contain model output")


def _require_string(
    value: Any, path: str, *, minimum: int = 0, maximum: int
) -> str:
    if not isinstance(value, str) or not minimum <= len(value) <= maximum:
        raise AIResponseError(f"{path} must be a string of length {minimum}..{maximum}")
    return value


def _require_string_list(
    value: Any,
    path: str,
    *,
    maximum_items: int,
    maximum_length: int,
) -> list[str]:
    if not isinstance(value, list) or len(value) > maximum_items:
        raise AIResponseError(f"{path} must be an array with at most {maximum_items} items")
    return [
        _require_string(item, f"{path}[{index}]", maximum=maximum_length)
        for index, item in enumerate(value)
    ]


_CONFIDENCE_VALUES = frozenset({"high", "medium", "low"})


def validate_summary(
    payload: dict[str, Any], *, version: str = "v1"
) -> dict[str, Any]:
    """Validate strict v1/v2 match-summary outputs without extra runtime deps."""

    if version not in {"v1", "v2"}:
        raise AIResponseError(f"unsupported summary schema version: {version}")

    expected_root = {"summary", "enemy_threats", "data_warnings"}
    if version == "v2":
        expected_root.add("overall_confidence")
    if set(payload) != expected_root:
        raise AIResponseError(
            f"AI response fields did not match the {version} output schema"
        )
    _require_string(payload["summary"], "summary", minimum=1, maximum=600)
    if version == "v2":
        overall = payload["overall_confidence"]
        if not isinstance(overall, str) or overall not in _CONFIDENCE_VALUES:
            raise AIResponseError("overall_confidence was not an allowed value")

    threats = payload["enemy_threats"]
    if not isinstance(threats, list) or len(threats) > 5:
        raise AIResponseError("enemy_threats must be an array with at most 5 items")
    expected_threat = {
        "userid",
        "name",
        "risk",
        "reasons",
        "notable_vehicles",
        "advice",
    }
    if version == "v2":
        expected_threat.update({"confidence", "sample_missions"})

    for index, threat in enumerate(threats):
        path = f"enemy_threats[{index}]"
        if not isinstance(threat, dict) or set(threat) != expected_threat:
            raise AIResponseError(
                f"{path} fields did not match the {version} output schema"
            )
        userid = threat["userid"]
        if userid is not None and (
            isinstance(userid, bool) or not isinstance(userid, int) or userid < 1
        ):
            raise AIResponseError(f"{path}.userid must be a positive integer or null")
        _require_string(threat["name"], f"{path}.name", minimum=1, maximum=64)
        if not isinstance(threat["risk"], str) or threat["risk"] not in {
            "critical",
            "high",
            "medium",
            "low",
            "unknown",
        }:
            raise AIResponseError(f"{path}.risk was not an allowed value")
        if version == "v2":
            confidence = threat["confidence"]
            if not isinstance(confidence, str) or confidence not in _CONFIDENCE_VALUES:
                raise AIResponseError(f"{path}.confidence was not an allowed value")
            sample_missions = threat["sample_missions"]
            if sample_missions is not None and (
                isinstance(sample_missions, bool)
                or not isinstance(sample_missions, int)
                or sample_missions < 0
            ):
                raise AIResponseError(
                    f"{path}.sample_missions must be a non-negative integer or null"
                )
        _require_string_list(
            threat["reasons"],
            f"{path}.reasons",
            maximum_items=4,
            maximum_length=160,
        )
        vehicles = threat["notable_vehicles"]
        if not isinstance(vehicles, list) or len(vehicles) > 3:
            raise AIResponseError(
                f"{path}.notable_vehicles must have at most 3 items"
            )
        for vehicle_index, vehicle in enumerate(vehicles):
            vehicle_path = f"{path}.notable_vehicles[{vehicle_index}]"
            if not isinstance(vehicle, dict) or set(vehicle) != {"name", "reason"}:
                raise AIResponseError(
                    f"{vehicle_path} fields did not match the {version} output schema"
                )
            _require_string(
                vehicle["name"], f"{vehicle_path}.name", minimum=1, maximum=80
            )
            _require_string(
                vehicle["reason"], f"{vehicle_path}.reason", maximum=160
            )
        _require_string(threat["advice"], f"{path}.advice", maximum=240)
    _require_string_list(
        payload["data_warnings"],
        "data_warnings",
        maximum_items=5,
        maximum_length=160,
    )
    return payload


def _identity_text(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value)).casefold()


def validate_summary_grounding(
    payload: dict[str, Any],
    packet: dict[str, Any],
    *,
    version: str = "v1",
) -> dict[str, Any]:
    """Reject model-selected players or vehicles that are absent from the packet."""

    validated = validate_summary(payload, version=version)
    teams = packet.get("teams") if isinstance(packet, dict) else None
    enemy = teams.get("enemy") if isinstance(teams, dict) else None
    raw_players = enemy.get("players") if isinstance(enemy, dict) else None
    players = [
        player
        for player in (raw_players if isinstance(raw_players, list) else [])
        if isinstance(player, dict)
    ]

    seen: set[tuple[str, Any]] = set()
    for index, threat in enumerate(validated["enemy_threats"]):
        userid = threat["userid"]
        name_key = _identity_text(threat["name"])
        if userid is not None:
            matches = [player for player in players if player.get("userid") == userid]
            identity = ("userid", userid)
        else:
            matches = [
                player
                for player in players
                if player.get("userid") is None
                and _identity_text(player.get("name", "")) == name_key
            ]
            identity = ("name", name_key)
        if len(matches) != 1:
            raise AIResponseError(
                f"enemy_threats[{index}] did not identify exactly one input enemy"
            )
        player = matches[0]
        if _identity_text(player.get("name", "")) != name_key:
            raise AIResponseError(
                f"enemy_threats[{index}].name did not match the input enemy"
            )
        if identity in seen:
            raise AIResponseError("enemy_threats contained a duplicate enemy")
        seen.add(identity)

        if version == "v2":
            sample_missions = threat["sample_missions"]
            input_battles = player.get("battles")
            if sample_missions is not None and sample_missions != input_battles:
                raise AIResponseError(
                    f"enemy_threats[{index}].sample_missions did not match the input enemy"
                )

        allowed_vehicles = {
            _identity_text(vehicle.get("name", ""))
            for vehicle in player.get("notable_vehicles", [])
            if isinstance(vehicle, dict) and vehicle.get("name")
        }
        for vehicle_index, vehicle in enumerate(threat["notable_vehicles"]):
            if _identity_text(vehicle["name"]) not in allowed_vehicles:
                raise AIResponseError(
                    "enemy_threats"
                    f"[{index}].notable_vehicles[{vehicle_index}] "
                    "was not present in that enemy's input data"
                )
    return validated


def _safe_http_detail(response: Any) -> str:
    try:
        payload = response.json()
    except (ValueError, TypeError, AttributeError):
        payload = None
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"][:300]
        if isinstance(payload.get("message"), str):
            return payload["message"][:300]
    text = getattr(response, "text", "")
    if isinstance(text, str) and text.strip():
        return " ".join(text.split())[:300]
    return "no error detail"


class MatchSummaryClient:
    def __init__(
        self,
        config: MatchSummaryConfig,
        *,
        session: requests.Session | None = None,
    ) -> None:
        self.config = config
        self.session = session or requests.Session()
        self.bundle = load_prompt_bundle(config.prompt_version)

    def summarize(self, packet: dict[str, Any]) -> dict[str, Any]:
        endpoint = (
            "responses"
            if self.config.api_style == "responses"
            else "chat/completions"
        )
        url = f"{self.config.base_url.rstrip('/')}/{endpoint}"
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
            "User-Agent": "wt-insights-ai/1",
        }
        body = _request_body(self.config, self.bundle, packet)
        try:
            response = self.session.post(
                url,
                headers=headers,
                json=body,
                timeout=self.config.timeout_seconds,
            )
        except requests.RequestException as exc:
            raise AITransportError("AI provider request failed") from exc

        status_code = getattr(response, "status_code", None)
        if isinstance(status_code, bool) or not isinstance(status_code, int):
            raise AIResponseError("AI provider returned an invalid HTTP response")
        if status_code >= 400:
            detail = _safe_http_detail(response).replace(
                self.config.api_key, "[redacted]"
            )
            raise AIHTTPError(status_code, detail)
        try:
            payload = response.json()
        except (ValueError, TypeError, AttributeError) as exc:
            raise AIResponseError("AI provider response body was not JSON") from exc
        if not isinstance(payload, dict):
            raise AIResponseError("AI provider response body must be a JSON object")

        extracted = (
            _extract_responses_payload(payload)
            if self.config.api_style == "responses"
            else _extract_chat_payload(payload)
        )
        return validate_summary_grounding(
            extracted, packet, version=self.bundle.version
        )

    def summarize_snapshot(
        self,
        snapshot: dict[str, Any],
        *,
        max_players_per_team: int = 16,
    ) -> dict[str, Any]:
        packet = build_match_packet(
            snapshot, max_players_per_team=max_players_per_team
        )
        return self.summarize(packet)

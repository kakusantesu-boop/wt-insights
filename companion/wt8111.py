from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

import requests

from .models import ProbeSample


ENDPOINTS = {
    "mission": "/mission.json",
    "state": "/state",
    "indicators": "/indicators",
    "map_info": "/map_info.json",
}


def _loopback_base_url(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme != "http" or parsed.hostname not in {
        "127.0.0.1",
        "localhost",
        "::1",
    }:
        raise ValueError("8111 base URL must be an HTTP loopback address")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("8111 base URL must not contain credentials, query or fragment")
    return value.rstrip("/")


def _map_ready(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get("map_generation") is not None:
        return True
    boundary_keys = {"map_max_x", "map_max_y", "map_min_x", "map_min_y"}
    return boundary_keys.issubset(payload)


class Wt8111Client:
    """Small, proxy-free reader for War Thunder's local telemetry server."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8111",
        *,
        timeout_seconds: float = 0.75,
        session: requests.Session | None = None,
    ) -> None:
        self.base_url = _loopback_base_url(base_url)
        self.timeout_seconds = timeout_seconds
        self.session = session or requests.Session()
        # Never leak loopback traffic into a desktop HTTP proxy.
        self.session.trust_env = False

    def poll(self) -> ProbeSample:
        raw: dict[str, Any] = {}
        errors: dict[str, str] = {}
        successes = 0

        for name, path in ENDPOINTS.items():
            try:
                response = self.session.get(
                    self.base_url + path,
                    timeout=self.timeout_seconds,
                    headers={"Accept": "application/json"},
                )
                response.raise_for_status()
                raw[name] = response.json()
                successes += 1
            except (requests.RequestException, ValueError) as exc:
                errors[name] = f"{type(exc).__name__}: {exc}"

        signals: list[str] = []
        mission = raw.get("mission")
        state = raw.get("state")
        indicators = raw.get("indicators")
        if isinstance(mission, dict) and mission.get("status") == "running":
            signals.append("mission_running")
        if isinstance(state, dict) and state.get("valid") is True:
            signals.append("state_valid")
        if isinstance(indicators, dict) and indicators.get("valid") is True:
            signals.append("indicators_valid")

        auxiliary = ["map_ready"] if _map_ready(raw.get("map_info")) else []
        return ProbeSample(
            accessible=successes > 0,
            signals=tuple(signals),
            auxiliary_signals=tuple(auxiliary),
            raw=raw,
            errors=errors,
        )

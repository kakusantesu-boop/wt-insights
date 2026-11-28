from __future__ import annotations

import time
from typing import Any, Callable
from urllib.parse import quote, urlparse

import requests


class CompanionApiError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _server_base_url(value: str) -> str:
    parsed = urlparse(value)
    if not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("server base URL is invalid")
    loopback = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    if parsed.scheme != "https" and not (loopback and parsed.scheme == "http"):
        raise ValueError("server base URL must use HTTPS (HTTP is only allowed locally)")
    if parsed.query or parsed.fragment:
        raise ValueError("server base URL must not include a query or fragment")
    return value.rstrip("/")


class CompanionApiClient:
    def __init__(
        self,
        base_url: str,
        token: str | None,
        *,
        timeout_seconds: float = 10.0,
        max_attempts: int = 3,
        max_response_bytes: int = 128 * 1024 * 1024,
        max_lookup_result_bytes: int | None = None,
        session: requests.Session | None = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.base_url = _server_base_url(base_url)
        self.token = token
        self.timeout_seconds = timeout_seconds
        self.max_attempts = max_attempts
        self.max_response_bytes = int(max_response_bytes)
        self.max_lookup_result_bytes = int(
            max_lookup_result_bytes
            if max_lookup_result_bytes is not None
            else min(self.max_response_bytes, 8 * 1024 * 1024)
        )
        self.session = session or requests.Session()
        self.sleeper = sleeper
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if self.max_response_bytes < 1024:
            raise ValueError("max_response_bytes must be at least 1024")
        if self.max_lookup_result_bytes < 1024:
            raise ValueError("max_lookup_result_bytes must be at least 1024")

    def _request(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        max_response_bytes: int | None = None,
    ) -> dict[str, Any]:
        response_limit = int(
            max_response_bytes
            if max_response_bytes is not None
            else self.max_response_bytes
        )
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        last_error: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                response = self.session.request(
                    method,
                    self.base_url + path,
                    json=payload,
                    headers=headers,
                    timeout=self.timeout_seconds,
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_error = exc
                if attempt == self.max_attempts:
                    break
                self.sleeper(min(2 ** (attempt - 1), 4))
                continue

            if response.status_code == 429 or response.status_code >= 500:
                last_error = CompanionApiError(
                    f"live API returned {response.status_code}",
                    status_code=response.status_code,
                )
                if attempt == self.max_attempts:
                    break
                retry_after = response.headers.get("Retry-After")
                try:
                    delay = min(max(float(retry_after), 0.0), 10.0)
                except (TypeError, ValueError):
                    delay = min(2 ** (attempt - 1), 4)
                self.sleeper(delay)
                continue

            if response.status_code >= 400:
                detail = response.text[:300]
                raise CompanionApiError(
                    f"live API rejected the request ({response.status_code}): {detail}",
                    status_code=response.status_code,
                )
            if response.status_code == 204:
                return {}
            content_length = response.headers.get("Content-Length")
            try:
                declared_length = (
                    int(content_length) if content_length is not None else None
                )
            except (TypeError, ValueError):
                declared_length = None
            if (
                declared_length is not None
                and declared_length > response_limit
            ):
                raise CompanionApiError(
                    "live API response exceeds the configured size limit"
                )
            raw_content = getattr(response, "content", None)
            if raw_content is not None and len(raw_content) > response_limit:
                raise CompanionApiError(
                    "live API response exceeds the configured size limit"
                )
            try:
                body = response.json()
            except ValueError as exc:
                raise CompanionApiError("live API returned invalid JSON") from exc
            if not isinstance(body, dict):
                raise CompanionApiError("live API returned a non-object JSON response")
            return body

        if isinstance(last_error, CompanionApiError):
            raise last_error
        raise CompanionApiError(f"live API request failed after retries: {last_error}")

    def create_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/v1/live/sessions", payload=payload)

    def heartbeat(self, session_id: str) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/live/sessions/{session_id}/heartbeat"
        )

    def submit_roster(
        self, session_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self._request(
            "PUT", f"/api/v1/live/sessions/{session_id}/roster", payload=payload
        )

    def end_session(self, session_id: str) -> dict[str, Any]:
        return self._request("POST", f"/api/v1/live/sessions/{session_id}/end")

    def create_lookup_job(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/v1/lookup/jobs", payload=payload)

    def get_lookup_job(self, job_id: str) -> dict[str, Any]:
        if not isinstance(job_id, str) or not 1 <= len(job_id) <= 120:
            raise ValueError("lookup job_id is invalid")
        return self._request(
            "GET", f"/api/v1/lookup/jobs/{quote(job_id, safe='')}"
        )

    def get_lookup_result(self, job_id: str) -> dict[str, Any]:
        if not isinstance(job_id, str) or not 1 <= len(job_id) <= 120:
            raise ValueError("lookup job_id is invalid")
        return self._request(
            "GET",
            f"/api/v1/lookup/jobs/{quote(job_id, safe='')}/result",
            max_response_bytes=self.max_lookup_result_bytes,
        )

    def delete_lookup_job(self, job_id: str) -> dict[str, Any]:
        if not isinstance(job_id, str) or not 1 <= len(job_id) <= 120:
            raise ValueError("lookup job_id is invalid")
        return self._request(
            "DELETE", f"/api/v1/lookup/jobs/{quote(job_id, safe='')}"
        )

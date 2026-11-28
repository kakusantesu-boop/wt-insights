"""Production smoke test for the authenticated live-session and SSE path."""

from __future__ import annotations

import argparse
import json
import os
import threading
import uuid
from urllib.parse import urlparse

import requests


def _origin(url: str) -> tuple[str, str]:
    parsed = urlparse(url)
    return parsed.scheme, parsed.netloc


def smoke(
    base_url: str,
    token: str,
    username: str,
    password: str,
    timeout: float,
) -> dict:
    base_url = base_url.rstrip("/")
    origin = urlparse(base_url)
    local_http = origin.scheme == "http" and origin.hostname in {"127.0.0.1", "localhost", "::1"}
    if not origin.hostname or origin.username is not None or origin.password is not None:
        raise ValueError("Use the website origin without embedded credentials")
    if origin.path or origin.params or origin.query or origin.fragment:
        raise ValueError("Use the website origin without a path, query, or fragment")
    if origin.scheme != "https" and not local_http:
        raise ValueError("HTTPS is required except for loopback testing")
    endpoint = f"{base_url}/api/v1/live/sessions"
    headers = {"Authorization": f"Bearer {token}"}
    session_id: str | None = None
    ended = False
    stream_events: list[dict] = []
    stream_errors: list[str] = []
    initial_received = threading.Event()
    update_received = threading.Event()
    ended_received = threading.Event()

    unauthorized = requests.post(
        endpoint,
        json={
            "client_session_id": f"unauthorized-smoke-{uuid.uuid4()}",
            "battle": {"domain": "unknown", "mode": "unknown"},
        },
        timeout=timeout,
    )
    if unauthorized.status_code != 401:
        raise RuntimeError(
            f"unauthenticated writer returned HTTP {unauthorized.status_code}"
        )

    # 读入口现在要求登录 —— 用真实账号登录并带 cookie 读，而不是只断言匿名 401。
    # 这样能验证登录态读这条链路真的通（这正是本分支改动的东西），
    # 而不只是验证匿名被拒（那只是这条链路的一半）。
    reader = requests.Session()
    login_response = reader.post(
        f"{base_url}/login",
        data={"username": username, "password": password, "next": "/"},
        timeout=timeout,
        allow_redirects=False,
    )
    if login_response.status_code != 303:
        raise RuntimeError(
            f"smoke reader login failed: HTTP {login_response.status_code}"
        )

    try:
        created_response = requests.post(
            endpoint,
            headers=headers,
            json={
                "client_session_id": f"deployment-smoke-{uuid.uuid4()}",
                "device_id": "deployment-smoke",
                "companion_version": "deployment-smoke",
                "battle": {"domain": "ground", "mode": "historical"},
                "detection": {
                    "source": "deployment-smoke",
                    "signals": ["smoke"],
                },
            },
            timeout=timeout,
        )
        created_response.raise_for_status()
        created = created_response.json()
        session_id = created["session_id"]
        viewer_url = created["viewer_url"]
        if _origin(viewer_url) != _origin(base_url):
            raise RuntimeError(f"unsafe viewer_url returned: {viewer_url}")

        anon_read = requests.get(f"{endpoint}/{session_id}", timeout=timeout)
        if anon_read.status_code != 401:
            raise RuntimeError(
                f"unauthenticated reader returned HTTP {anon_read.status_code}"
            )

        def consume_events() -> None:
            event_name = "message"
            data_lines: list[str] = []
            try:
                with reader.get(
                    f"{endpoint}/{session_id}/events",
                    stream=True,
                    timeout=(timeout, timeout * 3),
                ) as response:
                    response.raise_for_status()
                    for line in response.iter_lines(decode_unicode=True):
                        if line is None:
                            continue
                        if line.startswith("event:"):
                            event_name = line.partition(":")[2].strip()
                        elif line.startswith("data:"):
                            data_lines.append(line.partition(":")[2].strip())
                        elif line == "" and data_lines:
                            payload = json.loads("\n".join(data_lines))
                            stream_events.append(
                                {
                                    "event": event_name,
                                    "version": payload.get("version"),
                                    "state": payload.get("state"),
                                }
                            )
                            data_lines.clear()
                            if len(stream_events) == 1:
                                initial_received.set()
                            elif event_name == "snapshot":
                                update_received.set()
                            if event_name == "ended":
                                ended_received.set()
                                return
                            event_name = "message"
            except Exception as exc:  # noqa: BLE001
                stream_errors.append(f"{type(exc).__name__}: {exc}")
                initial_received.set()
                update_received.set()
                ended_received.set()

        stream = threading.Thread(
            target=consume_events,
            name="wt-live-smoke-sse",
            daemon=True,
        )
        stream.start()
        if not initial_received.wait(timeout):
            raise RuntimeError("SSE did not deliver the initial snapshot")
        if stream_errors:
            raise RuntimeError(stream_errors[0])

        roster_response = requests.put(
            f"{endpoint}/{session_id}/roster",
            headers=headers,
            json={
                "revision": 1,
                "provider": "deployment-smoke",
                "battle": {"domain": "ground", "mode": "historical"},
                "teams": {"friendly": [], "enemy": []},
            },
            timeout=timeout,
        )
        roster_response.raise_for_status()
        if not update_received.wait(timeout):
            raise RuntimeError("SSE did not deliver the roster update")
        if stream_errors:
            raise RuntimeError(stream_errors[0])

        heartbeat_response = requests.post(
            f"{endpoint}/{session_id}/heartbeat",
            headers=headers,
            timeout=timeout,
        )
        heartbeat_response.raise_for_status()

        end_response = requests.post(
            f"{endpoint}/{session_id}/end",
            headers=headers,
            timeout=timeout,
        )
        end_response.raise_for_status()
        ended = True
        if not ended_received.wait(timeout):
            raise RuntimeError("SSE did not deliver the ended event")
        stream.join(timeout=2)
        if stream_errors:
            raise RuntimeError(stream_errors[0])

        final_response = reader.get(
            f"{endpoint}/{session_id}",
            timeout=timeout,
        )
        final_response.raise_for_status()
        final = final_response.json()
        if final.get("state") != "ended":
            raise RuntimeError("final live session state was not ended")
        return {
            "ok": True,
            "session_id": session_id,
            "viewer_url": viewer_url,
            "unauthorized_status": unauthorized.status_code,
            "unauthenticated_read_status": anon_read.status_code,
            "events": stream_events,
            "final_state": final["state"],
        }
    finally:
        if session_id and not ended:
            try:
                requests.post(
                    f"{endpoint}/{session_id}/end",
                    headers=headers,
                    timeout=timeout,
                )
            except requests.RequestException:
                pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8010")
    parser.add_argument("--timeout", type=float, default=12.0)
    parser.add_argument(
        "--token",
        default=None,
        help="设备令牌（wtd_ 前缀，在 /account 生成）；默认读 WT_COMPANION_TOKEN",
    )
    parser.add_argument(
        "--username",
        default=None,
        help="用于验证登录态读权限的账号；默认读 WT_LIVE_SMOKE_USERNAME",
    )
    parser.add_argument(
        "--password",
        default=None,
        help="上面账号的密码；默认读 WT_LIVE_SMOKE_PASSWORD",
    )
    args = parser.parse_args()

    token = args.token or os.environ.get("WT_COMPANION_TOKEN", "").strip()
    if not token:
        parser.error(
            "device token required: pass --token or set WT_COMPANION_TOKEN "
            "(wtd_... from /account — WT_LIVE_API_KEY no longer works for upload)"
        )

    username = args.username or os.environ.get("WT_LIVE_SMOKE_USERNAME", "").strip()
    password = args.password or os.environ.get("WT_LIVE_SMOKE_PASSWORD", "").strip()
    if not username or not password:
        parser.error(
            "reader login required: pass --username/--password or set "
            "WT_LIVE_SMOKE_USERNAME/WT_LIVE_SMOKE_PASSWORD (reads now require "
            "a logged-in account)"
        )

    print(
        json.dumps(
            smoke(args.base_url, token, username, password, args.timeout),
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

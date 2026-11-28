from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db as db_module
from app.api import lookup as lookup_api
from app.db import connect, init_schema
from app.lookup import service
from app.lookup.auth import reset_lookup_quota
from app.lookup.auth import get_lookup_quota


def _client(tmp_path, monkeypatch, *, keys: str = "client-alpha,client-beta"):
    db_path = tmp_path / "lookup-api.sqlite3"
    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", str(db_path))
    monkeypatch.setenv("WT_LOOKUP_API_KEYS", keys)
    monkeypatch.setenv("WT_LOOKUP_RATE_LIMIT_REQUESTS", "100")
    monkeypatch.setenv("WT_LOOKUP_MAX_ACTIVE_JOBS_PER_KEY", "4")
    monkeypatch.setattr(lookup_api, "queue_lookup_job", lambda _job_id: True)
    reset_lookup_quota()
    conn = connect(db_path)
    init_schema(conn)
    conn.close()
    app = FastAPI()
    app.include_router(lookup_api.router)
    return TestClient(app)


def _payload(request_id: str = "request-0001") -> dict:
    return {
        "client_request_id": request_id,
        "scope": "tank_realistic",
        "entries": [
            {"entry_id": "left-0", "nickname": "PlayerOne"},
            {"entry_id": "right-0", "nickname": "Игрок"},
        ],
    }


def _headers(token: str = "client-alpha") -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_lookup_requires_bearer_and_isolates_independent_keys(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    assert client.post("/api/v1/lookup/jobs", json=_payload()).status_code == 401
    assert (
        client.post(
            "/api/v1/lookup/jobs",
            json=_payload(),
            headers=_headers("not-configured"),
        ).status_code
        == 401
    )

    created = client.post(
        "/api/v1/lookup/jobs", json=_payload(), headers=_headers()
    )
    assert created.status_code == 202
    body = created.json()
    assert body["created"] is True
    assert body["scope"] == "tank_realistic"
    assert body["state"] == "queued"
    assert body["progress"] == {
        "total": 2,
        "terminal": 0,
        "resolved": 0,
        "ready": 0,
    }
    assert [entry["entry_id"] for entry in body["entries"]] == [
        "left-0",
        "right-0",
    ]
    assert body["poll_url"].endswith(
        f"/api/v1/lookup/jobs/{body['job_id']}"
    )
    assert "client-alpha" not in created.text

    own = client.get(
        f"/api/v1/lookup/jobs/{body['job_id']}", headers=_headers()
    )
    assert own.status_code == 200
    assert own.headers["cache-control"] == "no-store"
    other = client.get(
        f"/api/v1/lookup/jobs/{body['job_id']}",
        headers=_headers("client-beta"),
    )
    assert other.status_code == 404


def test_lookup_falls_back_to_legacy_live_key_when_key_list_is_absent(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch, keys="")
    monkeypatch.delenv("WT_LOOKUP_API_KEYS", raising=False)
    monkeypatch.setenv("WT_LIVE_API_KEY", "legacy-single-machine")
    response = client.post(
        "/api/v1/lookup/jobs",
        json=_payload(),
        headers=_headers("legacy-single-machine"),
    )
    assert response.status_code == 202


def test_lookup_idempotency_and_payload_conflict(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    first = client.post(
        "/api/v1/lookup/jobs", json=_payload(), headers=_headers()
    )
    repeated = client.post(
        "/api/v1/lookup/jobs", json=_payload(), headers=_headers()
    )
    assert repeated.status_code == 202
    assert repeated.json()["job_id"] == first.json()["job_id"]
    assert repeated.json()["created"] is False

    changed = _payload()
    changed["scope"] = "air_realistic"
    conflict = client.post(
        "/api/v1/lookup/jobs", json=changed, headers=_headers()
    )
    assert conflict.status_code == 409


def test_lookup_rejects_match_and_ocr_metadata_and_enforces_batch_size(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    payload = _payload()
    payload["side"] = "enemy"
    payload["resolution"] = "2560x1600"
    payload["entries"][0]["confidence"] = 0.9
    assert (
        client.post(
            "/api/v1/lookup/jobs", json=payload, headers=_headers()
        ).status_code
        == 422
    )

    too_many = _payload()
    too_many["entries"] = [
        {"entry_id": f"row-{index}", "nickname": f"Player{index}"}
        for index in range(65)
    ]
    assert (
        client.post(
            "/api/v1/lookup/jobs", json=too_many, headers=_headers()
        ).status_code
        == 422
    )


def test_lookup_rate_and_active_job_limits_return_retry_after(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    monkeypatch.setenv("WT_LOOKUP_RATE_LIMIT_REQUESTS", "1")
    first = client.post(
        "/api/v1/lookup/jobs", json=_payload(), headers=_headers()
    )
    assert first.status_code == 202
    limited = client.post(
        "/api/v1/lookup/jobs",
        json=_payload("request-0002"),
        headers=_headers(),
    )
    assert limited.status_code == 429
    assert int(limited.headers["retry-after"]) >= 1

    reset_lookup_quota()
    monkeypatch.setenv("WT_LOOKUP_RATE_LIMIT_REQUESTS", "100")
    monkeypatch.setenv("WT_LOOKUP_MAX_ACTIVE_JOBS_PER_KEY", "1")
    one = client.post(
        "/api/v1/lookup/jobs",
        json=_payload("request-0101"),
        headers=_headers(),
    )
    assert one.status_code == 202
    concurrent = client.post(
        "/api/v1/lookup/jobs",
        json=_payload("request-0102"),
        headers=_headers(),
    )
    assert concurrent.status_code == 429
    assert concurrent.headers["retry-after"] == "2"


def test_lookup_owner_can_delete_and_release_an_active_job(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    monkeypatch.setenv("WT_LOOKUP_MAX_ACTIVE_JOBS_PER_KEY", "1")
    created = client.post(
        "/api/v1/lookup/jobs", json=_payload(), headers=_headers()
    ).json()

    assert (
        client.delete(
            f"/api/v1/lookup/jobs/{created['job_id']}",
            headers=_headers("client-beta"),
        ).status_code
        == 404
    )
    deleted = client.delete(
        f"/api/v1/lookup/jobs/{created['job_id']}", headers=_headers()
    )
    assert deleted.status_code == 204
    assert deleted.headers["cache-control"] == "no-store"
    assert (
        client.get(
            f"/api/v1/lookup/jobs/{created['job_id']}", headers=_headers()
        ).status_code
        == 404
    )
    replacement = client.post(
        "/api/v1/lookup/jobs",
        json=_payload("request-after-delete"),
        headers=_headers(),
    )
    assert replacement.status_code == 202


def test_deleting_completed_job_does_not_release_another_active_job(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    monkeypatch.setenv("WT_LOOKUP_MAX_ACTIVE_JOBS_PER_KEY", "2")
    first = client.post(
        "/api/v1/lookup/jobs",
        json=_payload("completed-delete-01"),
        headers=_headers(),
    ).json()
    second = client.post(
        "/api/v1/lookup/jobs",
        json=_payload("completed-delete-02"),
        headers=_headers(),
    )
    assert second.status_code == 202

    conn = connect()
    conn.execute(
        "UPDATE lookup_job SET state = 'completed' WHERE id = ?",
        (first["job_id"],),
    )
    conn.close()
    # Mirror the worker's release when it transitions the first job.
    get_lookup_quota().release_job(
        lookup_api.authenticate_lookup(
            "Bearer client-alpha"
        ).fingerprint
    )
    assert (
        client.delete(
            f"/api/v1/lookup/jobs/{first['job_id']}", headers=_headers()
        ).status_code
        == 204
    )

    monkeypatch.setenv("WT_LOOKUP_MAX_ACTIVE_JOBS_PER_KEY", "1")
    blocked = client.post(
        "/api/v1/lookup/jobs",
        json=_payload("completed-delete-03"),
        headers=_headers(),
    )
    assert blocked.status_code == 429


def test_lookup_result_requires_completion_and_preserves_owner_isolation(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    created = client.post(
        "/api/v1/lookup/jobs",
        json=_payload("full-result-owner-01"),
        headers=_headers(),
    ).json()
    path = f"/api/v1/lookup/jobs/{created['job_id']}/result"

    pending = client.get(path, headers=_headers())
    assert pending.status_code == 409
    assert pending.headers["retry-after"] == "2"
    assert client.get(path, headers=_headers("client-beta")).status_code == 404

    conn = connect()
    rows = conn.execute(
        """SELECT entry_id, nickname FROM lookup_entry
           WHERE job_id = ? ORDER BY ordinal""",
        (created["job_id"],),
    ).fetchall()
    for userid, row in enumerate(rows, start=9001):
        conn.execute(
            """INSERT INTO user (id, nickname, datetime)
               VALUES (?, ?, '2026-08-07 08:00:00')""",
            (userid, row["nickname"]),
        )
        service.set_entry(
            conn,
            job_id=created["job_id"],
            entry_id=row["entry_id"],
            user_id=userid,
            resolution_state="resolved",
            stats_state="no_stats",
            refresh_state="ready",
        )
    service.update_job_state(conn, created["job_id"])
    conn.close()

    own = client.get(path, headers=_headers())
    assert own.status_code == 200
    assert own.headers["cache-control"] == "no-store"
    assert own.headers["x-content-type-options"] == "nosniff"
    packet = own.json()
    assert own.headers["etag"] == f'"{packet["packet_hash"]}"'
    assert packet["packet_version"] == 1
    assert packet["packet_schema"] == "wt-player-match-result.v1"
    assert packet["state"] == "completed"
    assert len(packet["packet_hash"]) == 64
    players = {
        player["player_ref"]: player for player in packet["players"]
    }
    assert all(
        entry["detail_url"] == f"/p/{entry['userid']}"
        and entry["detail_path"] == f"/p/{entry['userid']}"
        and entry["player_ref"] in players
        and players[entry["player_ref"]]["userid"] == entry["userid"]
        and players[entry["player_ref"]]["player_packet"]["identity"]["userid"]
        == entry["userid"]
        and "player_data" not in entry
        for entry in packet["entries"]
    )
    repeated = client.get(path, headers=_headers())
    assert repeated.content == own.content
    assert repeated.json() == packet
    assert client.get(path, headers=_headers("client-beta")).status_code == 404


def test_lookup_result_maps_non_finite_stored_json_to_503(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    created = client.post(
        "/api/v1/lookup/jobs",
        json=_payload("corrupt-result-nan"),
        headers=_headers(),
    ).json()
    digest = "a" * 64
    stored = (
        '{"packet_version":1,'
        '"packet_schema":"wt-player-match-result.v1",'
        f'"packet_hash":"{digest}","invalid":NaN}}'
    )
    conn = connect()
    conn.execute(
        """UPDATE lookup_job
           SET state = 'completed', result_json = ?, result_hash = ?
           WHERE id = ?""",
        (stored, digest, created["job_id"]),
    )
    conn.close()

    response = client.get(
        f"/api/v1/lookup/jobs/{created['job_id']}/result",
        headers=_headers(),
    )
    assert response.status_code == 503
    assert response.headers["retry-after"] == "2"

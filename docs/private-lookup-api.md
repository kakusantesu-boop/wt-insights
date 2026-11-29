# Private batch lookup API

This optional API supports batch lookups from local tools or other trusted
clients. The current Windows Companion uploads the active roster to the
separate live-session API. Store credentials in the client process and keep
them out of browser JavaScript.

## Authentication

Use a revocable device token created on the website's account page. The API
derives the quota and job scope from the user ID, so device tokens issued to
the same account share that account's quota and job scope.

For deployments with legacy integrations, set `WT_LOOKUP_API_KEYS` to a
comma- or newline-separated list of independent API keys. If it is empty,
`WT_LIVE_API_KEY` is accepted as a legacy lookup key. The live-session write
API requires a device token regardless of these settings.

Every operation requires:

```http
Authorization: Bearer <client token>
```

Jobs are isolated by the authenticated account or by the fingerprint of a
legacy API key. Reading or deleting a job in a different scope returns `404`.

## Create and poll

`POST /api/v1/lookup/jobs` accepts at most 64 entries:

```json
{
  "client_request_id": "battle-unique-request-id",
  "scope": "tank_realistic",
  "entries": [
    {"entry_id": "local-row-0", "nickname": "PlayerOne"}
  ]
}
```

The valid scopes are the Cartesian product of `air`, `tank`, `naval` and
`arcade`, `realistic`, `simulation`, joined with `_`.

The schema forbids extra fields. In particular, do not send team side, map,
device information, localhost:8111 state, display resolution, OCR crop, image,
or confidence. `client_request_id` is idempotent per client token; reusing it
with different content returns `409`.

The response is a job snapshot. Poll the authenticated
`GET /api/v1/lookup/jobs/{job_id}` endpoint until `state=completed`. Each entry
contains resolution/stat states, userid, aggregate metrics, server-owned threat
score/grade and metric levels, data timestamps, notable vehicles, and a player
detail URL.

After the client has consumed the result, call authenticated
`DELETE /api/v1/lookup/jobs/{job_id}`. This immediately removes the job and its
nicknames. The server TTL is only a disconnect/crash fallback.

## Bounds and lifecycle

- Input is limited to 64 entries per job.
- Request rate and active jobs are limited independently per token fingerprint.
  A limit response is `429` with `Retry-After`.
- Jobs created with a device token are also metered against the owning
  account's daily fetch quota, the same quota the website uses: each upstream
  profile fetch costs one unit, while entries answered from fresh cached data
  cost nothing. Nickname resolution only runs while quota remains. Once the
  quota is exhausted, affected entries finish with `refresh_state=refresh_failed`
  (cached data is still returned) or `stats_state=failed`, and `last_error`
  says `daily fetch quota exhausted`. Administrator accounts and legacy shared
  API keys are not metered.
- The in-process job queue is bounded and unfinished jobs recover from SQLite
  after restart.
- Production lookup calls use one bounded upstream attempt (10 seconds by
  default) rather than multiplying worker retries by contact/char host retries.
- The single rate-limited worker processes one entry transition per scheduling
  turn, then round-robins jobs. A 64-entry batch therefore cannot monopolize
  every later client's job.
- Repeated nickname/UID results inside one job share resolver/fetch work.
- Expired jobs and entry rows are deleted with foreign-key cascade.

Relevant environment variables:

```text
WT_LOOKUP_API_KEYS
WT_LOOKUP_JOB_TTL_SECONDS=3600
WT_LOOKUP_RATE_LIMIT_REQUESTS=120
WT_LOOKUP_RATE_WINDOW_SECONDS=60
WT_LOOKUP_MAX_ACTIVE_JOBS_PER_KEY=4
WT_LOOKUP_MAX_QUEUED_JOBS=256
WT_LOOKUP_UPSTREAM_TIMEOUT_SECONDS=10
```

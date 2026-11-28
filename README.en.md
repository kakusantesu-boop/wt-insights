# WT Insights

[简体中文](README.md) · English · [Русский](README.ru.md)

WT Insights is a self-hosted War Thunder statistics site. It shows per-vehicle records by game mode, including spawns, wins and losses, kills, earnings, experience, and modification progress where available. You can compare players, browse the local leaderboard, or pair the site with a Windows Companion that reads the scoreboard during a match and opens a live dashboard.

The website and the Companion dashboard support Simplified Chinese, English, and Russian. Pick a language in either interface, or append `?lang=zh-CN`, `?lang=en`, or `?lang=ru` to the page URL. The website remembers your choice in a cookie and uses your browser preferences on the first visit. The Companion launcher and command-line help also accept `WT_COMPANION_LANG`. Player names remain as entered, and vehicle names depend on the installed catalog.

## How it works

### Player statistics

1. Searching by player ID opens that profile directly. A nickname search checks SQLite first. A signed-in visitor with fetch permission can also request upstream nickname matches.
2. The server takes a usable upstream account from its pool and obtains or reuses a token. The pool spaces requests globally and per account, refreshes tokens before expiry, and temporarily quarantines repeatedly failing accounts. Upstream login uses TLS certificate verification.
3. The server requests a player-statistics record from Gaijin's War Thunder client backend. This project uses the game's client protocol, so upstream changes, authentication failures and rate limits can affect it. Neither the website nor the Companion scrapes third-party statistics sites.
4. The decoder reads the FAT BLK binary, rebuilds the nested blocks, and extracts the player, vehicle, mode and modification records. The vehicle counters live under `userstat/<mode>/total/<vehicle>`. The mode keys `arcade`, `historical` and `simulation` correspond to Arcade, Realistic and Simulator battles.
5. The ingest layer writes the normalized records and snapshots to SQLite using batched writes. The cached results power the profile, comparison, charts and leaderboard. By default a snapshot is fresh for six hours. A background task refreshes stale records, and a failed refresh leaves a previously saved snapshot available.

The leaderboard ranks players already present in your database. Charts reflect the snapshots your instance has collected and build up over time. The optional vehicle catalog enriches internal vehicle keys with names, nations, types, ranks and mode-specific battle ratings. The FAT BLK decoder follows the format described by the [wt_blk project](https://github.com/Warthunder-Open-Source-Foundation/wt_blk). The project builds on ideas from [thunderinsights](https://github.com/djandDK/thunderinsights).

### Live matches

```text
War Thunder on Windows
  -> localhost:8111 signals
  -> Companion detects match start and end
  -> local JSON file or scoreboard OCR supplies both teams
  -> HTTPS uploads to the live session API
  -> the server resolves IDs, refreshes cache misses and computes metrics
  -> the logged-in browser receives live updates over SSE
```

The local game endpoint provides detection signals. The Companion builds the roster separately and uses successive positive polls and grace periods to handle brief interruptions such as respawns. A positive numeric ID can go straight to statistics lookup. For a nickname, the server checks its cache and resolves upstream prefix matches against the normalized name. Ambiguous and unresolved entries have their own states.

The live panel combines historical aggregate metrics into a heuristic score for the selected battle domain and mode. Missing or unfamiliar players may stay pending or unavailable. The grade describes historical statistics and cannot establish the player's role, current vehicle, or what will happen in the match. The server can produce a live panel without an AI service. The separate `app/ai/` modules implement optional, versioned prompt and output validation for OpenAI-compatible services. Check the integration and your data-sharing settings before adding model calls.

## Use the website

- Search by nickname or numeric ID on the home page. Filter the vehicle table on a player profile by mode, type, rank and nation. Select a column heading to sort it. The battle-rating heatmap needs the applied vehicle catalog. Win rate divides wins by missions, which are wins plus losses. Multiple spawns can occur in a single mission.
- Open `/compare` and enter two numeric player IDs. The page shows differences by mode and compares vehicles both players have used.
- Open `/leaderboard` to select a mode, set a minimum spawn count and optionally filter by vehicle. The rankings use data already in your instance.
- Open `/live` to see matches you can access. Manage your device tokens and session history in `/account`.

## Start the server

The server uses Python 3.12, FastAPI, Uvicorn and SQLite. The live queues and rate limiter live inside the process. Run **one Uvicorn worker** per instance and keep its data directory on persistent storage.

```bash
git clone https://github.com/kakusantesu-boop/wt-insights.git
cd wt-insights
```

### Local development

Run the commands from the repository root. These commands start an empty site using an isolated virtual environment.

```bash
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python manage.py init-db
python -m uvicorn app.api.main:app --host 127.0.0.1 --port 8010 --workers 1
```

On Windows PowerShell use `py -3.12 -m venv .venv` and `& .\.venv\Scripts\python.exe` in place of `python` after creating the environment. Open `http://127.0.0.1:8010/` and check `http://127.0.0.1:8010/api/health`. An empty instance starts without an upstream account. To test account features, export the `WT_ADMIN_USER` and `WT_ADMIN_PASSWORD` variables described below into the local server environment before startup. A direct Uvicorn invocation does not automatically load the Compose `.env` file. To test sign-in over local HTTP, set `WT_INSECURE_COOKIES=1` before starting Uvicorn while keeping the listener on loopback. Deployments should use HTTPS and the default secure cookies.

### Production with Docker Compose

1. Copy [accounts.yaml.example](accounts.yaml.example) to `accounts.yaml`. Configure an upstream account you are authorized to use if you want to fetch live player data. The client-protocol login implemented here requires a JWT from the upstream login response and cannot complete an interactive two-factor challenge. Keep multi-factor authentication on your main account. For a server that only displays an existing database, set the file contents to `accounts: []`.
2. Set `WT_ADMIN_USER` and `WT_ADMIN_PASSWORD` in a protected deployment `.env` before the first start. Choose a unique password. The server creates an administrator if that username is absent. Changing the environment value later does not reset an existing password. Replace these illustrative values before starting.

   ```dotenv
   WT_ADMIN_USER=site_admin
   WT_ADMIN_PASSWORD=replace-with-a-unique-password
   ```
3. Start the service and check the loopback port.

```bash
docker compose up -d --build
curl --fail http://127.0.0.1:8010/api/health
docker compose logs --tail=100 api
```

4. Point your reverse proxy at `127.0.0.1:8010`. Set the real hostname and enable HTTPS. With Caddy, use [deploy/Caddyfile.wt](deploy/Caddyfile.wt) as a template and set the upstream port to the one you started. Keep response buffering off for the SSE endpoint. Keep the direct Uvicorn port on loopback.
5. Sign in at `/login` as the administrator. Create a one-time invite from `/account` to sign up a separate ordinary user at `/register`. The dashboard supports revocable per-device tokens from `/account`. The plaintext token appears once.

Compose mounts `./data` for persistent SQLite and catalog storage and `./accounts.yaml` read-only. You can alternatively adapt the [systemd unit](deploy/wt-insights.service) to a dedicated service user, a release path and a private environment file. The deployment and the reverse proxy must agree on the upstream port.

| Variable | Purpose |
| --- | --- |
| `WT_DB` | SQLite path for a direct installation, default `data/wt.sqlite3` |
| `ACCOUNTS_FILE` | Upstream credential file, default `accounts.yaml` |
| `WT_TTL_HOURS` | Statistics cache freshness window, default 6 |
| `WT_DAILY_QUOTA` | Starting daily fetch quota for newly registered users |
| `WT_LIVE_RETENTION_DAYS` | Server cleanup age for ended or inactive live sessions, default 7 days |
| `WT_LOOKUP_API_KEYS` | Optional client tokens for the separate private batch-lookup API |
| `API_PORT` | Docker Compose's loopback host port, default 8010 |

Configure variables in the service environment. For Compose, use the variables wired in [docker-compose.yml](docker-compose.yml) and add anything else explicitly to the service environment. Website accounts and upstream game accounts are separate. The optional private lookup keys do not substitute for a live device token.

### Import, refresh and back up data

Run management commands with the same database path as the server. Substitute a player ID you have permission to query for the illustrative `123456`.

```bash
python manage.py fetch 123456
python manage.py stats
python manage.py refresh --limit 40
python tools/build_catalog.py --download
python manage.py apply-catalog
python backup.py --keep 14
```

`fetch.py 123456 --top 20` prints a live record without importing it. `manage.py import-sample` imports an existing FAT BLK recording from a local file. The catalog builder downloads external data and writes `data/vehicles.json`. Apply it after importing records if you want to enrich vehicles already in SQLite. Backups use SQLite's online backup API and contain the database contents. Keep them private, protect the corresponding storage, and check restoration on a test instance before relying on them.

## Connect the Windows Companion

1. Start the site and sign in. On `/account`, create a device token with the `wtd_` prefix. Copy it when issued. Revoke it there if you lose it or suspect a leak.
2. Open PowerShell in the repository root and prepare the client. Set `server.base_url` in `companion.yaml` to your site's HTTPS origin. For local-only testing on the same computer, `http://127.0.0.1:8010` is supported.
3. Use a test roster first. Replace the names in `roster.json` with consented test players if you want the server to fetch results. For file mode the roster has to be updated when the match starts, so the client can distinguish it from a previous match.

```powershell
py -3.12 -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements-client.txt
Copy-Item companion.yaml.example companion.yaml
Copy-Item roster.example.json roster.json
$env:WT_COMPANION_TOKEN = 'replace-with-your-device-token'
$env:WT_COMPANION_LANG = 'en'
& .\.venv\Scripts\python.exe -m companion validate-roster roster.json
& .\.venv\Scripts\python.exe -m companion probe
& .\.venv\Scripts\python.exe -m companion run --config companion.yaml
```

The browser normally opens the local settings and diagnostics dashboard. If it does not, use the loopback link printed by the process. Enter a match, wait for the detected state, and open the remote match panel from the dashboard. Stay signed in on the correct site in that browser. The dashboard can override local OCR settings. The `reset-local-settings` subcommand removes its saved overrides.

### Enable OCR

Install the Windows OCR dependencies. Set `roster.provider: ocr` in `companion.yaml` and set `roster.ocr.battle.domain` to `air`, `ground`, or `naval`. Set `roster.ocr.battle.mode` to `arcade`, `historical`, or `simulation`, since the detection signal does not reliably identify the mode. With a package built for Windows, confirm the site address in its configuration and use the launcher to supply the device token and install dependencies.

```powershell
& .\.venv\Scripts\python.exe -m pip install -r requirements-ocr.txt
& .\.venv\Scripts\python.exe -m companion validate-ocr --config companion.yaml
& .\.venv\Scripts\python.exe -m companion run --config companion.yaml
```

- Start with the automatic monitor, resolution, UI scale and profile options. The repository's 2560×1600 layouts for 75% and 100% UI scaling are reference profiles. Other resolutions use derived geometry where the capture boxes fit. Verify the layout on your game and display before relying on it.
- Once the match is confirmed, keep the War Thunder window in the foreground and covering the physical monitor. Hold the configured scoreboard key, normally **Tab**. The client checks those conditions before grabbing the bounding rectangle of the nickname regions. It scores candidate layouts and waits for stable consecutive readings before submitting a roster. Releasing the key does not clear the most recently confirmed roster.
- If the game's scoreboard shows numeric player IDs, enable `roster.ocr.scoreboard_shows_userid`. Recognized IDs skip the nickname search. Uncertain rows can fall back to names.
- For a manual layout, use [ocr-calibration.example.yaml](ocr-calibration.example.yaml) as a starting point. Verify normalized coordinates for each row, set `calibrated: true` after checking the result, then set `roster.ocr.calibration_file` to the verified file. To capture a calibration image explicitly, run the following while the scoreboard is visible. This command saves the **whole selected display** locally, so close notifications and private windows first.

```powershell
& .\.venv\Scripts\python.exe -m companion capture-scoreboard --monitor 1 --output data/ocr-recordings/scoreboard.png --confirm-private-screen
```

The [reference calibration notes](calibrations/scoreboard-2560x1600-validation.md) explain the profile geometry. The launcher build script is [packaging/build_package.py](packaging/build_package.py). Building a Windows distribution requires PyInstaller and the Latin and Cyrillic RapidOCR models in the build environment. A source checkout can run the client with the PowerShell steps above. The Windows package includes guides in [Simplified Chinese](packaging/使用教程.txt), [English](packaging/Guide.en.txt) and [Russian](packaging/Guide.ru.txt).

## Access and privacy

- On the website, cached player records can be browsed by visitors. Looking up new or stale data from the website uses the fetch permissions of your website account. The instance stores game stats and player identifiers. Site passwords are hashed with Argon2 and session and device tokens are stored as hashes. Sign-in sessions also store a user-agent string and IP address.
- A live session has a server-assigned owner. The default `members` visibility allows every signed-in member to view it and see it in the active list. The owner can switch it to `private`. Opening a live URL requires a valid site login and appropriate visibility. The upload API uses a per-device token and can be used independently of the browser.
- The live server receives the submitted player names or IDs, team side, row number, roster confidence fields, match mode and domain, available map information, companion version, a local device identifier, and the summarized detection signals. The Companion does not upload screenshot pixels, screen coordinates, resolution or raw 8111 responses in the standard live flow. Real-time frames are not saved. Explicitly captured images, diagnostic recordings and local state files should stay private.
- The private batch-lookup API is a separate interface. It receives a battle scope and batches of nicknames rather than a live session's roster and device metadata. The calling process keeps the bearer token, polls the job, and deletes the job when done. See [the private lookup API reference](docs/private-lookup-api.md).
- Keep real `.env` files, `accounts.yaml`, `companion.yaml`, `token.txt`, database files, raw samples, logs and backup archives outside anything you publish. The Windows launcher can retain the device token in `token.txt`. Review the access and retention of server logs and backups before letting others submit rosters. Check the current game and service rules before enabling calls to the client backend or distributing a scoreboard tool.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| The website works but a player is missing | Sign in to allow upstream fetches and check that an enabled upstream account is configured. Verify the exact nickname or numeric ID. |
| Local login redirects back to the form | Confirm that the account exists. For a loopback HTTP-only development instance, check `WT_INSECURE_COOKIES`. For a real deployment, check HTTPS and cookies. |
| `probe` reports offline | Check that War Thunder is running on the same machine and try again after entering a match. Keep port 8111 on the game machine. |
| The match is detected but the roster stays empty | In file mode, update `roster.json` for the current match. In OCR mode, verify monitor selection, the foreground window, the configured key, the layout and OCR dependencies. |
| The client gets HTTP 401 on upload | Check the `WT_COMPANION_TOKEN` value in that process, the configured site origin, and whether the device token was revoked. |
| Live page missing or updates delayed | Sign in on the correct site, check the session's visibility, and configure the proxy to flush SSE. Use one Uvicorn worker. |
| No localization on a vehicle name or zero history | Apply the optional catalog and let the instance collect multiple snapshots. A missing catalog entry can appear as an internal vehicle key. |

## Checks and project layout

```bash
python -m pip install pytest httpx
python -m pytest -q
```

The suite checks parsing, ingestion, authentication, live sessions, the private lookup API and the Companion. The test suite can run without game credentials or recorded player responses. The HTTP interface exposes health at `/api/health` and schema documentation at `/api/docs`.

For a deployment smoke test, use a dedicated website account and device token. Supply `WT_COMPANION_TOKEN`, `WT_LIVE_SMOKE_USERNAME`, and `WT_LIVE_SMOKE_PASSWORD` privately and run `python tools/smoke_live.py --base-url https://stats.example.com` with your real origin. The script creates and ends an empty test session and checks authenticated access and SSE delivery.

| Path | Responsibility |
| --- | --- |
| `app/accounts/`, `app/gaijin/` | Upstream token management, account pooling and queries |
| `app/decode/`, `app/ingest/`, `sql/` | FAT BLK decoding, normalization and SQLite persistence |
| `app/web/`, `app/api/` | Website, account pages, live sessions and JSON APIs |
| `app/live/`, `app/lookup/` | Match processing and the independent batch lookup |
| `companion/`, `calibrations/`, `packaging/` | Local game detection, roster capture and Windows packaging |

## License

This project is licensed under the [GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE). You may freely use, self-host, and modify it; if you offer a modified version over a network or redistribute modified copies, you must make the corresponding source code available under the AGPL-3.0.

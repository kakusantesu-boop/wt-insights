# WT Insights · 水表鸡 — Self-Hosted War Thunder Statistics & Live Scoreboard Companion

[简体中文](README.md) · English · [Русский](README.ru.md)

![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)
![Python: 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)
![Stack: FastAPI + SQLite](https://img.shields.io/badge/Server-FastAPI%20%2B%20SQLite-199e70.svg)
![Companion: Windows + RapidOCR](https://img.shields.io/badge/Companion-Windows%20%2B%20RapidOCR-d95926.svg)
![Languages: 中文 | EN | RU](https://img.shields.io/badge/i18n-%E7%AE%80%E4%BD%93%E4%B8%AD%E6%96%87%20%7C%20EN%20%7C%20RU-6c5ce7.svg)

**WT Insights (水表鸡)** is a self-hosted **War Thunder statistics website and Windows live scoreboard companion** built for individual players and squadrons.

The server queries Gaijin's War Thunder client backend directly and decodes FAT BLK records without scraping third-party stats sites. It displays per-vehicle performance across Arcade (AB), Realistic (RB), and Simulator (SB) battles—including spawns, win rate, K/D, K/R, Silver Lions, experience, and modification progress—alongside a **BR × Nation heatmap**, **historical win-rate trends**, **head-to-head player comparisons**, and a **local leaderboard**. Paired with the **Windows Companion**, holding `Tab` during a match reads the scoreboard locally via RapidOCR (or a JSON file / numeric ID mode) and streams live team metrics and relative threat grades to your browser over SSE.

**Quick Navigation**: [Key Features](#key-features) · [Screenshots & Showcase](#screenshots--showcase) · [Architecture & How It Works](#architecture--how-it-works) · [Using the Website](#using-the-website) · [Starting the Server](#starting-the-server) · [Windows Companion Setup](#connect-the-windows-companion) · [Access & Privacy](#access-and-privacy) · [Troubleshooting](#troubleshooting) · [Checks & Layout](#checks-and-project-layout) · [License](#license)

---

## Key Features

| Area | Highlights |
| --- | --- |
| **Direct Protocol & Local Cache** | Fetches and decodes FAT BLK binary responses from the War Thunder client backend; includes pooled account rate limiting, token refresh, failure quarantine, and SQLite time-series snapshots (6-hour default TTL with background refresh). |
| **Rich Per-Vehicle Analytics** | Player overview with AB / RB / SB mode cards, class breakdown, nation ownership & elite rate, top vehicles, inline SVG win-rate trends, an interactive **BR × Nation heatmap** (K/D, Win Rate, Missions, K/R), and multi-facet vehicle table sorting/filtering. |
| **Live Scoreboard Companion** | Polls local `127.0.0.1:8111` telemetry on Windows to detect match start/end; captures both teams locally via RapidOCR while holding `Tab` (or JSON / numeric ID modes) and pushes real-time `S / A / B / C` relative threat tables over SSE. |
| **Compare & Local Leaderboard** | Side-by-side mode deltas and shared-vehicle comparisons on `/compare`; filterable local rankings by mode, vehicle, and minimum spawn count on `/leaderboard`. |
| **Native 3-Language UI & Themes** | Full **Simplified Chinese, English, and Russian** UI across both website and Companion dashboard (`?lang=zh-CN\|en\|ru`, cookie persistence, `WT_COMPANION_LANG`), plus dark-first and light themes. |
| **Clear Access & Privacy Controls** | Invite-only user registration, Argon2 password hashes, revocable per-device tokens (`wtd_`), and per-session `members` / `private` visibility lock. **No screenshot pixels are ever uploaded during standard live play.** |

---

## Screenshots & Showcase

> All screenshots below were captured from a local demo instance using **100% fictional players, squadrons, IDs, and synthetic statistics**. No real player data or live deployment details are shown.

### 1. Live Match Dashboard (`/live`)

Once a match is detected and the roster is captured, the server resolves player IDs, fills cache misses, computes heuristic `S / A / B / C` threat grades for the selected battle domain and mode, and streams updates to the browser over SSE with unified sorting, visibility lock controls, and an optional AI briefing section.

![Live Match Dashboard](docs/images/live-match-dashboard.png)

### 2. Player Overview & Win-Rate Trends (`/p/<userid>`)

Summarizes Arcade, Realistic, and Simulator win rate, K/D, K/R, and spawn share alongside class performance, nation ownership/elite completion bars, top vehicles, and an inline SVG win-rate trend chart built from collected snapshots.

![Player Overview and Win-Rate Trends](docs/images/player-overview.png)

### 3. BR × Nation Heatmap (`/p/<userid>#heatmap`)

Aggregates raw counters first before computing ratios across War Thunder's ±1.0 matchmaking BR bands and tech-tree nations. Switch seamlessly between **K/D**, **Win Rate** (diverging scale anchored at 50%), **Missions**, and **K/R** across AB, RB, and SB modes.

![BR x Nation Heatmap](docs/images/player-heatmap.png)

### 4. Per-Vehicle Records & Multi-Facet Filters (`/p/<userid>#vehicles`)

Search localized vehicle names or internal keys, expand multi-select filters for **Mode, Type, Rank, and Nation**, and sort any column—missions, spawns, win rate, kills, deaths, K/D, K/R, or Silver Lions—with client-side pagination.

![Per-Vehicle Records and Filters](docs/images/player-vehicles.png)

### 5. Head-to-Head Player Comparison (`/compare`)

Compare two numeric player IDs side by side with mode-level deltas and a dedicated **Shared Vehicles** table highlighting vehicles both players have played.

![Player Comparison and Shared Vehicles](docs/images/player-compare.png)

### 6. Windows Companion Local Diagnostics & OCR Dashboard

Runs strictly on loopback (`127.0.0.1`) to report `8111` telemetry health, recognized team counts, upload state, and a one-click jump to the live match panel—plus active OCR resolution/scale/profile readouts and local override settings with Chinese / English / Russian switching.

![Windows Companion Local Dashboard](docs/images/companion-dashboard.png)

---

## Architecture & How It Works

![WT Insights Dual-Pipeline Architecture](docs/images/architecture-overview.png)

### Player statistics

1. Searching by player ID opens that profile directly. A nickname search checks SQLite first; a signed-in visitor with fetch permission can also request upstream nickname prefix matches.
2. The server borrows a usable upstream account from its pool and obtains or reuses a JWT token. Upstream login enforces TLS certificate verification. The pool spaces requests globally and per account, refreshes tokens before expiry, and temporarily quarantines repeatedly failing accounts.
3. Statistics records come from Gaijin's War Thunder client backend. Because this project uses the game's client protocol, upstream changes, authentication failures, and rate limits can affect availability. Neither the website nor the Companion scrapes third-party statistics sites.
4. The decoder reads the FAT BLK binary, rebuilds the nested blocks, and extracts player, vehicle, mode, and modification records. Vehicle counters live under `userstat/<mode>/total/<vehicle>`, where `arcade`, `historical`, and `simulation` map to Arcade, Realistic, and Simulator battles.
5. The ingest layer batch-writes normalized records and snapshots to SQLite. Cached results power profiles, comparisons, charts, and the leaderboard. By default a snapshot stays fresh for six hours; a background task refreshes stale records while keeping the previous snapshot visible if a refresh fails.

The leaderboard ranks players already present in your database. Historical trend charts accumulate as your instance collects multiple snapshots over time. The optional vehicle catalog enriches internal vehicle keys with localized names, nations, types, ranks, and mode-specific battle ratings. The FAT BLK decoder follows the format documented by [wt_blk](https://github.com/Warthunder-Open-Source-Foundation/wt_blk), and the project builds on design ideas from [thunderinsights](https://github.com/djandDK/thunderinsights).

### Live matches

```text
War Thunder on Windows
  -> localhost:8111 signals
  -> Companion detects match start and end
  -> local JSON file or scoreboard OCR supplies both teams
  -> HTTPS uploads with device token (wtd_) to the live session API
  -> the server resolves IDs, refreshes cache misses and computes metrics
  -> the logged-in browser receives live updates over SSE
```

The local `8111` game endpoint supplies match detection signals while the roster comes from a separate source. Successive positive polls and departure grace periods handle brief interruptions such as respawns. Numeric IDs go straight to statistics lookup; nicknames check the local cache first and match normalized names against upstream prefix candidates, clearly surfacing unresolved or ambiguous rows.

The live panel combines historical aggregate metrics into a heuristic score and `S / A / B / C` grade for the selected battle domain and mode. Missing or low-sample players stay pending or unavailable. Grades summarize historical records only and cannot establish a player's current vehicle, tactical role, or match outcome. The live panel runs independently of any AI service; the separate `app/ai/` modules provide optional versioned prompts and structured output validation for OpenAI-compatible endpoints. Review your data-sharing policy and server settings before enabling model calls.

### Multilingual support

Both the website and the Companion dashboard support Simplified Chinese, English, and Russian. Pick a language in either UI or append `?lang=zh-CN`, `?lang=en`, or `?lang=ru` to the URL. The website inspects browser preferences on first visit and remembers your choice via cookie; the Companion launcher and CLI help also accept `WT_COMPANION_LANG`. Player nicknames remain as entered, and vehicle names depend on the installed catalog.

---

## Using the Website

- **Search & Profiles (`/`, `/p/<userid>`)**: Search by nickname or numeric ID on the home page. Switch between Overview, Heatmap, and Vehicles on a player profile; filter by mode, type, rank, and nation, and click column headings to sort. The BR heatmap requires the applied vehicle catalog. Win rate divides wins by missions (`wins + losses`), since multiple spawns can occur in one mission.
- **Comparison (`/compare`)**: Enter two numeric player IDs to see mode-level differences and compare vehicles both players have used.
- **Leaderboard (`/leaderboard`)**: Select a mode, set a minimum spawn count, and optionally filter by vehicle using data stored in your instance.
- **Live Matches & Account (`/live`, `/account`)**: Browse active matches you have permission to view on `/live`, and manage invite codes (admin), quotas, device tokens, and session history on `/account`.

---

## Starting the Server

The server uses Python 3.12, FastAPI, Uvicorn, and SQLite. Because live queues and rate limiters live in process memory, run **one Uvicorn worker** per instance and keep the data directory on persistent storage.

```bash
git clone https://github.com/kakusantesu-boop/wt-insights.git
cd wt-insights
```

### Local development

Run the commands below from the repository root to start an empty site in a virtual environment:

```bash
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python manage.py init-db
python -m uvicorn app.api.main:app --host 127.0.0.1 --port 8010 --workers 1
```

On Windows PowerShell use `py -3.12 -m venv .venv` and `& .\.venv\Scripts\python.exe` in place of `python`. Open `http://127.0.0.1:8010/` and verify `http://127.0.0.1:8010/api/health`. An empty instance starts without an upstream account. To test account sign-in locally, export `WT_ADMIN_USER` and `WT_ADMIN_PASSWORD` into the local server environment before startup (running Uvicorn directly does not load Compose's `.env`). For loopback-only local HTTP testing, set `WT_INSECURE_COOKIES=1`; production deployments should always use HTTPS and default secure cookies.

### Production with Docker Compose

1. Copy [accounts.yaml.example](accounts.yaml.example) to `accounts.yaml`. Add an upstream account you are authorized to use if you want live fetches. Client-protocol sign-in expects a JWT from the upstream login response and cannot complete an interactive 2FA challenge—keep multi-factor authentication enabled on your main account. For a read-only archive instance, set the file to `accounts: []`.
2. Before the first launch, set `WT_ADMIN_USER` and `WT_ADMIN_PASSWORD` in a protected deployment `.env` using a unique password. The server creates the administrator if that username does not exist yet; changing the environment variable later does not reset an existing password:

   ```dotenv
   WT_ADMIN_USER=site_admin
   WT_ADMIN_PASSWORD=replace-with-a-unique-password
   ```

3. Build, start, and verify the loopback health endpoint:

   ```bash
   docker compose up -d --build
   curl --fail http://127.0.0.1:8010/api/health
   docker compose logs --tail=100 api
   ```

4. Point your reverse proxy at `127.0.0.1:8010`, configure your domain and HTTPS, and keep Uvicorn bound to loopback only. For Caddy, adapt [deploy/Caddyfile.wt](deploy/Caddyfile.wt), matching your upstream port and keeping response buffering disabled for SSE.
5. Sign in at `/login` as the administrator. Create one-time invites on `/account` so regular users can register at `/register`. Issue and revoke per-device Companion tokens on `/account` (plaintext is shown only once).

Compose mounts `./data` for persistent SQLite and catalog storage and `./accounts.yaml` read-only. You can alternatively adapt the [systemd unit](deploy/wt-insights.service) for a dedicated OS user, installation path, and private environment file. Ensure the service and reverse proxy agree on the upstream port.

| Variable | Purpose |
| --- | --- |
| `WT_DB` | SQLite path for direct installations, default `data/wt.sqlite3` |
| `ACCOUNTS_FILE` | Upstream credential file, default `accounts.yaml` |
| `WT_TTL_HOURS` | Statistics cache freshness window, default 6 hours |
| `WT_DAILY_QUOTA` | Starting daily fetch quota for newly registered users |
| `WT_LIVE_RETENTION_DAYS` | Retention period for ended or inactive live sessions, default 7 days |
| `WT_LOOKUP_API_KEYS` | Optional client tokens for the separate private batch-lookup API |
| `API_PORT` | Host loopback port for Docker Compose, default 8010 |

Pass variables into the server process environment. With Compose, rely on the variables wired in [docker-compose.yml](docker-compose.yml) and explicitly add any extra variables needed. Website accounts and upstream game accounts are separate, and live session uploads require a device token.

### Import, refresh and back up data

Run management commands against the same database path used by the server, substituting a player ID you have permission to query for the illustrative `123456`:

```bash
python manage.py fetch 123456
python manage.py stats
python manage.py refresh --limit 40
python tools/build_catalog.py --download
python manage.py apply-catalog
python backup.py --keep 14
```

`fetch.py 123456 --top 20` prints a live record without writing to SQLite, and `manage.py import-sample` imports a local FAT BLK file. `tools/build_catalog.py --download` generates `data/vehicles.json`; run `apply-catalog` after importing players to enrich stored vehicles with localized names and BR metadata. `backup.py` uses SQLite's online backup API—store archives privately and verify restoration on a test instance.

---

## Connect the Windows Companion

1. Sign in to your site, visit `/account`, and generate a device token (`wtd_` prefix). Copy it immediately; revoke it from the same page if lost or compromised.
2. Open PowerShell in the repository root, copy the example config, and set `server.base_url` in `companion.yaml` to your site's HTTPS origin (`http://127.0.0.1:8010` is allowed for local-only testing).
3. Start with file roster mode: replace the names in `roster.json` with consented test players and update the file when a match begins so the client detects it as fresh for the current match.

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

The browser usually opens the local settings and diagnostics dashboard automatically (otherwise open the loopback URL printed in the console). Enter a match, wait for detection, and open the remote live panel from the dashboard while signed in on the target site. Settings saved from the local dashboard override YAML OCR options; run `reset-local-settings` to clear them.

### Enable OCR

Install OCR dependencies on the Windows gaming PC, set `roster.provider: ocr` in `companion.yaml`, and configure `roster.ocr.battle.domain` (`air`, `ground`, or `naval`) and `mode` (`arcade`, `historical`, or `simulation`), since port `8111` cannot reliably identify the game mode. With a packaged Windows build, verify the configured site address and supply the device token via the launcher.

```powershell
& .\.venv\Scripts\python.exe -m pip install -r requirements-ocr.txt
& .\.venv\Scripts\python.exe -m companion validate-ocr --config companion.yaml
& .\.venv\Scripts\python.exe -m companion run --config companion.yaml
```

- **Automatic geometry**: Start with automatic monitor, resolution, UI scale, and profile selection. Reference profiles cover 2560×1600 at 75% and 100% UI scale; other resolutions derive candidate layouts when all capture boxes fit on screen. Verify the chosen layout on your actual monitor.
- **In-match capture**: Once a match is confirmed, keep War Thunder in the foreground covering the physical monitor and hold the scoreboard key (default **Tab**). Companion captures only the bounding box around the nickname columns, scores candidate layouts, and waits for consecutive stable readings before uploading; releasing the key keeps the last confirmed roster intact.
- **Numeric IDs**: If the scoreboard displays numeric player IDs, enable `roster.ocr.scoreboard_shows_userid` so recognized IDs bypass nickname search while uncertain rows fall back to nicknames.
- **Manual calibration**: Start from [ocr-calibration.example.yaml](ocr-calibration.example.yaml), verify normalized row coordinates, set `calibrated: true`, and point `roster.ocr.calibration_file` to it. To capture a calibration image while the scoreboard is open, run the command below—note that it saves the **entire selected monitor** locally, so close private windows and notifications first:

```powershell
& .\.venv\Scripts\python.exe -m companion capture-scoreboard --monitor 1 --output data/ocr-recordings/scoreboard.png --confirm-private-screen
```

See [calibrations/scoreboard-2560x1600-validation.md](calibrations/scoreboard-2560x1600-validation.md) for layout geometry details. Windows packaging uses [packaging/build_package.py](packaging/build_package.py) (requires PyInstaller and Latin + Cyrillic RapidOCR models) and bundles user guides in [Simplified Chinese](packaging/使用教程.txt), [English](packaging/Guide.en.txt), and [Russian](packaging/Guide.ru.txt).

---

## Access and Privacy

- **Website & Credentials**: Visitors may browse cached records; fetching fresh or stale profiles uses the signed-in account's fetch permission and quota. Upstream fetches triggered with a device token, by Companion live matches or the private batch lookup API, count against the token owner's daily quota as well (administrators are not metered; nickname resolution only runs while quota remains and is not charged separately). Sign-in and registration are rate-limited per client IP, and password hashing runs with bounded concurrency. Site passwords use Argon2 hashes, session and device tokens are stored only as hashes, and sign-in sessions store IP address and User-Agent.
- **Live Session Ownership**: Every live session belongs to the user who issued its device token. Default `members` visibility lets signed-in members view active sessions; the owner can lock it to `private` at any time. Opening a live link requires a valid login and matching visibility, while uploads authenticate via per-device tokens.
- **Upload Data Boundary**: The live server receives submitted names or numeric IDs, team side, row number, OCR confidence, battle domain/mode, available map info, Companion version, local device ID, and summarized detection signals. **Standard live play never uploads screenshot pixels, screen coordinates, resolution, or raw `8111` payloads, and real-time frames are never saved.** Keep manual calibration images, recordings, and local state files private.
- **Private Batch-Lookup API**: Completely separate from live sessions. Clients hold a Bearer token, submit a battle scope and nickname batches, poll job progress, and delete the job once finished—without team, map, device, or screenshot fields. See [docs/private-lookup-api.md](docs/private-lookup-api.md).
- **Operational Hygiene**: Keep real `.env`, `accounts.yaml`, `companion.yaml`, `token.txt`, databases, raw samples, logs, and backups outside published files (the Windows launcher can store device tokens in `token.txt`). Review log/backup permissions and retention before sharing an instance, and check current game and service terms before querying the client backend or distributing a scoreboard tool.

---

## Troubleshooting

| Symptom | Check |
| --- | --- |
| The website works but a player is missing | Sign in with fetch permissions, verify an upstream account is enabled, and double-check the exact nickname or numeric ID. |
| Local login redirects back to the form | Confirm the account exists. Set `WT_INSECURE_COOKIES=1` for loopback-only HTTP dev; check HTTPS and secure cookies in production. |
| `probe` reports offline | Ensure War Thunder and Companion run on the same Windows PC and retry inside a match. Keep port `8111` local. |
| Match detected but roster stays empty | In file mode, update `roster.json` during the match. In OCR mode, check foreground window, scoreboard hotkey, monitor, layout, and OCR packages. |
| Client gets HTTP 401 on upload | Verify `WT_COMPANION_TOKEN` in that process, `server.base_url`, and whether the device token was revoked. |
| Live page missing or updates delayed | Sign in on the matching site, verify session visibility, disable proxy buffering for SSE, and run a single Uvicorn worker. |
| Internal vehicle keys or no history trend | Run `tools/build_catalog.py` and `manage.py apply-catalog`, and collect at least two snapshots over time for trend lines. |

---

## Checks and Project Layout

```bash
python -m pip install pytest httpx
python -m pytest -q
```

The test suite covers FAT BLK decoding, ingestion, authentication, privacy checks, live sessions, the private lookup API, and Companion—and runs without game credentials or recorded real player data. Health status is exposed at `/api/health` and OpenAPI docs at `/api/docs`.

For a post-deployment smoke test, supply `WT_COMPANION_TOKEN`, `WT_LIVE_SMOKE_USERNAME`, and `WT_LIVE_SMOKE_PASSWORD` privately for a dedicated test account and run `python tools/smoke_live.py --base-url https://stats.example.com` against your real origin to verify session lifecycle, authenticated reads, and SSE delivery.

| Path | Responsibility |
| --- | --- |
| `app/accounts/`, `app/gaijin/` | Upstream login, token lifecycle, account pooling, and client queries |
| `app/decode/`, `app/ingest/`, `sql/` | FAT BLK decoding, normalization, and SQLite schema/persistence |
| `app/web/`, `app/api/` | Multilingual website, account pages, live views, and JSON/SSE APIs |
| `app/live/`, `app/lookup/` | Live match scoring/state and independent private batch lookup |
| `app/ai/` | Optional versioned AI tactical briefing prompts and schema validation |
| `companion/`, `calibrations/`, `packaging/` | Local `8111` detection, scoreboard OCR, and Windows packaging |
| `docs/`, `tools/`, `tests/` | API docs, showcase visuals, catalog/smoke tools, and test suite |

---

## License

This project is licensed under the [GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE). You may freely use, self-host, and modify it; if you offer a modified version over a network or redistribute modified copies, you must make the corresponding source code available under the AGPL-3.0.

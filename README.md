# Revive

Revive brings a lost 2D game back from what survives of it: a YouTube
gameplay link, a description, a timestamped transcript, frames you own,
or a video file you own. It extracts a spec of the game rules (each rule
labeled with source and confidence), composes a playable browser revival
from safe mechanics modules, playtests every rule with deterministic bots,
publishes a fidelity score per rule, and saves the revival to your account
so you can reopen, remix, re-verify, or delete it. Rooms let other people
join by code over websockets, with bots filling the match.

No copyrighted assets are bundled. No YouTube video or audio is downloaded,
ever: a YouTube link is used only for public oEmbed metadata (title,
author, thumbnail URL). Uploaded video and frames are stored locally under
`data/uploads/`.

## How to run

Python 3 standard library, plus `ffmpeg`/`ffprobe` on PATH for uploaded
video frame extraction. Pillow is optional; without it frame analysis
falls back to ffmpeg PPM parsing in pure Python.

```bash
cd ~/workspace/revive-app
python3 server.py --port 8766
# open http://127.0.0.1:8766
```

Environment variables:

| Variable | Meaning |
| --- | --- |
| `PORT` | Port (default 8766, `--port` wins) |
| `HOST` | Bind host (default `127.0.0.1`; set `0.0.0.0` to deploy) |
| `REVIVE_DATA_DIR` | Data directory (default `./data`) |
| `REVIVE_DB` | SQLite path (default `$REVIVE_DATA_DIR/revive.db`) |
| `REVIVE_OFFLINE=1` | Skip oEmbed network fetch |
| `ANTHROPIC_API_KEY` | Optional. Enables vision spec from frames |
| `ANTHROPIC_VISION_MODEL` | Optional vision model (default `claude-haiku-5-5`) |
| `REVIVE_LLM_PROVIDER` | LLM provider name (default `anthropic`) |
| `REVIVE_DEV_OUTBOX=1` | Dev only: password reset / verify messages are written as JSON files to `data/outbox/` instead of email. Never enable in production |
| `RESEND_API_KEY` / `SMTP_HOST` | Optional future mail delivery; code path exists as a stub interface, local dev outbox is the default |

The key is read from the process environment or a local `.env` file
(see `.env.example`; a real `.env` is never committed), never hardcoded,
never printed, and never sent to the browser. `/api/health` reports only
`llm: {provider, configured, model}`. Check your setup without printing
secrets: `python3 scripts/check_llm.py` (exit 0 configured, 2 not).
The LLM call retries once on transient 5xx/timeout, validates the
structured JSON response, and a circuit breaker falls back to the
deterministic spec after repeated failures. No Muse API is needed.

`data/` holds the SQLite database, uploaded frames and videos, extracted
frame strips, and the synthetic fixture. It is runtime data, not source:
back it up if you care about saved revivals, delete it to start fresh.
The `.gitignore` excludes `data/`, `.env`, caches, and build artifacts.

## What is real end to end (phase 2)

1. **Ingest.** YouTube link parsed, public oEmbed metadata fetched with
   offline fallback. Transcript with `[MM:SS]` timestamps. Up to 6 frames
   you own (2 MB each, magic-byte checked). Or upload a video you own
   (mp4/webm/mov, 50 MB max, container magic checked, raw-body upload to
   `POST /api/upload-video`).
2. **Frame extraction and analysis.** Uploaded video is probed with
   ffprobe and up to 12 frames are extracted with ffmpeg at spaced
   timestamps. Deterministic analysis in code extracts a palette,
   brightness, and motion estimate; the palette is applied to the revival
   and shown as swatches. The frame strip is clickable. With
   `ANTHROPIC_API_KEY` set, extracted frames also go through Anthropic
   vision for spec rules; without a key the deterministic analysis and
   text spec stand, labeled as such.
3. **Spec.** Structured rules with category, timestamp citation, source,
   and confidence. Parameters parsed and clamped in code.
4. **Mechanics composition.** A safe mechanics DSL composes the game from
   15 modules: collect, avoid, chase, shoot, jump, race, snake growth,
   timer, lives, combo, powerup, patrol, hazards, keys/doors, boss.
   Config JSON is validated and clamped; no AI-generated code and no user
   JavaScript is ever executed. The four earlier templates are presets of
   the module engine. Unsupported mechanics (crafting, inventory,
   dialogue trees, trading, 3D, and similar) fail verification by name.
5. **Build.** The browser mechanics engine plays the composed game on
   canvas with bots, HUD, win/lose, remix, and the extracted palette.
6. **Playtest / verifier.** Deterministic seeded bot simulation in Python
   mirrors each module, including boss health, keys before doors, race
   checkpoints, snake growth, timer pressure, and combo. Fidelity and
   regression vs the previous run are computed in code.
7. **Persistence and accounts.** SQLite revivals, rules, runs, rooms,
   players, users, sessions. Guest account on first visit; email/password
   signup with PBKDF2 hashing claims guest revivals in place; login claims
   guest revivals too. Sessions are HttpOnly SameSite cookies, only token
   hashes stored. Signed-in users only see their own plus unowned legacy
   revivals. Delete account removes owned revivals and artifacts.
8. **Rooms.** RFC6455 websocket rooms implemented in Python stdlib:
   create or join by 6-character code over HTTP, then realtime
   position/score sync over `/ws/rooms/<code>`, host starts, bots fill
   to 4, remote players render in the game. Each human player gets a
   per-player secret (never listed in room state) required to start,
   update, or join the websocket. Polling endpoints remain as fallback
   and the UI badges the live transport.
9. **Live pipeline.** Ingest, frames, spec, mechanics, build, playtest,
   judge, fix stages with real elapsed times; async jobs pollable. Only
   demo catalog entries replay cached events, labeled demo.
10. **Synthetic fixture.** One click imports a clearly labeled fictional
    game generated locally with ffmpeg testsrc plus a synthetic
    transcript, so the full video pipeline demos offline with no
    copyrighted footage.

## Demo catalog

Six fictional demo games remain for browsing, clearly labeled and separate
from saved revivals. No entry claims to be a real revival.

## UI

Beamy blueprint design language: alternating near-black and warm
off-white sections, hairline rules, square corners, graph-paper textures,
isometric schematic SVG, electric lemon accent, mono uppercase eyebrows,
tight-tracked grotesque headings. Original Revive copy and illustrations
only; no Beamy text, logos, or assets.

## Architecture

```text
revive-app/
  server.py            HTTP + websocket server, JSON API, pipeline, jobs
  Dockerfile           Deployment image (ffmpeg included, nothing deployed)
  render.yaml          Deployment descriptor (nothing is deployed)
  revive/
    catalog.py         Six fictional demo games (labeled)
    pipeline.py        Demo events, stages/agents, YouTube id parsing
    ingest.py          oEmbed fetch, frame upload validation, transcripts
    video.py           Video validation, ffprobe, ffmpeg frames, palette/motion
    fixture.py         Synthetic offline demo video + transcript
    spec.py            Deterministic + vision spec extraction, clamping
    mechanics.py       Mechanics DSL: compose, validate, simulate, chips
    simulate.py        Template bot simulation (legacy verifier path)
    verifier.py        Fidelity scoring, regression check, replay log
    store.py           SQLite persistence + owner migration
    accounts.py        PBKDF2 accounts, sessions, guest claim, cookies
    rooms.py           Room state, bot fill, polling sync
    websocket.py       RFC6455 handshake and framing (stdlib)
    live_spec.py       Legacy description spec (compatibility)
  web/
    index.html         Single-page UI (catalog, saved, revive, game, account)
    styles.css         Beamy blueprint styles
    game.js            Original template games (window.ReviveGame)
    mechanics-engine.js Composed mechanics canvas engine (window.ReviveMechanics)
    pipeline.js        Event replay + job polling (window.RevivePipeline)
  tests/               Unit, JS harness, and API/websocket integration tests
  data/                Runtime: revive.db + uploads/ + fixtures/
```

Key API endpoints:

| Endpoint | What it does |
| --- | --- |
| `GET /api/health` | Status, stages, modules, websocket/accounts/video flags |
| `GET /api/auth/me?guest=1` | Current user, creating a guest session if needed |
| `POST /api/auth/guest` `/signup` `/login` `/logout` | Account lifecycle, session cookie |
| `DELETE /api/auth/account` | Delete account, owned revivals, artifacts |
| `GET /api/catalog`, `GET /api/revivals` | Demo catalog + your saved revivals |
| `GET/DELETE /api/revivals/<id>` | Open or delete a saved revival (owner-isolated) |
| `POST /api/revivals/<id>/verify` | Re-run mechanics bot verification |
| `POST /api/revive` | Real pipeline; `"async": true` for a pollable job |
| `POST /api/upload-video?filename=x.mp4` | Raw video upload, 50 MB max |
| `POST /api/fixture/import` | Import synthetic offline fixture revival |
| `POST /api/upload` | Upload one frame (base64 JSON) |
| `GET /uploads/...` | Serve stored frames, videos, extracted frame strips |
| `POST /api/remix` | Clamp remix/mechanics params; persist if revival given |
| `POST /api/rooms`, `/join`, `/start`, `/update` | Room lifecycle and polling sync |
| `GET /ws/rooms/<code>?player_id=...` | Websocket room sync (upgrade) |
| `GET /api/games/<id>`, `GET /api/demo-events` | Demo catalog (cached, labeled) |

## Tests

```bash
cd ~/workspace/revive-app
python3 -m unittest discover -s tests -v
node --check web/game.js && node --check web/mechanics-engine.js && node --check web/pipeline.js
```

## Deployment readiness

`Dockerfile` (python slim plus ffmpeg) and `render.yaml` are files only;
no repo was created and nothing is deployed. To deploy later: build the
image, set `HOST=0.0.0.0`, attach a persistent volume at `/app/data` for
the database and uploads, terminate TLS in front (session cookie gains
Secure behind `X-Forwarded-Proto: https`, websocket upgrades must be
proxied), and set `ANTHROPIC_API_KEY` in the platform dashboard if you
want vision spec.

## Phase 3: production hardening

- **Accounts complete.** Password reset and email verification with
  hashed, expiring, single-use tokens. In local dev, messages land in
  `data/outbox/` when `REVIVE_DEV_OUTBOX=1` (tokens appear only there,
  never in API responses). Auth endpoints are rate limited per IP and
  per account with a lockout message; the account panel lists sessions
  and can revoke other sessions.
- **Matchmaking and anti-cheat.** Queue by template and mode from the
  game page: two waiting humans are paired into a room, a solo player
  gets a bot-filled room after a short wait. Room updates are validated
  server-side (max speed, bounds, score increments, monotonic
  timestamps, update rate); teleports and score spoofs are flagged,
  logged to `anticheat_log`, and repeat offenders are frozen and shown
  flagged. Presence heartbeat and idle room cleanup included.
- **Performance.** Saved revival and run lists paginate
  (`?limit=&offset=`, with totals), DB indexes on owner/updated,
  runs, and players, gzip plus ETag/Cache-Control for static assets,
  and `GET /api/admin/perf` (localhost only) reports query timing.
  Load smoke: `python3 scripts/load_smoke.py --base-url http://127.0.0.1:8766`.
- **Data safety.** Export any saved revival as a JSON download from its
  game page; import a revival JSON from the Saved section (validated,
  clamped, new id, owned by the importer). Backup:
  `python3 scripts/backup_data.py --data-dir data` writes a timestamped
  folder with a hash manifest under `data/backups/`; verify a backup
  without restoring: `python3 scripts/backup_data.py --verify data/backups/<stamp>`.

## Limitations

Honest scope:

- **No YouTube downloading or watching.** YouTube is oEmbed metadata
  only. Video analysis applies to files you upload. Without a key, spec
  extraction is deterministic keyword/number parsing plus frame palette
  and motion; it can miss mechanics the text and frames do not show.
  Vision spec needs a server Anthropic key and was mocked in tests.
- **Composed modules, not arbitrary generation.** Fifteen mechanics
  modules cover a wide 2D arcade space, and objective modules compose
  with AND. Mechanics outside the module set fail by name.
- **Bot verification is a simulation.** It mirrors module rules in
  Python; fidelity measures module coverage of the extracted spec, not
  pixel-level sameness to the original.
- **Rooms are casual.** Websocket sync with polling fallback, bots fill,
  anyone with the code can join as a new player, but cannot impersonate
  an existing player without their secret. Phase 3 adds matchmaking and
  basic server-side anti-cheat validation, but no anti-cheat ML, no
  ranked play, single-server SQLite.
- **Accounts are local.** Email/password and guest only, no external
  auth. Phase 3 adds password reset and email verification, but locally
  delivery is the dev outbox file, not real email, unless a Resend/SMTP
  mailer is configured and its delivery code is completed. Anonymous visitors
  can read unowned legacy revivals only; owned revivals require the
  owning session. Basic per-IP rate limits guard auth, uploads, and
  fixture imports.
- **Demo catalog is fictional** and labeled, separate from saved
  revivals. The synthetic fixture is generated test-pattern footage, not
  a real game.

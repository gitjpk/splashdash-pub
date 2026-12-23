# Splashdash

🇫🇷 [Version française](README.fr.md)

Web dashboard to monitor the performance of the **Splash** inference engine
(`incoai/splash`): throughput, TTFT, request history, comparison by dimension
(prompt size, protocol, period…), system status (RAM, GPU) and live engine state.

Same architecture as `lmdashboard` (LM Studio dashboard), adapted to Splash:

- **Splash** exposes its runtime on `127.0.0.1:8070` (loopback only, API-key
  `Bearer` auth — `/status`, `/metrics`, `/v1/models`, `/health`, `/ready`).
- **splashdash** (this repo) serves the UI + JSON API on port **8090** (bind
  `0.0.0.0`, so reachable on the LAN) and aggregates:
  - the per-request history reconstructed from `~/Library/Logs/Splash/server.log`
    (a collector following the file continuously by byte offset);
  - local system status (`vm_stat`, `sysctl`, `ioreg` for the GPU);
  - the models served (`GET /v1/models` + `GET /ready` on Splash).

Splash exposes its runtime on `127.0.0.1:8070` (see the API table below for the
endpoints used); the log format and its limits are described under
**Data sources**.

## Screenshots

Real screenshots of the dashboard (UI shown in English; the language can be switched in
**⚙ Settings**). No key or personal data appears in them.

**Overview** — historical KPIs, live Splash engine state, TTFT breakdown, KV cache,
model memory, GPU and system RAM.

![Dashboard overview](docs/screenshots/en/01-overview.png)

**History** — paginated request table, period/protocol filters and search.

![Request history](docs/screenshots/en/02-history.png)

**Charts** — 6 synchronized time series (zoom, 1 h / 24 h / 7 d / 30 d / All presets).

![Charts](docs/screenshots/en/03-charts.png)

**Comparison** — comparison by dimension (here by prompt size).

![Comparison](docs/screenshots/en/04-compare.png)

**Settings** — UI language and optional key rotation at startup.

![Settings menu](docs/screenshots/en/05-settings.png)

## Features (4 views)

- **Overview**: 5 historical KPIs (requests, current throughput, average TTFT,
  average duration, average throughput) filterable by **period** (All / 1 h /
  24 h / 7 d / 30 d) + live Splash blocks (active requests and phases, engine
  state: phase / `transport.restarts` / GPU share / thermal, TTFT decomposition
  `ttft_parts_ms` p50 & p95 as a stacked bar, decode gaps p50/p95/p99 + ITL,
  KV hit rate for requests & tokens, model memory current/peak/limit, GPU % and
  system RAM) — auto-refresh every 10 s.
- **History**: paginated request table, filterable by **period** and by
  **protocol** (dialect), full-text search (debounced), expandable detail
  (meta: source, dialect, cached tokens, effort, reuse, HTTP, streamed,
  thinking, tools, user-agent; TTFT decomposition; prompt and response) —
  Splash columns: endpoint, in/out tokens, TTFT, duration, tok/s, stop_reason.
  The list truncates prompt/response to 2048 characters; full detail comes from
  `GET /api/requests/<id>`.
- **Charts**: 6 time series from `metrics_samples` (/status poll every 1.5 s) —
  throughput (cumulative decode + interval), active requests (total / prefill /
  decode), memory (current / peak / KV allocated), KV hit rate (requests /
  tokens, 0–100 % scale), decode gaps (p50 / p95 / p99), TTFT (p50 / p95 / own
  prefill p50) — **multi-series**, clickable legend per chart, **zoomable**
  (wheel, drag-select, double-click to reset, 1 h / 24 h / 7 d / 30 d / All
  presets, synchronized zoom, tooltip) and **full screen** per chart.
- **Comparison**: **comparison by dimension** (Splash serves a single model, so
  lmdashboard's per-model comparison is meaningless) — prompt size (< 1k,
  1k–16k, 16k–64k, ≥ 64k), protocol/dialect (Anthropic Messages vs OpenAI
  Chat), period (day), endpoint, stop_reason or recording source; columns:
  requests, avg/min/max t/s, average TTFT, avg/max duration, average prompt and
  completion, total tokens.
- **Languages**: French, English, Spanish, Italian, German (⚙ Settings menu;
  choice stored in `localStorage`).

### Comparison choice

Splash exposes **a single model** (`meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K`):
the lmdashboard Comparison view (per model) had only one row. It now compares
requests **by dimension** via `GET /api/compare?by=<dim>` (server-side SQL
aggregation, `dim` validated against an allowlist):

| `by` | What it answers |
| --- | --- |
| `prompt_size` (default) | cost of a large prompt: TTFT and throughput by input size |
| `dialect` | Anthropic Messages vs OpenAI Chat protocol (throughput, TTFT, duration) |
| `period` | evolution by day |
| `endpoint` | split by route (`/v1/messages`, `/v1/chat/completions`, `POST …` errors) |
| `stop_reason` | `done` / `end_turn` / `length` / `max_tokens` / `error` |
| `source` | Splash log rows (`splash_log`) vs proxy-seen (`proxy`, `proxy+log`) |

The historical behaviour (`GET /api/compare` without `by` → per-model
aggregates) is preserved.

## Installation

No external dependencies — Python 3.9+ (stdlib only), SQLite, inline
HTML/CSS/JS UI with no build step. Install on the Mac running Splash.

```bash
cd ~/Projects/splashdash
./start.sh          # foreground
./restart.sh        # clean background restart + health-check
```

### launchd service (recommended)

```bash
mkdir -p ~/Library/LaunchAgents
agent="$HOME/Library/LaunchAgents/local.splashdash.plist"
cp local.splashdash.plist "$agent"
plutil -replace ProgramArguments.2 -string "$PWD/server.py" "$agent"
plutil -replace WorkingDirectory -string "$PWD" "$agent"
launchctl bootstrap "gui/$(id -u)" "$agent"
# restart / stop
launchctl kickstart -k gui/$(id -u)/local.splashdash
launchctl bootout gui/$(id -u)/local.splashdash
```

The `local.splashdash` LaunchAgent starts at login (`RunAtLoad`) and restarts
the server on crash (`KeepAlive`, `ThrottleInterval` 10 s). It runs
`/usr/bin/python3 -u` with the absolute path to `server.py` and the repository
root as its working directory. Log: `/tmp/splashdash.log` (`Umask 077`).

`./restart.sh` detects the LaunchAgent and goes through
`launchctl kickstart -k`; otherwise it manages the nohup instance (PID in
`/tmp/splashdash.pid`, log in `/tmp/splashdash.log`). Either way it first runs
`./check.sh`, then waits for `/api/summary` to answer 200 (authenticated with
the key from `~/.splashdash/key`).

> Run the `plutil` commands from the repository root to set both paths in the installed copy.

## Access

Open `http://localhost:8090` (on the LAN: `http://<host>:8090`). The bind is
`0.0.0.0` for the LAN; do not expose this port on the Internet (the key stays
on the local network).

```bash
cat ~/.splashdash/key                                        # dashboard key (persistent by default)
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8090/api/summary            # 401 without key
curl -s -H "Authorization: Bearer $(cat ~/.splashdash/key)" http://127.0.0.1:8090/api/summary  # 200
```

Use the login form: a key in the URL may remain in browser history.

## Authentication (persistent key, opt-in rotation)

The dashboard is protected by a **persistent key by default**
(`secrets.token_urlsafe(24)`): it is kept in `~/.splashdash/key` and reused on
every start, so sessions (session cookie) survive a restart. Rotation on start
is an **option**: `rotate_on_start: true` in `~/.splashdash/config.json`
(0600, directory 0700), also settable from the UI **Settings** menu (toggle
"Rotate key on start", persisted via `GET`/`POST /api/settings`). With
rotation enabled, every restart regenerates the key and invalidates all
sessions. To rotate the key without enabling the option: delete
`~/.splashdash/key` and restart.

- Key written to `~/.splashdash/key` (chmod 600, atomically rewritten on every
  start to reflect the current key, **never deleted on shutdown**):
  `cat ~/.splashdash/key`. **The key is never printed in the log**:
  `/tmp/splashdash.log` shows the key file path, not its contents.
- The `/tmp/splashdash.log` file is mode **0600**: `Umask 077` in the plist,
  `umask 077` in `restart.sh`, plus a `chmod 0600` on every start by `server.py`.
- Browser: `GET /?key=…` sets a session cookie (HMAC-SHA256 of the key,
  `HttpOnly`, `SameSite=Lax`) valid as long as the key does not change
  (rotation); otherwise `GET /login` or the login overlay (401) and
  `POST /api/login {key}`. "Log out" button → `POST /api/logout`. Invalid key
  in the magic link → HTML login page "Clé invalide." (`401`); locked IP →
  same page (`429`).
- API clients: `Authorization: Bearer <key>` (e.g. curl, agents).
- Brute-force protection (in-memory, per IP, under lock): **5 failures** in
  60 s → 429 for 30 s (the 5th failure locks; failures 1–4 return 401);
  expired entries are purged.
- Request bodies (`POST /api/login`) capped at 64 KiB: non-integer, negative
  or oversized `Content-Length` → `400 {"error": "bad body"}`.
- Security headers on **all** responses (HTML, JSON, static files, `302`,
  `401`, `204`, `404`) via a single `end_headers()` in `server.py`:
  `Content-Security-Policy` (`default-src 'none'`, inline allowed for the
  front-end script/style and `/login`, no third parties),
  `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
  `Referrer-Policy: no-referrer`.

### Splash API key (different from the dashboard key)

The dashboard needs Splash's API key to query `127.0.0.1:8070`
(`/v1/models`, `/ready`, `/status`):

- read from `~/.splashdash/splash.key` (chmod 600, **outside the repo**);
- missing or rejected → `/api/models/loaded` returns an empty list, never an error;
- if the key is regenerated in the Splash app ("Set an API key"), update the file.

## Pre-restart verification

`./check.sh` (run automatically by `restart.sh`):

1. `python3 -m py_compile` on `server.py`, `collector.py`, `collector_splash.py`,
   `proxy_recorder.py`, `store.py`, `system.py`
2. the 7 unit-test suites: `tests/test_proxy_parse.py`,
   `tests/test_proxy_bounds.py`, `tests/test_store.py`, `tests/test_collector.py`,
   `tests/test_login_lock.py`, `tests/test_robustness.py`, `tests/test_api_key.py`
3. syntax of the inline `<script>` in `static/index.html`, checked via JavaScriptCore
   (`osascript -l JavaScript`, `new Function()` — parse only, no Node needed)

## Data and paths

| What | Path |
| --- | --- |
| SQLite database (history) | `~/.splashdash/history.db` (WAL) |
| Dashboard key | `~/.splashdash/key` (0600, persistent by default) |
| Dashboard config | `~/.splashdash/config.json` (0600, `rotate_on_start`) |
| Splash API key | `~/.splashdash/splash.key` (0600) |
| Source log (Splash) | `~/Library/Logs/Splash/server.log` (append-only, followed by byte offset) |
| Dashboard log | `/tmp/splashdash.log` (0600) |
| PID (nohup mode) | `/tmp/splashdash.pid` |
| LaunchAgent | `~/Library/LaunchAgents/local.splashdash.plist` |
| UI/API port | `8090` (bind `0.0.0.0`) |
| Recording proxy | `127.0.0.1:8071` → `127.0.0.1:8070` |

## Architecture

```
splashdash/
├── server.py            # HTTP server + JSON API (stdlib), persistent-key auth + cookie
├── collector.py         # follows ~/Library/Logs/Splash/server.log (persistent offset) → SQLite
├── collector_splash.py  # polls GET /status every 1.5 s → metrics_samples table (deltas)
├── proxy_recorder.py    # recording proxy 127.0.0.1:8071 → 127.0.0.1:8070 (SSE, 2 dialects)
├── store.py             # SQLite persistence (~/.splashdash/history.db)
├── system.py            # system stats (RAM, GPU via ioreg) + models served by Splash
├── static/
│   └── index.html       # web UI (embedded CSS/JS, no build)
├── tests/               # 7 unit-test suites (see check.sh)
├── start.sh             # foreground launcher
├── restart.sh           # clean restart (launchd or nohup) + health-check
├── check.sh             # pre-flight: py_compile + tests + JS syntax
├── local.splashdash.plist  # LaunchAgent (RunAtLoad, KeepAlive)
├── README.md            # English documentation (default)
├── README.fr.md         # French documentation
├── LICENSE              # MIT license
└── docs/screenshots/    # UI screenshots (README, en/ and fr/)
```

## Data sources

- **Per-request history**: `~/Library/Logs/Splash/server.log`, lines
  `── Starting`, `Started`, `TTFT of request`, `Done`, `Cancelled`, `Error`,
  joined on `(generation, request id)` (ids restart at 1 on each `Starting`).
  Limits: no date in the log (only `HH:MM:SS`, date anchored by the `── Starting`
  line), no rotation (increasing-offset reading), no stored prompt or response
  (`prompt`/`response` stay empty), no client dialect except in `Error` lines.
- **System**: `vm_stat`, `sysctl -n hw.memsize`, `ioreg -r -d 1 -w 0 -c IOAccelerator`
  (Device Utilization %), 3 s in-memory cache.
- **Models**: `GET http://127.0.0.1:8070/v1/models` and `/ready` with the
  `~/.splashdash/splash.key` key (3 s cache).
- **Engine telemetry**: `collector_splash.py` queries
  `GET http://127.0.0.1:8070/status` every 1.5 s (2.5 s timeout, exponential
  backoff capped at 30 s, `Authorization: Bearer <key>` + `x-api-key` headers,
  key re-read on every tick). "since engine start" counters are stored as
  **deltas** (`*_delta`); instant gauges (engine throughput, hit rates, memory
  bytes, TTFT/gap percentiles) are stored as-is. `metrics_samples` table
  (~57,600 rows/day, 14-day retention, purge every 256 inserts). An engine
  restart (`instance.started_at` changes or a counter goes backwards) sets
  `engine_restart=1` and rebases the baseline. A `/status` failure writes a
  `splash_up=0` sample with `error` so charts show the gap instead of lying.
  Collector state (status, last ok, error, sample count) is exposed in
  `/api/summary` (key `splash`) and `/api/splash`.
- **Rich per-request history (recording proxy, optional)**: `proxy_recorder.py`
  listens on `127.0.0.1:8071` and transparently relays to Splash
  `127.0.0.1:8070` (SSE streaming chunk by chunk, headers copied, both dialects:
  **Anthropic Messages** `POST /v1/messages` and **OpenAI** Chat
  `/v1/chat/completions`, `/v1/completions`, `/v1/responses`, plus
  `GET /v1/models`, `/status`, `/metrics`). For each inference request it
  records in `requests`: `ts_start`/`ts_end`, `endpoint`, `dialect`, `model`,
  `prompt`/`response` (truncated to 200 KiB), `prompt_tokens`/`cached_tokens`/
  `completion_tokens`/`total_tokens` (protocol usage: Anthropic
  `usage.input_tokens` + `cache_read_input_tokens`/`output_tokens`, OpenAI
  `usage.prompt_tokens`/`completion_tokens`, falling back to `timings` when
  `stream_options.include_usage` is missing), `ttft_sec` (time to first SSE
  delta, or `timings.prompt_ms`), `total_time_sec`, `tokens_per_second`,
  `stop_reason` (`end_turn`, `length`, `stop`, `tool_use`…), `thinking`/
  `thinking_tokens`, `user_agent`, `http_status`, `streamed`. HTTP errors
  (401, unknown-model 404) are recorded too (`stop_reason='error'`,
  `error_code`).
  **Merging**: a Splash log row and a proxy row describing the same call (same
  tokens, within ±5 s) are merged into a single `source='proxy+log'` row
  (timings/effort/id from the log, prompt/response/dialect/stop_reason from the
  proxy), in either order (log first or proxy first); `source` is `splash_log`,
  `proxy` or `proxy+log`. Idempotent dedup by `log_hash` / `proxy_hash`.
  The proxy is **optional**: without it, history keeps being fed by the log
  alone (no prompt/response or dialect). Disable with `SPLASHDASH_PROXY=0`
  (configurable ports: `SPLASHDASH_PROXY_HOST`/`_PORT`,
  `SPLASHDASH_UPSTREAM_HOST`/`_PORT`, `SPLASHDASH_PROXY_MAX_CONCURRENT`).
  **Limits (memory / threads)**: incoming request body read fully then relayed,
  max **32 MiB** (`MAX_REQUEST_BODY`, beyond → `413` before any relay — for
  `Content-Length` as well as `Transfer-Encoding: chunked`); non-stream
  responses buffered for parsing max **8 MiB** (`MAX_JSON_PARSE`, beyond the
  response is relayed fully without accumulation — recording keeps the status
  but not the usage); upstream headers max **120 s**, then a **120 s per-chunk
  inactivity** timeout (no global bound: a long but regular generation is not
  cut); **16 concurrent connections** max (`SPLASHDASH_PROXY_MAX_CONCURRENT`,
  1–64, beyond → `503`). SSE streaming is never accumulated in RAM.

### Pointing a client at the recording proxy

Simply replace the client's `base_url` with `http://127.0.0.1:8071` — the
Splash API key (`~/.splashdash/splash.key`) passes through unchanged, nothing
else to change.

```bash
# Anthropic Messages (curl)
curl -s http://127.0.0.1:8071/v1/messages \
  -H "x-api-key: $(cat ~/.splashdash/splash.key)" -H 'content-type: application/json' \
  -d '{"model":"<model>","max_tokens":64,"stream":true,
       "messages":[{"role":"user","content":"Hello"}]}'

# OpenAI Chat (curl) — stream_options.include_usage gives exact usage in SSE
curl -s http://127.0.0.1:8071/v1/chat/completions \
  -H "authorization: Bearer $(cat ~/.splashdash/splash.key)" -H 'content-type: application/json' \
  -d '{"model":"<model>","stream":true,"stream_options":{"include_usage":true},
       "messages":[{"role":"user","content":"Hello"}]}'
```

```python
# Anthropic SDK
client = anthropic.Anthropic(base_url="http://127.0.0.1:8071", api_key=KEY)
# OpenAI SDK
client = openai.OpenAI(base_url="http://127.0.0.1:8071/v1", api_key=KEY)
```

Direct `127.0.0.1:8070` still works: the request then appears via the log
(`source='splash_log'`, no prompt/response or dialect).

## API (authentication required: session cookie or `Authorization: Bearer <key>`)

- `GET /api/summary?model=&since=&until=` — global summary (or restricted to a
  model; the response then contains `"model"`). `since`/`until` (epoch seconds,
  bounds on `ts_end`) filter KPIs by period — this is the Overview period
  filter. The response also contains `splash` (live engine state), `sources`
  (split by source/dialect/endpoint/stop_reason) and `proxy` (recording-proxy
  state).
- `GET /api/models` — models seen in history (name + request count)
- `GET /api/requests?model=&source=&endpoint=&dialect=&limit=&offset=&since=&until=&q=` —
  paginated history (`since`/`until` in epoch seconds, `q` = literal search on
  `prompt`/`response`/`error_code`, `%`/`_` wildcards escaped; `limit` ∈ [1, 500],
  default 100; `offset` ≥ 0; `source` ∈ `proxy` | `splash_log` | `proxy+log`) →
  `{total, count, limit, offset, rows}` (prompt/response truncated to 2048
  characters in the list)
- `GET /api/requests/<id>` — full request detail (untruncated prompt/response);
  non-numeric `id` → `400 {"error": "bad id"}`, missing → 404
- `GET /api/series?model=&limit=` — time series for charts (`limit` ∈ [1, 500], default 50)
- `GET /api/splash` — live engine state alone (last normalized `/status` + collector state)
- `GET /api/proxy` — recording-proxy state (port, upstream, listening, recorded
  request count, errors, last recording, bounds/timeouts) + `sources`
- `GET /api/series/metrics?since=&until=&limit=` (alias `/api/metrics/series`) —
  most recent `metrics_samples`, in increasing chronological order
  (`limit` ∈ [1, 5000], default 300; `since`/`until` in epoch seconds) →
  `{collector, count, first_ts, last_ts, total_samples, rows}`
- Invalid query-string parameter (non-numeric or out of bounds):
  `400 {"error": "bad <param>"}`
- `GET /api/compare?by=<dim>` — comparison by dimension (`prompt_size` |
  `dialect` | `period` | `endpoint` | `stop_reason` | `source`) →
  `{by, groups: [{group, requests, avg_tps, min_tps, max_tps, avg_ttft,
  avg_duration, max_duration, avg_prompt, avg_completion, total_tokens}]}`;
  without `by`: historical behaviour (per-model statistics); unknown `by` →
  `400 {"error": "bad by"}`
- `GET /api/system` — RAM, GPU and served models (3 s in-memory cache)
- `GET /api/models/loaded` — served models only (same 3 s cache)
- `POST /api/login` (`{"key": "…"}`) — sets the session cookie;
  `POST /api/logout` — clears it
- `GET /api/settings` — `{"rotate_on_start": bool}`; `POST /api/settings`
  (`{"rotate_on_start": bool}`, otherwise `400`) — writes
  `~/.splashdash/config.json` (takes effect at next restart)
- Without a session: `401 {"error": "unauthorized"}` on `/api/*`, `302 /login`
  redirect for pages
- `HEAD` is accepted on all routes (same statuses and headers as `GET`, no body)

## Notes

- The `prompt` and `response` columns are only filled by the recording proxy
  (truncated to 200 KiB); log-only Splash rows leave them empty.
- Hash deduplication (`log_hash` for the log, `proxy_hash` for the proxy) makes
  ingestion idempotent (a restart creates no duplicates); log ⇄ proxy merging
  happens on identical usage tokens within ±5 s of `ts_start`.
- Columns added by card 3 (automatic `ALTER TABLE ADD COLUMN` migration on
  startup on an existing database): `endpoint`, `user_agent`, `http_status`,
  `streamed`, `thinking_tokens`, `merged`, `log_hash`, `proxy_hash`.
- Collector state (offset, inode, generation, current model, last timestamp,
  line number) is persisted in the database `meta` table.
- If you move the repository, update the LaunchAgent paths and reload it.

## License

Released under the **[MIT License](LICENSE)**: free to reuse, modify and redistribute,
including commercially, provided the copyright notice and license text are kept
(see `LICENSE`).

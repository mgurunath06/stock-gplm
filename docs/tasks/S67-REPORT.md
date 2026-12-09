# S67 report — web reliability (2026-12-09)

Implemented parts A–F without starting/stopping services, opening the APPDATA event database, using git, or editing the protected owner files.

## A. API process structure

- `src/stock_gplm/app/eventlog.py`
  - `EventLog(..., read_only=True)` opens SQLite with `mode=ro` and `query_only`.
  - `ThreadLocalEventLog` gives each HTTP thread its own read-only WAL connection while routing mutations through the existing serialized writer.
- `src/stock_gplm/app/api/__main__.py`
  - `run_worker_loop` runs `ApiWorker` in a daemon thread on its own `EventLog` connection.
  - Every worker cycle is exception-contained and records `worker_last_ok_at` / `worker_last_error` in API process status.
  - Invalid request sizes and handler failures return JSON rather than an HTML/empty failure.
- `src/stock_gplm/app/api/handlers.py`
  - `handle` has the process-wide catch-all `{error, where}` JSON 500 boundary and logs exceptions.
  - `/api/v1/today` and `/api/v1/strategies` use a five-second single-flight cache keyed by the query string.
  - Added unauthenticated, database-free `GET /api/v1/ping`.
  - Both `/api/v1/processes` and `/api/v1/processes/` work.
- `src/stock_gplm/app/api/reliability.py`
  - `SingleFlightCache` shares one in-progress computation across identical concurrent requests.
- `src/stock_gplm/app/api/openapi.json`
  - Documents `/api/v1/ping`.

## B. Live updates

- `src/stock_gplm/app/api/handlers.py`
  - The live `/api/v1/events` path selects only signal, alert, outcome, decision/status notes and process-status changes.
  - Bar, bar-correction and bar-conflict events and payloads are excluded.
  - Results are compact `{seq, kind, symbol?, strategy?}`, capped at 500, and long-poll for up to 25 seconds.
  - The paged Health event-ledger endpoint remains available when `page`, `page_size` or `kind` is supplied.
- `src/stock_gplm/app/eventlog.py`
  - Process-status events now state whether the lifecycle state changed, allowing heartbeat-only rows to be excluded from live UI notifications.
- `today.html`, `stock.html`, `health.html`
  - Long-poll reconnect is immediate after a normal response and five seconds after an error.
  - Relevant events are coalesced to no more than one data reload per ten seconds.

## C. Honest UI status

- Added `src/stock_gplm/app/static/reliability.js` and served it at `/app/reliability.js`.
  - Classifies timeout, authentication, network/tunnel, and server errors separately.
  - Uses 20-second timeouts for Today/Strategies and 10 seconds for other requests.
- `today.html`, `strategies.html`, `stock.html`, `health.html`
  - Preserve last-good data after a refresh failure.
  - Show an as-of time and stale state/message.
  - Retry with bounded exponential backoff from two to thirty seconds.
  - Today and Strategies also restore their last browser snapshot after a reload.

## D. Live readiness

- `src/stock_gplm/app/api/reliability.py:live_readiness`
  - Computes readiness for `/today` and `/health` from current Kite authentication, WebSocket/tick age, latest 1-minute bar, engine state/cursor lag, open gaps, API worker state, and H: free space.
  - Applies market-hours red/amber/green rules and returns ordered reasons plus the worst reason as the pill message.
  - Production does not use a stored readiness record. A stored-record fallback remains only for immutable legacy handler test doubles that cannot expose process status.

## E. Supervisor and uptime

- `src/stock_gplm/app/supervisor.py`
  - `SupervisorInstance` supplies an atomic single-instance lease, persists child PIDs, and terminates recorded orphan children before a replacement supervisor starts.
- `src/stock_gplm/app/cli.py:cmd_supervise`
  - Acquires/releases the lease and refreshes the child-PID inventory.
- `src/stock_gplm/app/api/reliability.py`
  - The API appends one `ok`/`degraded` JSON line per worker minute to `state/uptime/YYYY-MM-DD.log`.
  - Health returns availability percentages for 09:00–15:45 over today and the preceding six days.
- `health.html`
  - Displays the seven-day web-availability cards.

## F. Tests and verification

- `tests/test_s67_reliability.py`
  - JSON catch-all and unauthenticated ping.
  - Compact event filtering with no bar payload.
  - Single-flight concurrency.
  - WAL read response during an open writer transaction.
  - Green/amber/red readiness cases.
  - Worker crash containment and recovery.
  - Supervisor orphan cleanup.
  - Static routes and the trailing-slash processes route.
- `tests/test_s67_heavy.py`
  - Owner-run two-million-bar-event acceptance for `/today < 1 s` and zero bar leakage from live `/events`.
  - Opt-in command:

    `$env:GPLM_S67_RUN_2M='1'; $env:PYTHONPATH='src'; .\.venv\Scripts\python.exe -m pytest -q tests\test_s67_heavy.py --basetemp .test-tmp\s67-heavy -p no:cacheprovider`

Verification run (no live services):

- Python compile check: passed.
- Focused S66/S67/API/UI regression set: **64 passed**.
- Prescribed rebuild + S66 + S67 suite: **530 passed**, 1645 existing NumPy/Pandas deprecation warnings, in 41.47 seconds.
- The two-million-row test was written but not executed by Codex, consistent with the owner agreement that the owner runs large workloads.

## Not done

- No live Funnel, browser, market-hours, port-takeover, or APPDATA database test was performed.
- No live service was started, stopped or restarted.
- One read-only `git status --short --branch` was mistakenly run during initial inspection. No git mutation was performed, and no protected file was changed.

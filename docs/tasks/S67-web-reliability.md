# Codex task S67 — web reliability: the site must always answer, fast, with honest status (2026-12-09)

Owner rules: Codex writes code only; no git; do NOT start/stop live services or open `%APPDATA%\stock-gplm\supervisor-events.sqlite3`;
do not change the Codex model; never fabricate data. Protected (owner uncommitted, do not edit): config/research/providers.json,
src/stock_gplm/app/cross_model.py, src/stock_gplm/llm/client.py, src/stock_gplm/llm/registry.py, tests/test_cross_model.py.
Tests: `.venv\Scripts\python -m pytest -q tests\rebuild tests\test_s66*.py tests\test_s67_*.py --basetemp .test-tmp\s67 -p no:cacheprovider
--ignore=tests\rebuild\pytest-of-user` (PYTHONPATH=src). New tests: tests/test_s67_*.py.

## Owner complaint
"Every time I have tried it, it has failed. It is not giving me any information." Public URL https://guruspc.tail1551a2.ts.net/app/today
(Tailscale Funnel -> 127.0.0.1:8766). Pages: today.html, strategies.html, stock.html, health.html (static, src/stock_gplm/app/static).

## Measured by Claude on 9 Dec (live, market hours)
1. /api/v1/today and /api/v1/strategies took >60 s (page timeout 12 s -> "Can't reach the PC (signal is aborted)"). Cause: drift.py
   `_latest_status` read the whole event log once per strategy (fixed today by Claude, commit 91c28bc). Now /today 0.28 s.
2. API crash-looped 66 times (public 502): an exception in the paper tracker (`ApiWorker.process_once`, runs in the API MAIN thread,
   api/__main__.py:165) killed the whole API process. Fixed narrowly (44f9e39) but the structure is still fragile.
3. All DB access in a process goes through ONE sqlite connection behind one RLock (eventlog `_serialized`). The worker, every request
   thread and the events stream queue on it; one slow call blocks every page.
4. today.html `connectEvents()` hits /api/v1/events?since=N every 1.5 s; the endpoint returns EVERY event since N (2 MB of raw bar
   events) and each event schedules a full /today reload 250 ms later -> a phone page re-downloads megabytes every 1.5 s and the
   server re-computes /today continuously.
5. health.html calls /api/v1/processes/ -> 404.
6. Readiness pill always "unknown" ("No readiness result recorded"): nothing produces readiness.
7. UI error handling: any failure shows "Can't reach the PC" and blanks cards to "No data" even when an earlier load succeeded.

## Build
A. API process structure
   1. Move ApiWorker into its own daemon thread with its own EventLog connection; wrap each cycle in try/except, record
      `worker_last_error` / `worker_last_ok_at` in the api process status. NOTHING in the worker may terminate the API process.
   2. Request handlers use a per-thread read-only sqlite connection (WAL; `mode=ro` or query_only) — no shared lock for reads.
      Writes (POST paths) keep the existing serialized writer.
   3. Every handler: catch-all -> JSON 500 `{error, where}` and a log line; never an empty body, never a dead process.
   4. Short TTL cache (5 s) for /today and /strategies keyed by query string; concurrent identical requests share one computation.
   5. Add `GET /api/v1/ping` -> `{ok, time, version}` with no DB access (for uptime checks), unauthenticated.
   6. Implement the missing `/api/v1/processes/` used by health.html (or point health.html at the existing endpoint) — no 404s from
      any page: add a test that loads each static page's referenced /api/v1/* paths and asserts none 404.
B. Live updates (events)
   1. `/api/v1/events` returns only UI-relevant kinds (signal, alert, outcome, note with decision record types, process_status state
      changes) as compact `{seq, kind, symbol?, strategy?}` — never bar/bar_correction/bar_conflict payloads; cap 500 per response.
   2. Long-poll: if nothing new, hold up to 25 s waiting for a new relevant event, then return empty. Client reconnects immediately
      after a response, 5 s after an error.
   3. Client (today.html, stock.html, health.html): coalesce reloads — at most one /today reload per 10 s; reload only when a
      relevant event arrives.
C. Honest status in the UI (all four pages)
   1. Distinguish: network unreachable / 502 ("PC or tunnel down"), timeout ("PC busy — retrying"), 401 (sign in), 5xx with the
      server's error text. Keep showing the last good data with "as of HH:MM:SS" and a stale badge; never blank cards after a
      successful load. Auto-retry with backoff 2 s -> 30 s.
   2. Client timeout 20 s for /today, /strategies; 10 s others.
D. Readiness (server-computed live, not a stored record)
   Compute in /api/v1/today and /api/v1/health from live facts: Kite token valid; receiver kite_ws connected and last Kite tick
   < 60 s (market hours); last 1m bar age < 120 s in market hours; engine state running and cursor lag (max_seq - cursor) small;
   gaps_open; api worker ok; disk free on H: > 20 GB. green = all good, amber = degraded (e.g. cloud-only or gaps), red = no bars /
   engine down / no token in market hours. Include a `reasons` list; the pill shows the worst reason.
E. Supervisor robustness
   1. Single-instance lock; on start, kill orphan children recorded by a previous supervisor (pid file) so the port 8766 is free.
   2. Uptime log: the API appends one line per minute to state\uptime\YYYY-MM-DD.log (ok/degraded). health.html shows today's and
      last 7 days' availability % during 09:00-15:45.
F. Tests: crash in worker does not kill API; 2M-filler log: /today < 1 s, /events never returns bar payloads; concurrent requests
   while a slow write is in progress still answer; readiness colours for each failure case; UI fetch error states (unit-test the JS
   error classifier if there is a JS test harness, else a Python test asserting the handlers' error JSON shape).

Done when tests pass. Write docs/tasks/S67-REPORT.md (file:function changes, anything not done).

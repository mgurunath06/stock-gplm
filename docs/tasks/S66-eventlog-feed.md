# Codex task S66 — event-log bloat, scoped reads, smart feed (cloud or Kite), no re-downloads (2026-12-08)

Owner rules: Codex writes code only. Do NOT run the live services, do NOT touch `%APPDATA%\stock-gplm\supervisor-events.sqlite3`,
do NOT change the Codex model, do NOT run git (Claude commits). Never fabricate market data.
Do NOT edit these files (owner's uncommitted work): config/research/providers.json, src/stock_gplm/app/cross_model.py,
src/stock_gplm/app/static/today.html, src/stock_gplm/llm/client.py, src/stock_gplm/llm/registry.py, tests/test_cross_model.py.
Run tests with: `.venv\Scripts\python -m pytest -q tests` (PYTHONPATH=src). New tests go in tests/test_s66_*.py.

## What broke (diagnosed by Claude, 8 Dec)
- Event log reached 5.85M rows / 4 GB. 96% were `bar_conflict` rows from the stopgap `.tmp/kite_feeder.py`, which re-pulled the
  whole day every minute. `EventLog.append_bar` compares the full payload INCLUDING `retrieved_at`, so an unchanged candle
  re-fetched later counted as a conflict, forever. The feeder also appended the still-forming current minute, so the partial
  candle became "current" and the final candle became a conflict.
- `api/handlers.py` (~20 call sites), `api/worker.py` and `engine/__init__.py` call `event_log.tail(0)` = load and json-parse the
  WHOLE log per request. API hit 36 GB RAM, requests >25 s, web showed "Can't reach the PC".
- Engine startup replays `tail(0)`, then pages the backlog; it was stuck "starting" 08:31-12:23 and only emitted today's signals
  after 17:00 as catch_up. Live scanning was effectively dead all session.
- `set_process_status` writes an event on every bar (receiver puts `lines`/`last_bar_seq` in status) -> 25-58k heartbeat rows/day.
- research_process ran the daily cycle at 08:28 (before its 09:00 market-hours gate) and marked the day done, so it never ran on
  the closed day's data.
- Kite minute history on disk stops at 2026-11-29 (no incremental end-of-day download).

## Part A — event log
1. `append_bar`: compare only symbol/timeframe/minute_start/source + open/high/low/close/volume (ignore retrieved_at, patch_reason)
   to decide duplicate vs conflict. Identical OHLCV -> return None, write nothing.
2. A conflict from the SAME source where the earlier row was captured before the minute closed (retrieved_at < minute_start+60s)
   and the new one after it is the final candle: store it as `bar_correction` (new current version), not a conflict.
3. Add `EventLog.has_bar(symbol, timeframe, minute_start)` (any source, is_current=1) and `EventLog.present_minutes(symbol, day)`
   (set of HH:MM with a current 1m bar from any source). Must use the existing index; add one if needed.
4. `set_process_status`: write the process_status ROW always, but append a `process_status` EVENT only when `state` changes or
   at most once per 60 s per process. Volatile counters must not force events.
5. `compact()`: also delete `process_status` events older than 3 trading days. Keep everything else permanent.
6. Add `EventLog.by_kind(kinds, created_at_min=None, seq_min=None, seq_max=None, limit=None, newest_first=False)` and
   `EventLog.latest_of_kind(kind)`. Keep `tail()` but it must never be called with since=0 on a hot path.

## Part B — scoped reads (API, worker, engine)
1. Replace every `event_log.tail(0)` in api/handlers.py, api/worker.py, engine/__init__.py with `by_kind(...)` restricted to the
   kinds the code actually inspects (signal/alert/outcome/trace/note/confirmation/drift/readiness/sector/...), plus a date bound
   where the handler is day-scoped. Bars must never be loaded by the API except the day-scoped `/today` bars.
2. The `_full` cache wrapper at handlers.py ~line 101 must go; no handler may materialise the whole log.
3. Engine startup: rebuild state from the bars table (current rows for the warm-up window) or `by_kind(("bar","bar_correction"),
   seq_max=cursor)` limited to the warm-up days — never tail(0). If the cursor is more than one session behind, jump straight to
   live: load bars for the warm-up window from the bars table, evaluate the latest completed candle per lane ONCE (catch_up=true),
   set cursor = max_seq. Engine must be in state=running within 60 s of start on a 6M-row log.
4. Engine must ignore event kinds it does not consume without per-event Python work beyond a kind check (SQL filter preferred).
5. Test: build a temp log with 2M filler rows (process_status / bar_conflict) and assert `/api/v1/today` and `/api/v1/health`
   handlers return in < 2 s and the engine start completes in < 60 s.

## Part C — smart feed: cloud OR Kite, whichever is available, never re-download
Rework `receiver.py` (keep it one supervised process) into a feed manager:
1. Cloud path (existing Oracle SSH `Stream`) stays primary when alive. Track `cloud_last_line_at`.
2. Kite path: new module `kite_live.py`. Use `kite_download` (credentials, load_token, Kite, token_map). Add
   `Kite.minute_range(token, from_dt, to_dt)` calling historical/minute with `from`/`to` = "YYYY-MM-DD HH:MM:SS" so only the
   missing window is requested. Respect 3 req/s (reuse min_interval_s). Token missing/expired -> status `kite: needs_login`
   (no crash, no retry storm; re-check token file every 5 min).
3. Gap filler (every 60 s during 09:15-15:40 IST on trading days, watchlist = deploy/oracle/live/watchlist.txt with the
   NIFTY/BANKNIFTY/INDIAVIX aliases used in .tmp/kite_feeder.py): for each symbol compute expected COMPLETED minutes
   (minute_start + 60 s <= now - 20 s grace) and subtract `present_minutes`. Only minutes missing for > 90 s (cloud had its
   chance) are requested from Kite, as one contiguous range per symbol from first to last missing minute, and only the
   missing minutes are appended (source="rest"). If cloud is healthy nothing is fetched. If cloud is down Kite becomes the
   de-facto feed at ~1-2 min lag. Never append a forming minute.
4. Gap ledger: new table `bar_gaps(symbol, day, minute_start, first_seen, attempts, last_attempt, status)` in the event-log DB.
   Minutes Kite could not supply are recorded `open`; retried with backoff (5 min, 30 min, after 15:45, next day 08:00);
   status `filled` when a bar appears from any source; `abandoned` after 3 calendar days. Missing is acceptable — never loop.
5. After 15:45 (and on startup for the previous trading day if not done): one end-of-day reconcile per symbol — fetch the
   day from Kite ONCE, append only minutes that are missing, and where an existing current bar differs from Kite's official
   candle append a `bar_correction` with patch_reason="kite_eod". Record completion per day so it never repeats.
6. Receiver status (`process_status` row) exposes: `source_active` (cloud|kite|none), `cloud_last_line_at`, `kite`
   (ok|needs_login|error), `gaps_open`, `last_bar_at`. Expose these in `/api/v1/health`.
7. `.tmp/kite_feeder.py` is retired (leave the file, the supervisor never runs it).

## Part D — research data download + daily cycle timing
1. `kite_download`: add `--incremental` (and a function) that, per Nifty-200 + NIFTY 50 symbol, finds the last date already on
   disk under data/raw/kite-minute/NSE/<sym>/ and downloads only the days after it up to the last completed trading day,
   writing new files (do not rewrite existing windows). Existing complete windows are never re-downloaded.
2. research_process: run the daily cycle only on a trading day after 15:45 IST (or on a non-trading day for the latest trading
   day not yet processed); first run the incremental Kite download (skip with a logged status if the token is not valid), then
   `learn_cycle daily`. The marker records the trading day processed. It must not run in the morning for "today".

## Done when
- All existing tests + new tests/test_s66_*.py pass.
- Write a short summary of every change (file:function) to docs/tasks/S66-REPORT.md including anything not done and why.

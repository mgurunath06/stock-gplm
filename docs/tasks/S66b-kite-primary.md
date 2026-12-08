# Codex task S66b — Kite is the PRIMARY live feed, cloud is backup (2026-12-08 night)

Owner rules: Codex writes code only. Do NOT run live services, do NOT touch `%APPDATA%\stock-gplm\supervisor-events.sqlite3`,
do NOT change the Codex model, do NOT run git (Claude commits), never fabricate market data.
Do NOT edit: config/research/providers.json, src/stock_gplm/app/cross_model.py, src/stock_gplm/app/static/today.html,
src/stock_gplm/llm/client.py, src/stock_gplm/llm/registry.py, tests/test_cross_model.py.
Builds on S66 (already in the working tree: eventlog has_bar/present_minutes/bar_gaps, kite_live.KiteLiveFeed, receiver feed
manager). Tests: `.venv\Scripts\python -m pytest -q tests/test_s66_*.py tests/rebuild` (PYTHONPATH=src). New tests: tests/test_s66b_*.py.
`kiteconnect` 5.2.2 is already installed in .venv (KiteTicker, threaded mode). Add it to the project dependency list.

## Owner correction (overrides S66 Part C priority)
S66 made the Oracle cloud stream primary. WRONG. Priority per minute, per symbol:
1. **Kite WebSocket** (KiteTicker) — primary whenever the daily Kite token is valid. New source value `"kite"`.
2. **Cloud stream** (existing Oracle SSH Stream, source `"stream"`) — used only for a minute Kite did not deliver.
3. **Kite historical REST** range fill (source `"rest"`) — only for minutes still missing from both.
4. **bar_gaps ledger** — whatever is still missing is recorded and retried later (existing backoff); missing is acceptable.
5. **After 15:45** — existing one-time per-symbol Kite official 1m reconcile (`kite_eod` corrections), unchanged.
Nothing is ever fetched or appended twice for a minute that already has a current bar from any source.

## Build
1. `kite_ticker.py`: `KiteCandleFeed` wrapping `kiteconnect.KiteTicker` (threaded=True), subscribing the watchlist tokens
   (deploy/oracle/live/watchlist.txt, same aliases as kite_live) in MODE_FULL. Build 1m candles from ticks bucketed by
   `exchange_timestamp` (IST): open = first last_price, high/low, close = last last_price; volume = increase in cumulative
   `volume_traded` over the minute (indices: 0). Finalise minute M when a tick for that symbol with timestamp >= M+1 arrives,
   or by a timer at M+1min+3s. Never emit a forming minute. Emit finalised candles to a callback.
   Reconnect handling via KiteTicker's own reconnect; token invalid/403 -> status `needs_login`, stop, re-check token file every
   5 min and start automatically when the owner logs in mid-day (Kite then becomes primary from that minute).
   Health: `kite_healthy` = connected AND a tick received in the last 30 s during 09:15-15:30 IST.
2. Receiver arbitration (receiver.py):
   - Kite candle callback -> `append_bar(source="kite")` unless `has_bar(symbol,"1m",minute)` already true.
   - Cloud `on_line`: if Kite is healthy, BUFFER the cloud bar; 45 s after the minute closed, append it only if `has_bar` is
     still false (Kite missed it). If Kite is not healthy, append immediately (still skipping if `has_bar`).
     Buffer is bounded (drop entries older than 5 min).
   - REST gap fill (KiteLiveFeed._fill_intraday) now runs whenever the Kite token is valid, regardless of which live source is
     up, for minutes still missing 90 s after close. Remove the "only when cloud unhealthy" condition.
   - `source_active` = `kite` | `cloud` | `none`; status also carries `kite_ws` (connected|needs_login|error|off),
     `kite_last_tick_at`, `cloud_last_line_at`, `gaps_open`, `last_bar_at`. Expose in `/api/v1/health`.
   - `append_reconciled_line` must accept source `"kite"` in validation; eventlog/engine treat it like any 1m bar.
3. Review fixes from Claude on S66:
   a. engine `process_once`: snapshot `top = log.max_seq()` BEFORE reading, query `by_kind(..., seq_min=cursor+1,
      seq_max=top, limit)`, and when no events set cursor = top (the current code calls max_seq() after the read, so a bar
      inserted in between is skipped forever). Add a test that inserts a bar between the two calls.
   b. `compact()`: trim `bar_correction` events on the same 30-day horizon as `bar` events (EOD reconcile will add thousands
      per day because provider volumes differ).
   c. research_process `_run_incremental`: KiteError/OSError/network errors return "error" (logged in status) instead of
      raising, so the learn cycle still runs on the data that exists.
4. Tests (fake ticker, fake clock, fake stream): Kite delivers -> cloud bar for same minute never appended; Kite misses one
   minute -> cloud bar appended after 45 s; both miss -> REST fill after 90 s; Kite token missing -> cloud appended
   immediately; owner logs in mid-session -> Kite takes over; tick->candle volume and finalisation timer; engine race (3a).

## Done when
S66 + S66b + tests/rebuild pass. Append a "S66b" section to docs/tasks/S66-REPORT.md (file:function list, anything not done).

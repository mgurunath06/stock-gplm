# S66 implementation report (2026-12-08)

## Part A — event log

- `src/stock_gplm/app/eventlog.py:_create_schema` adds current-bar and `(kind, seq)` indexes, the gap ledger, per-day and per-symbol reconciliation ledgers, and O(1) process-status event timing state.
- `EventLog.append_bar` now compares only candle identity plus OHLCV, ignores retrieval metadata for duplicates, promotes a same-source partial-then-final candle to `bar_correction`, and supports official `kite_eod` corrections.
- `EventLog.has_bar`, `present_minutes`, and bounded `current_bars` read current bars through indexed queries.
- `EventLog.set_process_status` always updates the status row but journals only state changes or one event per 60 seconds.
- `EventLog.by_kind` supports creation-time, sequence, limit, and direction bounds; `latest_of_kind`, `process_status_events`, and `event_created_at` provide bounded hot-path reads.
- `EventLog.compact` also removes process-status history older than the newest three represented trading weekdays while preserving other permanent event kinds.
- Gap and reconciliation helpers persist open/filled/abandoned gaps and one-time EOD completion.

## Part B — scoped reads

- `src/stock_gplm/app/api/handlers.py` removes the whole-log request cache and routes handlers through indexed, kind-specific reads. `/today` alone reads day-bounded bar events; stock chart compatibility reads the indexed current-bar table rather than materialising event history. Health reads the one-row-per-process status table and exposes receiver feed fields.
- `src/stock_gplm/app/api/worker.py:ApiWorker.process_once`, `_push_enabled`, and `run_open_paper_trackers` read only notes, alerts, outcomes, and the bars needed by open alerts.
- `src/stock_gplm/app/engine/__init__.py:Engine` consumes only `bar`/`bar_correction` events. Cursor replay is sequence-bounded; a cursor more than one trading session behind rebuilds the warm-up from current bar-table rows, evaluates only the latest completed lane once, marks it catch-up through the existing actionability rule, and jumps to `max_seq`. `main` publishes `running` immediately after construction.
- `tests/test_s66_performance.py` creates two million `process_status`/`bar_conflict` filler events and verifies health and Today each return under two seconds and engine startup under 60 seconds.

## Part C — smart cloud/Kite feed

- `src/stock_gplm/app/kite_download.py:Kite.minute_range` requests an exact timestamp range while reusing the existing request throttle.
- New `src/stock_gplm/app/kite_live.py:KiteLiveFeed` keeps cloud as primary, lazily checks Kite credentials at five-minute intervals, resolves the retired feeder's index aliases, requests one contiguous range per symbol, appends only missing completed minutes, never appends a forming minute, and applies the specified gap retry schedule and three-day abandonment.
- `KiteLiveFeed._reconcile_day` performs one persisted EOD request per symbol, fills only missing minutes, emits `kite_eod` corrections for differing official candles, and never repeats completed symbol/day downloads.
- `src/stock_gplm/app/receiver.py:run_receiver` remains the single supervised process, tracks cloud and last-bar times, runs the fallback manager, and publishes `source_active`, `cloud_last_line_at`, `kite`, `gaps_open`, and `last_bar_at` in receiver status.
- `.tmp/kite_feeder.py` was left unchanged and is not referenced by the supervisor.

## Part D — incremental research data and timing

- `src/stock_gplm/app/kite_download.py:last_stored_date`, `incremental_download`, and `last_completed_trading_day` add resumable per-symbol incremental downloads without rewriting verified windows. CLI `download --incremental` stops at the latest completed trading day.
- `src/stock_gplm/app/research_process.py:ResearchProcess.run_once` waits until 15:45 on a trading day, uses the latest unprocessed trading day on holidays/weekends, runs the incremental Kite step first, records a `needs_login` skip for an invalid token, then runs the daily learning cycle and records the processed trading day.

## Tests

- Added only `tests/test_s66_*.py`: event-log semantics/status bounds, exact Kite ranges and no-forming-minute gap fill, incremental download and research ordering, and the two-million-row performance case.
- S66/directly affected selection: **54 passed**.
- Entire `tests/rebuild` app/API suite: **492 passed**.
- Required full `tests` run (workspace-local temp/cache because the default temp directory is inaccessible): **1506 passed, 4 skipped, 223 failed, 2 errors**. The remaining failures begin in legacy platform-specific suites and are outside S66: Windows lacks the tested POSIX `os.geteuid`/mode behavior and symlink privilege, Windows paths use `\` instead of `/`, and the synthetic administrative trust directories are reported group/other writable. The JUnit result is `.test-tmp/s66-full-final.xml`.

## Not done

- No live service was started and `%APPDATA%\stock-gplm\supervisor-events.sqlite3` was not opened or changed, so live six-million-row acceptance was not run; the isolated two-million-row performance regression test covers the required hot paths.
- The unrelated platform-specific legacy failures were not changed because doing so is outside S66 and would require editing unrelated security/auth/research code and tests.
- No git command was run. None of the owner-protected files listed in the task was edited.

## S66b — Kite primary live feed (2026-12-08)

### Implementation

- `src/stock_gplm/app/kite_ticker.py:KiteCandleFeed` wraps `KiteTicker` in threaded mode, resolves the existing watchlist aliases, subscribes tokens in `MODE_FULL`, aggregates exchange-timestamp ticks into finalised one-minute OHLCV candles, emits on symbol rollover or the minute-plus-three-second timer, reports 30-second market-hours health, and retries credentials every five minutes after missing/invalid-token states. Late ticks for an already finalised minute are not re-emitted; index volume remains zero.
- `src/stock_gplm/app/receiver.py:_minute_start`, `append_reconciled_line`, `ReceiverFeedManager`, and `run_receiver` canonicalise minute identity, accept `source="kite"`, serialise concurrent feed arbitration, append Kite first, hold healthy-Kite cloud bars until 45 seconds after close, discard buffered entries after five minutes, append cloud immediately when Kite is unhealthy, and publish `source_active`, `kite_ws`, `kite_last_tick_at`, `cloud_last_line_at`, `gaps_open`, and `last_bar_at`.
- `src/stock_gplm/app/kite_live.py:expected_completed_minutes`, `KiteLiveFeed.tick`, and `_fill_intraday` make REST fills eligible 90 seconds after close whenever the Kite token is valid, independently of cloud health, while retaining the existing persisted retry and EOD reconcile paths.
- `src/stock_gplm/app/engine/__init__.py:Engine.process_once` snapshots `max_seq` before the bounded read and never advances beyond that snapshot. `_wire_bar` normalises timezone-aware live minutes to local wall time before frame construction.
- `src/stock_gplm/app/eventlog.py:EventLog.compact` trims `bar_correction` events on the same represented 30-day horizon as plain `bar` events.
- `src/stock_gplm/app/research_process.py:ResearchProcess._run_incremental` converts Kite/network/filesystem failures to the recorded `"error"` result so the learning cycle can continue with available data.
- `src/stock_gplm/app/api/handlers.py:_health_processes` and `_collector_summary` expose the new receiver WebSocket fields through health output.
- `pyproject.toml` and `requirements/app.txt` pin `kiteconnect==5.2.2`.

### Tests

- Added `tests/test_s66b_kite_primary.py` for Kite/cloud/REST priority, the 45-second and 90-second deadlines, missing-token cloud fallback, mid-session login takeover, tick OHLCV and timer finalisation, minute canonicalisation, engine insertion race, correction compaction, non-fatal research errors, and Kite source validation.
- Updated the superseded S66 cloud-primary assertion in `tests/test_s66_kite_live.py` and the old permanent-correction assertion in `tests/rebuild/test_s22_eventlog.py` to the S66b requirements.
- Required S66 + S66b + `tests/rebuild` selection: **508 passed** in 41.20 seconds with `PYTHONPATH=src`, `--basetemp .test-tmp\s66b`, and `-p no:cacheprovider`.

### Not done

- No live service was started and no live WebSocket, cloud stream, or REST request was made; all feed tests use fakes.
- `%APPDATA%\stock-gplm\supervisor-events.sqlite3` was not opened or changed. Tests used workspace-local temporary databases only.
- No git command was run. None of the owner-protected files listed in the S66b card was edited.

## S66c — S66b review fixes (2026-12-08)

### Implementation

- `src/stock_gplm/app/kite_ticker.py:KiteCandleFeed` now resets per-token aggregation and cumulative-volume baselines on every connection, marks the first bucket after start/reconnect as partial, and drops that bucket at finalisation. It records whether `connect()` has ever been called and sets `restart_required` instead of attempting a second `KiteTicker`/Twisted reactor after no-reconnect, token/403, or post-connect startup failure.
- `src/stock_gplm/app/receiver.py:ReceiverFeedManager.tick` runs the REST feed outside the manager lock; the lock now covers cloud-buffer flushing and coherent status assembly, so Kite and cloud callbacks are not held behind EOD HTTP reconciliation. Receiver status carries `restart_required`.
- `src/stock_gplm/app/receiver.py:run_receiver` defaults to a 10-second poll, returns restartable exit code 75 when the Kite feed requires a fresh process, and exits with the same code at the 08:40 session rollover instead of restarting a ticker in-process. Exit 78 remains the separate `needs_owner` result. The existing supervisor restart policy was verified to restart exit 75.
- `tests/test_s66c_review_fixes.py` covers partial first buckets and volume baselines at start/reconnect, single-reactor enforcement, receiver exit 75, supervisor restart behavior, non-blocking Kite callbacks during slow REST work, and the 10-second default. `tests/test_receiver.py` now asserts process restart at session rollover.

### Tests

- Required explicit S66 + S66b + S66c + `tests/rebuild` selection: **514 passed** in 41.70 seconds with `PYTHONPATH=src`, `--basetemp .test-tmp\s66c`, and `-p no:cacheprovider`.
- Direct receiver rollover selection: **3 passed**.

### Not done

- No live service, WebSocket, cloud stream, or REST request was started; feed and supervisor coverage used fakes and workspace-local SQLite files.
- `%APPDATA%\stock-gplm\supervisor-events.sqlite3` was not opened or changed.
- No git command was run. None of the owner-protected files listed in the S66b card was edited.

## S66d — canonical minute key (2026-12-08)

### Implementation

- `src/stock_gplm/app/eventlog.py:canonical_minute` defines the single bar identity as `YYYY-MM-DDTHH:MM` in IST. Naive datetimes/strings are treated as IST and aware values, including `Z`, are converted to IST. Every `append_bar` input, including a `Bar` instance, is canonicalised; `has_bar`, `present_minutes`, `current_bars` bounds, gap keys, and partial-to-final comparisons use the same identity.
- Event-log value equality no longer treats provider source as candle data, so an identical official Kite EOD candle from another source is a no-op. A differing official candle still creates exactly one `kite_eod` correction and retires the previous current row.
- `src/stock_gplm/app/receiver.py:_minute_start`, `src/stock_gplm/app/kite_live.py` wanted/gap/reconcile keys, and `src/stock_gplm/app/kite_ticker.py` emitted candle times now produce the canonical form.
- `src/stock_gplm/app/api/worker.py:_timestamp` converts both naive and aware inputs to naive IST before sorting, grouping, or subtracting, preventing mixed-timezone `_completed_ema20` failures. The API handler parser already normalised both input forms defensively and required no change.

### Tests

- Added `tests/test_s66d_canonical_minute.py` for cloud/Kite cross-form identity, equal and differing cross-source EOD reconciliation, idempotent cloud replay, 16-character persisted keys, UTC-to-IST conversion, and mixed naive/aware EMA input.
- Updated the superseded S66b/S66c ticker-output assertions to the canonical wire key.
- Required explicit S66/S66b/S66c/S66d, `tests/test_receiver.py`, and `tests/rebuild` selection: **521 passed** in 42.12 seconds with `PYTHONPATH=src`, `--basetemp .test-tmp\s66d`, and `-p no:cacheprovider`.

### Not done

- No live service, WebSocket, cloud stream, or REST request was started; all feed and reconciliation coverage used fakes and workspace-local SQLite files.
- `%APPDATA%\stock-gplm\supervisor-events.sqlite3` was not opened or changed. No provider/raw file was edited.
- No git command was run. None of the owner-protected files listed in the S66b card was edited.

## S66e — process status keys (2026-12-08)

### Implementation

- `src/stock_gplm/app/supervisor.py:Supervisor._write_status` now writes lifecycle state under `supervisor:<name>`, leaving each child-owned `<name>` row and its event throttle independent.
- `src/stock_gplm/app/eventlog.py:EventLog.set_process_status` already persists the last journal time in the per-key `event_at` column and compares state with that key's previous payload. The separated supervisor key therefore prevents frequent lifecycle refreshes from replacing child detail or suppressing child heartbeat events.
- `src/stock_gplm/app/api/handlers.py:_process_status_rows`, `_health_processes`, `processes`, and `_collector_summary` split lifecycle from child detail. `/api/v1/health` exposes both as `lifecycle` and `detail`, uses lifecycle fields for process control state, and flattens the receiver's feed fields from `detail` for the existing UI. `/api/v1/processes` returns the same paired records.
- `src/stock_gplm/app/cli.py:format_supervisor_status` accepts both the direct supervisor snapshot and a nested `lifecycle` record. The current Today readiness pill and API worker do not read `process_status` rows, so they required no key migration.
- `tests/test_s66e_status_keys.py` covers simultaneous supervisor/child receiver rows, health and process payload visibility, receiver feed-field flattening, independent 60-second child heartbeat journaling during frequent supervisor writes, and immediate state-change journaling. The existing supervisor persistence assertion now expects the lifecycle namespace.

### Tests

- Required explicit S66/S66b/S66c/S66d/S66e files, `tests/test_receiver.py`, and `tests/rebuild`: **523 passed** in 42.23 seconds with `PYTHONPATH=src`, `--basetemp .test-tmp\s66e`, and `-p no:cacheprovider`.

### Not done

- No live service, WebSocket, cloud stream, REST request, or long-running research job was started.
- `%APPDATA%\stock-gplm\supervisor-events.sqlite3` was not opened or changed; tests used workspace-local temporary databases only.
- No git command was run. None of the owner-protected files listed in the S66b card was edited.

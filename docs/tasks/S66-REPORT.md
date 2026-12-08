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

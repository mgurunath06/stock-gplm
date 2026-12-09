# S69 report — web usable (2026-12-09)

Implemented all twelve S69 items without Git operations, live services, or access to the APPDATA database. The five protected files named by S67 were not edited.

## 1–5. First open and response budget

- Fresh (`since=0`) and excessively stale event cursors now receive only a small current-sequence catch-up marker. Recent cursors still receive at most 500 compact UI events, and the indexed SQL read is bounded with `LIMIT 501`.
- `/today`, `/strategies`, `/health`, stock bars and stock fires return `last_event_seq`. Each page starts its event loop only after its first successful data response and treats catch-up comments as non-events.
- Today renders a browser snapshot only when its date equals today's IST date. Same-day snapshots say `Cached hh:mm`; an old snapshot leaves the loading skeleton and `Loading today…` message in place.
- API startup warms the default Today and Strategies single-flight entries. A daemon refreshes them every five seconds during market hours.
- Added an opt-in real-HTTP acceptance test that creates a two-million-row temporary event log and asserts Today → Events finishes below two seconds with an Events body no larger than 1 KB.

## 6. Strategies

- The initial state tab is the state with the largest strategy count.
- Rows are sorted by 20-trading-day net R and show today/20-day signals and closed trades, win percentage and net R beside the existing gate evidence.
- Added Owner, Chartink (`O2-*`), Gemini (`GN-*`), Web (`WEB-*`) and Discovered (`DISC-*`) quick filters.
- Strategy outcome reads are now bounded to the scoreboard window.

## 7. Health

- Replaced the visible ten-day stored-readiness grid with current live readiness and its reasons.
- Kept per-process cards and added a feed summary for active source, Kite WS, cloud fallback evidence, gaps and last-bar age.
- Kept seven-day web availability and added hourly-cached H: free space, event-log size and StockGLPM folder size.
- Added computed Kite login state and the Kite login link when required. Computable cards no longer say “not recorded”.
- Legacy readiness fields remain in the JSON only for backward-compatible API consumers; the page does not render the obsolete grid.

## 8–9. Stock and Today correctness

- `/why` converts every condition with the same `rule_to_words` helper used by strategy definitions; Stock renders the words, never the raw DSL.
- Stock trust uses live readiness. Signal age is calculated from the signal bar time, and live R uses the latest available 1-minute close.
- Today hides unavailable VIX and labels the source as `Live · Kite`, `Live · cloud`, or `Delayed` from live readiness facts.

## 10–12. Paper lifecycle and numbers

- The paper tracker writes an idempotent `trade_open` event as soon as the entry fills, including entry price and time, even when no exit exists yet.
- Today and Stock merge `trade_open` with signals/outcomes and show `Triggered @price HH:MM` plus live R until close.
- Closed labels are result-first: `Win +x.xxR`, `Loss -x.xxR`, or `Flat`, followed by Target, Stop, Square-off or Trail. Exit reason can no longer imply a win when net R is negative.
- Today reports Focus and All closed net R, win percentage, open count and summed live R separately.

## Files changed

- `src/stock_gplm/app/eventlog.py`
- `src/stock_gplm/app/paper.py`
- `src/stock_gplm/app/s68_information.py`
- `src/stock_gplm/app/api/__main__.py`
- `src/stock_gplm/app/api/handlers.py`
- `src/stock_gplm/app/api/reliability.py`
- `src/stock_gplm/app/api/openapi.json`
- `src/stock_gplm/app/static/today.html`
- `src/stock_gplm/app/static/strategies.html`
- `src/stock_gplm/app/static/health.html`
- `src/stock_gplm/app/static/stock.html`
- `tests/test_s67_reliability.py`
- `tests/test_s68_information.py`
- `tests/test_s69_web_usable.py`
- `tests/test_s69_heavy.py`
- `scripts/test-s69.ps1`

## Verification performed by Codex

- Python compile check: passed.
- S66–S69 milestone tests: **47 passed, 2 heavy tests skipped**, 12 existing NumPy/Pandas deprecation warnings, in 6.17 seconds.
- S69 plus directly affected S67/S68 and rebuild API/health/paper regressions: **46 passed** in 7.00 seconds.
- OpenAPI JSON parse check: passed.

Consistent with the owner rule, Codex did not run the full rebuild suite or the two-million-row acceptance. The complete owner program is:

```powershell
.\scripts\test-s69.ps1
```

To include the S69 two-million-row real-HTTP acceptance:

```powershell
$env:GPLM_RUN_S69_HEAVY = '1'
.\scripts\test-s69.ps1
```

## Not performed

- No live browser, Funnel, API service, provider login, or market-hours test.
- No service was started, stopped, or restarted.
- No APPDATA database was opened.
- No Git command was run.

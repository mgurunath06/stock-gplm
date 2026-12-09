# S68 report — web information (2026-12-09)

Implemented all ten S68 items without Git operations, live services, or direct access to the APPDATA event database. The S67 protected files were not edited.

## 1. Signal lifecycle

- Added `src/stock_gplm/app/s68_information.py` for bounded presentation calculations.
- `/api/v1/today` now joins each signal to its alert and paper outcome key.
- Rows report Waiting entry, Triggered with entry/time and live unrealised R, Target hit, Stopped, Squared off, or Expired.
- Rows include actual or reference entry, stop, target, R:R, age and catch-up/late state.

## 2. Grouping

- Today groups fires by symbol, side, timeframe and bar.
- A group shows `N strategies agree` and expands to the lifecycle of every contributing strategy.

## 3. Focus and All

- Focus is the default and contains `owner-*`, strategies with at least ten closed trades and positive net R in the last 20 trading days, and strategies whose latest recorded gate/backtest evidence is positive.
- All strategies is a browser-persisted toggle using `localStorage`.
- When no qualifying evidence exists at all (mainly empty/test installations), Focus falls back to showing the available signals instead of presenting an unexplained blank page.

## 4. Strategy scoreboard

- Today shows per-strategy signal, triggered and closed counts, win percentage, net R and average R for today and the exact last 20 NSE trading days.
- It is sorted by 20-day net R and links to the matching Strategies row/drawer.
- Signal, alert and outcome reads are bounded by date and event kind.

## 5. Sectors

- Sector membership comes from the immutable `ind_nifty200list.csv` Industry and Symbol columns.
- Each sector reports average covered-constituent change versus previous close, advancers, decliners, signal count and covered/total membership.

## 6. Needs your decision

- Includes drift/recommendation items, strategies below -10R over 20 trading days, open data gaps, and missing Kite login when readiness says it is required.
- Every item has a Strategies, Health, or Kite action link. The Kite link is sourced from `kite_download.LOGIN_URL`.

## 7. Index cards

- NIFTY 50 and BANK NIFTY retain last, change, intraday sparkline and EMA20 trend.
- INDIA VIX is now a third optional card and honestly displays unavailable when no local VIX bars exist.

## 8. Stock page

- Added a `Today on this stock` table using the same lifecycle, live R, entry/reference, stop, target, R:R, age and late fields.
- The complete historical fire timeline remains below it.

## 9. Mobile

- At widths below 768 px, signal and stock tables become cards with lifecycle status first.
- Numeric fields use the mono style; long/short retain arrow, label and the specified green/red colours; controls retain 44 px targets.

## 10. Performance

- Added a deterministic `/today` test with 1,000 signals. It asserts the response completes below one second and verifies all rows plus the scoreboard.
- Calculations use indexed, date-bounded event-kind reads; no event-log full scan was added.

## Files

- `src/stock_gplm/app/s68_information.py`
- `src/stock_gplm/app/api/handlers.py`
- `src/stock_gplm/app/api/openapi.json`
- `src/stock_gplm/app/static/today.html`
- `src/stock_gplm/app/static/stock.html`
- `src/stock_gplm/app/static/strategies.html`
- `tests/test_s68_information.py`
- `scripts/test-s68.ps1`

## Verification performed by Codex

- Python compile check: passed.
- S68 tests plus targeted S66/S67 and Today/Stock/Strategies regressions: **54 passed**, 12 existing NumPy/Pandas deprecation warnings, in 2.34 seconds.
- A final S68-only run after the exact-trading-day adjustment: **4 passed** in 0.96 seconds.

Consistent with the owner rule limiting agents to small targeted tests, Codex did not run the full rebuild or opt-in multi-million-event suites. The complete owner-run program is:

```powershell
.\scripts\test-s68.ps1
```

## Not performed

- No live browser, Funnel, API service, market-hours or provider-login test.
- No live service was started, stopped or restarted.
- No APPDATA database was opened.
- No Git command was run.

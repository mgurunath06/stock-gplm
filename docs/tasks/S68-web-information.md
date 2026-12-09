# Codex task S68 — the web must give the right information, the right way (2026-12-09)

Same owner rules as docs/tasks/S67-web-reliability.md (no git, protected files, no live services/APPDATA DB). Builds on S67.
Tests: tests\rebuild tests\test_s66*.py tests\test_s67_*.py tests\test_s68_*.py (same flags as S67). Design reference:
docs in the owner project "design/web-interface-2026-11-29" (dark trading UI, long #2BD4A4, short #FF6B6B, mono numbers, 44px targets).

## What the owner needs during market hours (product requirements)
He trades his own EMA13x20 family plus Chartink/Gemini ideas, insists on 1:2+ risk-reward, and opens the page from his phone at office.
On one screen he must see, within seconds: is the system healthy; which signals are worth acting on NOW; what happened to earlier
signals; which strategies are actually working.

## Measured problems (9 Dec)
- /today signal rows never change: all 516 rows state=PENDING_ENTRY, entry=null (Trigger column always "—"). Paper outcomes
  (136 trades, closed net -32R) exist in `outcomes` but are not joined to rows.
- No R:R, no age, no live P&L; no way to see triggered / target / stop.
- 116 strategies in Shadow (110 never backtested) -> 500+ signals/day on 50 stocks, unranked; same stock/side/bar repeated per strategy.
- Sectors list empty; "Needs your decision" always empty.

## Build
1. Signal lifecycle per row (API /today + today.html): status = Waiting entry | Triggered @price HH:MM | Target hit +xR | Stopped -1R |
   Squared off xR | Expired; for open trades live unrealised R from the latest 1m close. Show entry (or reference entry until
   triggered), SL, Target, R:R (badge green when >= 2), age ("12 min"), and a "late" badge for catch_up rows.
2. Grouping: one row per (symbol, side, timeframe, bar) with the strategies listed ("3 strategies agree"); expand to see each.
3. Focus vs All: default "Focus" = owner-* strategies + any strategy whose live record (last 20 trading days, >= 10 closed trades)
   has net R > 0, OR whose last gate/backtest evidence is positive; toggle "All strategies". Persist the toggle in localStorage.
4. Strategy scoreboard card on Today: per strategy today and last 20 days: signals, triggered, closed, win %, net R, avg R; sort by
   20-day net R; tap -> Strategies page row. Compute from signals/outcomes (event-log tables), bounded by date — no full scans.
5. Sectors: from data/reference/nifty-constituents/ind_nifty200list.csv (Industry column): per sector avg % change of covered
   constituents (vs previous close), advancers/decliners, and today's signal count; show "covered x/y".
6. Needs your decision: drift-mute recommendations, strategies whose 20-day net R < -10R (suggest Pause), open data gaps, Kite login
   missing in market hours. Each item has the action link (Strategies page / Kite login URL from kite_download.LOGIN_URL).
7. Index cards: NIFTY 50 / BANK NIFTY with last, % change, intraday sparkline, trend vs EMA20 (exists) + VIX if available.
8. Stock page: "Today on this stock" table with the same lifecycle status per fire.
9. Mobile first: the signal table becomes cards on < 768 px with the status as the first line; numbers mono; long/short with arrow +
   label + colour.
10. Performance: /today stays < 1 s at 1,000 signals/day (test with synthetic data).
Done when tests pass; write docs/tasks/S68-REPORT.md.

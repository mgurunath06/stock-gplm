# Codex task S69 — make the web USABLE (found by Claude opening every page in the owner's Chrome, 9 Dec 14:15)

Same owner rules as docs/tasks/S67-web-reliability.md (no git, protected files, no live services / APPDATA DB, keep Codex model).
Tests: tests\rebuild tests\test_s66*.py tests\test_s67_*.py tests\test_s68_*.py tests\test_s69_*.py (same flags as S67).
Owner: "It is not usable as of now. Fix everything." He opens it on his phone (public Funnel URL), often a fresh tab each time.

## P0 — first open is broken (every phone open)
Observed: fresh tab -> `lastEvent=0` -> connectEvents() replays the ENTIRE event history from seq 0 (~180 requests up to seq ~6M)
while the first /api/v1/today and /api/v1/strategies requests time out at 20 s. The page shows the cached snapshot from YESTERDAY
(header date 2026-12-08, "Updating…", "No readiness result recorded", Focus (0)) for ~45-60 s before catching up.
1. Server: /api/v1/events with since=0 or since older than "now" returns NO history — just `{latest_seq}` (or a single
   `id: <max_seq>` comment) so the client starts from now. Also cap SQL with LIMIT (never load a large range then slice).
2. /api/v1/today returns `last_event_seq`; every page initialises lastEvent from its first data response, and only then opens
   the events loop (do not start events before the first data load completes).
3. Cached snapshot: render it only if its `date` == today's IST date; otherwise show skeletons plus "Loading today…". When a
   cached snapshot is shown, the header says "Cached hh:mm" until fresh data lands; never show another day's data as current.
4. First-load budget: on a cold API the first /today and /strategies must answer < 2 s (warm the single-flight caches at API
   startup and refresh them every 5 s in the background during market hours).
5. Acceptance test (Python, against the real HTTP server in a temp home with a 2M-row log): new client sequence (today ->
   events since=last_event_seq) completes < 2 s and the events call returns <= 1 KB.

## P1 — every page must show the right thing first
6. Strategies page: default tab = the state with the most strategies (today: Shadow 116), not Draft; load < 2 s; show the
   per-strategy live scoreboard columns (today / 20-day signals, win %, net R) from S68 next to the gate columns; sort by
   20-day net R; quick filters Owner / Chartink (O2-*) / Gemini (GN-*) / Web (WEB-*) / Discovered (DISC-*).
7. Health page: remove the 10-day "Morning readiness" MISSING grid (the old stored-readiness model is dead). Replace with:
   live readiness (S67 reasons) at the top, then per-process cards, feed (Kite WS / cloud / gaps / last bar age), 7-day web
   availability (S67 uptime), storage (H: free GB, event-log size, StockGLPM folder size computed at most once per hour),
   Kite login status with the login link when needed. No card may say "not recorded" when the value can be computed.
8. Stock page: "Why it fired" must be plain English per condition (use the existing rule-to-words helper used by strategies.html
   "Definition in words"; never print the raw DSL); trust-check Readiness uses the live readiness; Age must be computed from
   bar time (today every row shows "0 min" — bug).
9. Today page: hide the empty "Index" (VIX) card when unavailable; header subtitle "local data only" -> "Live · Kite" /
   "Live · cloud" / "Delayed" from readiness facts.

## P1 — trade lifecycle must be complete
10. Paper tracker records the ENTRY when it triggers (event `trade_open` / outcome-state row with entry price/time) so Today and
    Stock rows show "Triggered @price HH:MM" and live R from the latest 1m close until exit. Today all open trades show
    "Waiting entry" (712 "open" vs 0 shown triggered).
11. Lifecycle label by result: "Win +x.xxR" / "Loss -x.xxR" / "Flat"; exit type (Target / Stop / Square-off / Trail) shown
    second, so "Target hit -0.15R" can never appear.
12. Today's numbers: show closed net R for Focus and All separately, win %, and open trades count with live R sum.

## Tests
Python tests for each server change; for JS, keep logic in small pure functions inside reliability.js / a new app.js and test
them via a tiny Node-free approach (Python test that executes the pure functions with `js2py` is NOT allowed — instead expose the
same rules server-side where possible and assert on HTML/JSON). Keep /today < 1 s at 1,000 signals.
Done when tests pass; write docs/tasks/S69-REPORT.md.

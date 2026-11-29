# Rebuild state

## Frozen decisions

- Live order: owner EMA13x20, Chartink, then owner-selected Gemini; parked stays off.
- Live universe: per-stock configuration, default Nifty 200; strategy scope may only narrow it.
- Shorts: alert only after the same gates; cash shorts are intraday and obey the configured cut-off.
- Readiness: auto-renewal; SERVICE_UP, AUTHENTICATED and SUBSCRIBED by 08:45, FIRST_DATA_RECEIVED by 09:16.
- Data: collector writes `raw-bars.jsonl`; only the reconciler writes `bars.jsonl`; the PC never evaluates unreconciled bars.
- Strategy states: Draft, Backtested, Shadow, Active, Paused, Retired; Shadow never pushes.
- PC processes: `receiver`, `engine`, `api` (REST, notifier, MCP), `research`.
- Heartbeat: authenticated HTTPS publish to a private ntfy topic on Oracle, watched by the Oracle watchdog.
- Promotion: campaign-wide cumulative ledger and Benjamini-Hochberg family for each shared test window, plus economic gates.
- Backup: Google Drive work is last (S57-S58); the PC is the only copy until it passes.
- Git: Codex edits files only; Claude reviews, then creates branches and commits.

## Session log

| Session | Date | Commit | Result | Claude review verdict |
| --- | --- | --- | --- | --- |
| S01 | 2026-11-29 | 5c88ca9 | Documentation complete: 12 corrections applied; PLAN/SESSIONS moved; 58 cards created | Pass after 2 fixes (status line placement; "Alerts" state renamed "Active") |
| S02 | 2026-11-29 | 61b5fe6 | SPECS frozen: 14 named specifications and every later card reference recorded | Pass after 1 fix (shorts, roll-out order, processes and transports added) |
| S03 | 2026-11-29 | dedad15 | CI workflow; golden-small fixture (RELIANCE, HDFCBANK; 23, 25, 26 Nov; 375 bars each); 1 test passes | Pass (no fixes) |
| S04 | 2026-11-29 | this commit | Deterministic in-memory 80-session, 3-stock long fixture with planted-event manifest; 3 tests pass in ~2 s | Pass after 1 fix (look-ahead leak in higher-timeframe EMA; faked warm-up mask removed) |

## Next session

S05 — One strategy state machine

## Open issues

- None.

## Owner command results

- S01: none.

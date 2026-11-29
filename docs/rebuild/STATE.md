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
| S01 | 2026-11-29 | not created (`.git` read-only) | Documentation complete: 12 corrections applied; PLAN/SESSIONS moved; 58 cards created. Branch and commit blocked | Pending |

## Next session

S02 — Specs freeze.

## Open issues

- None.

## Owner command results

- S01: none.

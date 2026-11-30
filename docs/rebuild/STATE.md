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
- Owner 2026-11-29: SPECS.md is frozen; later changes are logged as corrections.
- Owner 2026-11-29: push rebuild/p0 to GitHub after each reviewed session.
- Owner 2026-11-29: the public Tailscale Funnel stays on.
- Owner 2026-11-29 16:05: code Phases 1-4 (S15-S48) ahead of the gates; gates G0-G3 stay the owner's check and switch-over points; nothing is installed on Oracle or the phone without the owner.
- Owner 2026-11-29 16:07: three web sessions after S37 (S37a Today, S37b Stock page, S37c System health) build the designed web pages on the S28-S30 API.
- Phases coded ahead of their gate continue on the next phase branch cut from the previous phase head (rebuild/p1 from the S14 commit); the gate tag is added when the owner passes the gate.

## Session log

| Session | Date | Commit | Result | Claude review verdict |
| --- | --- | --- | --- | --- |
| S01 | 2026-11-29 | 5c88ca9 | Documentation complete: 12 corrections applied; PLAN/SESSIONS moved; 58 cards created | Pass after 2 fixes (status line placement; "Alerts" state renamed "Active") |
| S02 | 2026-11-29 | 61b5fe6 | SPECS frozen: 14 named specifications and every later card reference recorded | Pass after 1 fix (shorts, roll-out order, processes and transports added) |
| S03 | 2026-11-29 | dedad15 | CI workflow; golden-small fixture (RELIANCE, HDFCBANK; 23, 25, 26 Nov; 375 bars each); 1 test passes | Pass (no fixes) |
| S04 | 2026-11-29 | 4733363, 3401e39 | Deterministic in-memory 80-session, 3-stock long fixture with planted-event manifest; 3 tests pass in ~2 s | Pass after 2 fixes (look-ahead leak in higher-timeframe EMA; faked warm-up mask removed; pandas-3 timestamps) |
| S05 | 2026-11-29 | 30dd3b4 | One strategy state machine; Active-only live loading once from the real strategy home; parked excluded; 4 tests pass | Pass after 1 fix (live read a throwaway state folder, so nothing would load) |
| S06 | 2026-11-29 | 37e5188 | Owner EMA13xEMA20 and EMA13xEMA200 entries (near cross next open; far cross limit at previous EMA13); owner pullback last-swing stop; 5 tests pass; old vs new simulate identical on 16 fixture cases | Pass after 2 fixes (far-cross fill is the owner's limit at previous EMA13; stop is the owner pullback last-swing; EMA200 milestone entry added; research simulate semantics restored) |
| S07 | 2026-11-29 | 72f79a9 | Owner exits (EMA200-ahead target, EMA20-close exit, pullback stop) and short cut-off/square-off settings; owner/ema13x20.json with 4 Draft strategies; 6 tests pass; old vs new simulate identical | Pass (no fixes; defaults reproduce the old 14:45/15:15 behaviour exactly) |
| S08 | 2026-11-29 | 766aae9 | Fidelity review (caught, missed, extra, skipped-correctly, unreviewed) with candle values; all four owner strategies; far-cross entry via owner limit fill; reviewed_windows.csv format defined; 4 tests pass | Pass after 1 fix (milestone strategies and crosses included; blank owner rows skipped) |
| S09 | 2026-11-29 | 654c025 | One entry/exit evaluator (evaluate_entry_exit) used by evaluate_strategy and final_read; owner far-cross limit fill wired for ema_pullback_entry; 3 tests pass; old vs new identical on 50 library strategies and 16 engine cases | Pass after 1 Claude fix (kept engine contract v5 so cached research stays valid; DSL masks evaluated once, not per segment; final_read falls back for pre-S09 results) |
| S10 | 2026-11-29 | 02b604f, 1be185d | Live and stored-candle paths use the shared evaluator; entry_levels shared by backtest and live; alerts go PENDING_ENTRY -> OPEN -> exit with stop/target; old live stop/target maths removed; 10 tests pass; research results unchanged | Pass after 1 Codex fix + 1 Claude fix (alerts were created only after a trade finished and had no stop/target; Lab strategy_home optional and plain strategy dicts adapted, restoring 7 older live tests broken since S05) |
| S11 | 2026-11-29 | 336ed88 | trace.py records strategy id, version, sha, bar and every sub-condition (incl. owner pullback state); traces on alerts and current stored rows; GET /api/why returns the first failing condition in plain words; 2 tests pass | Pass after 1 Claude fix (each sub-expression evaluated once per trace; historical stored rows not traced, to keep the watchlist scan fast) |
| S12 | 2026-11-29 | 534cc24 | parity.py: pure live-vs-replay comparison (entry, stop, target, exit) through the shared evaluator; report var/reports/parity/<date>.json with ok/mismatch banner; refuses today before 15:35 IST using the NSE calendar; 4 tests pass | Pass (no fixes; long strategies only, matching live today; see open issue) |
| S13 | 2026-11-29 | ab91d0b | Live strategies panel: GET /api/strategies, owner-only POST /api/strategies/<id>/state via StrategyLibrary.transition (audited, effective next candle); live loads Shadow and Active, reloads state at the effective candle without restart; Shadow never notifies (guard in add_note); 4 tests pass | Pass after 1 Claude fix (effective-bar check compared 'YYYY-MM-DD HH:MM' with 'YYYY-MM-DDTHH:MM', so same-day changes would only apply the next day; older live tests restored) |
| S14 | 2026-11-29 | 9f4902b | 60-session warm-up from settings (live.minute_history_sessions); restart notifies signals younger than one bar exactly once (persisted notified.json); short cut-off/square-off from settings, strategy values win; Active shorts alert like longs; parity replays shorts; 4+1 tests pass | Pass after 1 Claude fix (live had switched the watchlist load to a 60-session minute-only read, which would have dropped the daily history that 1d/1w/1mo rules need; parity extended to shorts) |
| S15 | 2026-11-29 | 5337fe1 | Oracle collector on the Shoonya WebSocket (touchline): every tick to append-only raw-ticks.jsonl, completed minutes to append-only raw-bars.jsonl, reconnect gap events; never writes bars.jsonl; 2 tests pass. Deploy only together with S16 | Pass (no fixes; Claude checked start_websocket/subscribe signatures against the NorenRestApiPy installed on Oracle) |
| S16 | 2026-11-29 | 364deae | reconcile.py is the sole writer of bars.jsonl (append-only, correction lines, source/retrieved_at/patch_reason); REST only for gap, stale, suspicious and an EOD sample within a shared token bucket; PC Stream reads only bars.jsonl, newest line per symbol/minute; 4 tests pass | Pass after 1 Claude fix (live lab appended a correction as a second bar for the same minute; it now replaces the minute in place) |
| S17 | 2026-11-29 | c1c0ef9 | systemd units (collector, reconciler, market target, calendar gate, 08:30 IST timer); gate handles holidays, trading days, Muhurat hours, missing calendar, Dec reminder; NSE 2026 calendar updated; 7 tests pass; install steps in docs/rebuild/deploy/phase1-oracle-S15-S17.md | Pass after 1 Claude fix (Codex removed the 15 Jan 2026 holiday; NSE did declare it, circular CD72233, so it is restored) |
| S18 | 2026-11-29 | 93e97b4 | readiness.py: SERVICE_UP, AUTHENTICATED, SUBSCRIBED by 08:45 and FIRST_DATA_RECEIVED by 09:16 on trading days (S17 calendar), auth failure red at once with needs_owner and not cleared by a restart; readiness.json + events; alert hook for S19; 7 tests pass | Pass after 1 Claude addition (collector exits 78 on a rejected/missing session and the unit has RestartPreventExitStatus=78, so systemd never restart-loops an auth failure) |
| S19 | 2026-11-29 | 65d87f7 | ntfy relay: deploy/oracle/ntfy (deny-all server, pc write / phone read tokens, Caddy HTTPS on 130-210-5-183.sslip.io, install.sh, README); notify_ntfy.py non-blocking Bearer publisher with Shadow guard and retries; live_lab pushes Active, non-catch-up notes; 8 tests pass | Pass after 2 Claude fixes (wired into Lab.add_note with catch-up notes not pushed; README firewall steps corrected for this Oracle image, which uses iptables, not UFW) |
| S20 | 2026-11-29 | c23b070 | PC HeartbeatPublisher (authenticated, every 60 s, gplm-heartbeat); Oracle watchdog.py + unit: one PC-silent alert after 3 missed beats in market hours on trading days, one back alert, forwards readiness alerts once; install.sh adds heartbeat/watchdog ACLs; 5 tests pass | Pass (no fixes; Claude wired the heartbeat into live_lab main) |
| S21 | 2026-11-29 | 39ad129 | Session minute files published from reconciled bars only (corrections applied, per-minute provenance sidecar) once the session settles; CloudSync skips sessions covered by a verified complete stream file and logs it; golden-small test with 2 patched minutes; 2 tests pass | Pass after 1 Claude fix (switch-over: old-collector bars without provenance are accepted as legacy and pre-S21 complete stream files still count as covered, so nothing is re-downloaded; 4 older tests updated for settle-then-publish and verified coverage) |
| S22 | 2026-11-29 | e2abb41 | eventlog.py: SQLite WAL ledger with idempotency keys per SPECS, exact duplicates ignored, conflicts first-wins and logged, corrections as new versions, tail(since), compaction after 15:35 keeping 30 trading days of bars; 4 tests pass | Pass after 1 Claude fix (compaction now also trims plain bar events, which otherwise kept every minute forever; corrections, conflicts and audit stay) |
| S23 | 2026-11-29 | 2b48eb5 | supervisor.py: exactly receiver, engine, api, research; exponential back-off (cap 60 s, reset after 10 min healthy); exit 78 not restarted, needs_owner; status to the event log every 5 s; injectable clock/launcher; 4 tests pass | Pass after 1 Claude fix (children start with the supervisor's own interpreter, not the first python on PATH) |
| S24 | 2026-11-29 | 2c671c0 | gplm supervise/start/stop/status/restart for the four processes over a 127.0.0.1 token-protected control endpoint; windows/install-service.ps1 registers an always-on scheduled task (startup + logon, restart every minute, no time limit); the old research 'gplm status' is now 'gplm app-status'; 11 tests pass | Pass (no fixes; 3 older research tests that fail are pre-existing) |
| S25 | 2026-11-29 | 74103c9 | receiver process (reconciled bars into the event log with provenance), engine package (tails the event log with a persisted cursor, 60-session warm-up, shared evaluator and traces, idempotent signals/alerts/notes, no notifications) and research_process (learn cycle once a day outside market hours); 3 tests pass | Pass after 2 Claude fixes (engine warm-up read a ts column that ingest does not have, so it would crash on start; supervisor now launches research_process and the new modules; daily timeframes logged as open issue) |
| S26 | 2026-11-29 | 89b78db | paper.py: next-1-minute-open fills with slippage from costs.py (0.05% fallback), gap-aware stop/target, trail, EMA20-close and square-off exits, costs in net return, R and MFE/MAE, Active/Shadow marked, idempotent outcomes; 5 tests pass | Pass with 1 open issue (EMA20-close must use the strategy timeframe's EMA20 at its candle close, not a 1-minute EMA; runner not yet wired into a process) |
| S27 | 2026-11-29 | 54e473e | drift.py per SPECS: avg net R, no decision before 20 closed trades, last 30, fixed-seed bootstrap 5th percentile; mutes phone alerts only (lifecycle untouched) via alerts_muted(); recovery proposed after 20 in-band trades, cleared only by owner approval; 4 tests pass | Pass after 1 Claude fix (tests wrote databases to a fixed repo path that a second run could not reuse) |
| S28 | 2026-11-29 | 2ae6b6c | api package on the stdlib: token-protected read endpoints (signals, stocks, strategies, processes, why, health) + SSE events, openapi.json and offline /docs, 127.0.0.1 default; pbkdf2-hashed revocable device tokens; worker pushes Active, unmuted, non-catch-up notes via ntfy with a cursor and runs the paper tracker with the strategy timeframe's EMA20; 13 tests pass | Pass after 1 Claude addition (engine notes now carry a title and entry/stop/target message, so phone pushes are readable) |
| S29 | 2026-11-29 | f098670 | API writes: strategy state (S05 transition, next candle), Took/Skip, drift recovery approval, process control; 2-minute single-use confirmations via app, gplm approve/pending or ntfy one-time action URL; Idempotency-Key replay; audit events; CSRF for browser origins; 5 tests pass | Pass after 1 Claude fix (POST to a read endpoint returned 404 instead of 405; S28 route test widened for the new write routes) |
| S30 | 2026-11-29 | c7f6824 | mcp_server.py: stdlib MCP (JSON-RPC over stdio) as an API client with a revocable token; 7 read tools, 4 write tools that only create confirmations, no confirm tool; tests pass; checked end to end over stdio | Pass after 1 Claude fix (Codex could not run its tests; TextIO was imported from collections.abc, so the module would not import) |
| S30a | 2026-11-29 | ad3f7b1 | OpenClaw control: gplm agent <tool> runs one S30 MCP tool with plain-text output (no approve tool); stock-gplm OpenClaw skill limited to that command; install.ps1 copies the skill only, never edits openclaw.json; README; tests pass | Pass after 2 Claude fixes (Codex could not run its tests; gplm is not on PATH here, so the installer points the skill at windows\gplm.cmd) |
| S31 | 2026-11-29 | 013f02b | Strategy store: create/edit write immutable versions to the writable home (shipped library untouched); an edit is a new Draft while the running version keeps running; look-ahead (negative lag, forward functions) and missing exits rejected with the field named; API create/edit audited and idempotent; 4 tests pass | Pass after 1 Claude fix (history_of now lists the new immutable versions; S05 test updated to the S31 rule that edits do not replace the running version) |
| S32 | 2026-11-29 | 7d7bcf2 | 156 passed | Accepted |
| S33 | 2026-11-29 | 136f260 | 162 passed | Accepted (no fix needed) |
| S34 | 2026-11-29 | 25c8be5 | 165 passed | Accepted (fix: failed units are retried on rerun) |
| S35 | 2026-11-29 | 2233355 | 173 passed | Accepted (no fix needed) |
| S36 | 2026-11-29 | 1ead543 | 368 passed (with S36b) | Accepted (fix: restored pre-S36 screener API, see S36b) |
| S36b | 2026-11-29 | 1ead543 | 368 passed | Accepted after 2nd pass (fixes: pivot names clashed with r2; duplicate DSL names now refused; turns green = cross) |
| S37 | 2026-11-29 | 7b43a92 | 373 passed | Accepted (fixes: ledger lookup tolerant of store doubles; S28 test double extended). Alert switch honoured by the API worker (_push_enabled); S42 test proves it |
| S37c | 2026-11-29 | ba68fbc | 387 passed | Accepted (fixes: readiness grid uses the NSE holiday calendar, not weekdays; S29 test runs the deferred api restart) |
| S37b | 2026-11-29 | c4907c4 | 381 passed | Accepted (no fix needed) |
| S37a | 2026-11-29 | bd9bd91 | 376 passed | Accepted (no fix needed) |
| S38 | 2026-11-29 | 27e3080 | 393 passed; local gradlew assembleDebug assembleRelease OK (JDK 21) | Accepted (Claude added gradle-wrapper.jar; secret scan skips build output; CI uses runner SDK, cea68c7) |
| S39 | 2026-11-29 | d9edba2 | 395 passed; gradlew testDebugUnitTest (4) + assembleDebug OK | Accepted (fix: S37c test double gains devices()). QR scan added in S40 |
| S40 | 2026-11-29 | 2bbf4d2 | 401 passed; gradlew testDebugUnitTest (8) + assembleDebug OK | Accepted (no fix needed; resumed once after Codex usage limit) |
| S41 | 2026-11-29 | 30e0829 | 405 passed; gradlew testDebugUnitTest (14) + assembleDebug OK | Accepted (no fix needed) |
| S42 | 2026-11-29 | 64f33d8 | 410 passed; gradlew testDebugUnitTest (19) + assembleDebug OK | Accepted (no fix needed; pushes only from the owner's ntfy on Oracle, no FCM). Release lint fix (fragment-ktx 1.8.5) in the S43 commit |
| S43 | 2026-11-29 | 33798d4 | 415 passed; gradlew testDebugUnitTest (23) + assembleDebug + assembleRelease OK | Accepted after a Codex fix pass (first pass broke the API worker cursor, the S29 Took/Skip contract and made the background worker reference writes); Claude added fragment-ktx for release lint |
| S44 | 2026-11-29 | fb21d81 | 420 passed; gradlew test + assembleDebug + assembleRelease OK | Accepted. Stocks tab switched to the live universe in S45 |
| S45 | 2026-11-29 | 2cd9d56 | 423 passed; gradlew test (35) + assembleDebug + assembleRelease OK | Accepted (API still allows an omitted reason on recommendation apply for S35 compatibility; the phone requires one) |
| S46 | 2026-11-29 | fd07b2d | 425 passed; gradlew test (40) + assembleDebug + assembleRelease OK | Accepted after 3 Claude compile fixes (internal weight import x2, missing OptIn for ModalBottomSheet, duplicate test fake) |
| S47 | 2026-11-29 | 8486083 | 428 passed; gradlew test (46) + assembleDebug + assembleRelease OK | Accepted after 2 Claude compile fixes (ReadinessWire clash; duplicate test fake). test_s29 expiry test failed once then passed - timing-sensitive |
| S48 | 2026-11-29 | b630607 | 432 passed; gradlew test + assembleDebug + assembleRelease OK | Accepted (no fix needed; resumed once after Codex usage limit). Phases 0-4 coded |
| S48x | 2026-11-29 | 693ed84 | 436 passed; S29 expiry test 20/20 | Accepted (engine runs 1d/1w/1mo with old-lab parity test; flaky ids fixed; reason required on recommendation apply) |
| S49 | 2026-11-29 | d4dc74c | 439 passed | Accepted (coded ahead; nothing started). Rollback PowerShell test skipped on Linux CI (fixed in S50 commit). Check old-lab process matching on the first real rollback |
| S50 | 2026-11-29 | 319edb7 | 446 passed | Accepted (missing data fails; owner checks never auto-pass) |
| S56 | 2026-11-29 | e419be9 | 452 passed | Accepted (coded ahead; proposals only, no transition calls; not scheduled) |
| S57 | 2026-11-29 | 5064085 | 458 passed | Accepted (coded ahead; nothing archived). 7-Zip password redacted in logs but visible in the local process list while 7z runs. Real 7-Zip round-trip test runs on Windows only (Linux CI p7zip failed; fixed in S58 commit) |
| S58 | 2026-11-29 | this commit | 466 passed | Accepted (coded ahead; nothing uploaded, configured or deleted). S51-S55 wait for G5; every other session is coded |

## Next session

S51-S55 wait for G5; all other sessions coded.

## Open issues

- Do not restart the live lab until the owner promotes the owner-ema13x20 strategies to Active: live loads only Active strategies and none are Active yet.
- Pre-existing, not from the rebuild: tests/test_m57_remediation.py::test_false_gp_advantage_is_gone_and_planted_edge_found fails on 766aae9 as well (GP search no longer selects the planted falling(close, 3) edge).
- S12 parity still compares longs only; extend it to shorts after the S14 live-short implementation is reviewed.

## Owner command results

- S01: none.

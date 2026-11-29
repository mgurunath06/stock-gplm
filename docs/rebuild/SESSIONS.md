# Build sessions

The build is cut into 58 small sessions in 7 phases (revised 29 Nov 2026 after an independent review). Each is sized for one fresh VS Code chat, with a written handover so no session needs another's history.

## Corrections S01 applies first (29 Nov 2026)

From the second review and your instructions. S01 applies these to the repo copies of both documents before anything else; from then on the repo copies are the source of truth, and the tables below are read with these changes in force.

1. **SPECS freeze becomes S02.** Sessions renumber so phase 0 is S01 workspace, S02 SPECS freeze, S03 CI, S04 long fixture, S05 state machine, S06–S07 owner rules, S08 fidelity, S09–S10 one evaluator, S11 trace, S12 replay check, S13 panel, S14 warm-up. All later sessions move up by 2.
2. **Google Drive backup goes last.** The two backup sessions become S57 (archive, local, with `--dry-run` size) and S58 (upload and retention gate), after the nightly job. Until then the PC stays the only copy of the minute history, as today.
3. **CLI wiring.** Sessions that add a `gplm` subcommand (backup, gate, burnin) may also change `app/cli.py`, for registering the subcommand only.
4. **G1 wording.** SERVICE_UP, AUTHENTICATED and SUBSCRIBED by 08:45; FIRST_DATA_RECEIVED by 09:16.
5. **Stream files.** The new collector writes `raw-bars.jsonl`; only the reconciler writes `bars.jsonl`. The PC keeps reading the old collector's `bars.jsonl` until the reconciler session passes its test, then switches in one documented commit. The PC never evaluates unreconciled bars.
6. **Shadow never pushes.** Written into SPECS in S02 and enforced from the first session that sends any notification (the panel session and the ntfy session), not only in the recommender.
7. **Named processes and transports.** The four PC processes are `receiver`, `engine`, `api` (REST, notifier, MCP) and `research`. The PC heartbeat is an authenticated HTTPS publish to a private ntfy topic on Oracle, watched by the Oracle watchdog. Until the Strategies page exists, confirmation requests are approved with `gplm approve <id>` on the PC or an action button on the ntfy notification.
8. **Promotion gate, stronger.** The multiple-testing family is the whole research campaign: every strategy, scope and timeframe ever tested against the same test window goes into one ledger, and Benjamini–Hochberg runs over that cumulative ledger, so splitting into smaller batches cannot help. Economic tests stay: at least 30 trades, average net R above 0 after the `gplm.json` costs, profit factor 1.2 or more, and positive in at least 2 of 3 equal parts of the test window.
9. **Five-file exceptions.** Scaffolding (the Gradle project) and mechanical moves (the research modules) may exceed 5 files if no logic changes, imports excepted, and the session lists every moved or generated file in STATE.md.
10. **Backup checks.** Before enabling backup-gated deletion on Oracle, the upload session checks free Drive space with `rclone about` and proves the Windows service account can read the rclone credentials and the encryption password without a prompt.
11. **Status line.** Update the stale status line in the plan (now `docs/rebuild/PLAN.md`).
12. **How sessions run.** Each session runs as a fresh `codex exec` in the repo. After it finishes, Claude reviews the diff, test output, STATE.md and commit against the card, and sends any follow-ups with `codex exec resume`. STATE.md records the review verdict for each session.

## Session rules

Every session starts cold and reads only `CLAUDE.md`, `docs/rebuild/STATE.md`, `docs/rebuild/SPECS.md` (the sections its card names) and its own card in `docs/rebuild/sessions/`.

- **Source of the cards.** S01 splits this document into one card per session. No other export step.
- **Branches chain, gates are tagged.** Phase 0 branches from `feature/m6-prd-v1` at `bdd0366` as `rebuild/p0`. Each later phase branches from the previous phase's gate tag: `rebuild/p1` from `gate-0`, `rebuild/p2` from `gate-1`, and so on. A passed gate is tagged (`gate-0` … `gate-5`) so rollback is always to a named point.
- **Every card lists:** predecessor commit, allowed source files, the exact test command, "done when", what you run afterwards, and rollback. Unless a card says otherwise, the predecessor is the previous session's commit and rollback is `git revert` of that session's commit.
- **Size limit.** At most 5 implementation files per session. Tests, docs and STATE.md do not count. Logic-free Gradle scaffolding and mechanical research moves (imports excepted) may exceed 5 files only when the card allows it and STATE.md lists every generated or moved file. Any other session that outgrows this stops, writes the split into STATE.md, and the rest becomes the next session.
- **Tests.** Except for docs-only S01 and S02 (`no tests`), each session adds `tests/rebuild/test_sNN_*.py`. The card's command is always `python -m pytest -q tests/rebuild/test_sNN_*.py`. CI runs `python -m pytest -q tests/rebuild` on every push. Heavy runs are commands for you.
- **One commit per session, STATE.md inside it.** STATE.md (under about 150 lines: one-line decisions, finished sessions with commit ids, next session, open issues, your command results) is updated before the commit, in the same commit `SNN: <title>`.
- **Gate failure.** A failed gate keeps the next phase blocked. Fixes become repair sessions (`R01`, `R02`, …) appended to the phase; finished session cards and commits are never rewritten.
- **Decisions are frozen.** Your 29 Nov decisions (live order, Nifty 200 default with per-stock config, shorts alerted once they pass the gates, auto-renewal with 08:45 readiness, Google Drive backup) are written into SPECS.md in S02 and are prerequisites for every later session.

Paste this to start a session, changing only the number:

```text
Read CLAUDE.md, docs/rebuild/STATE.md and docs/rebuild/sessions/S07.md, and only the SPECS.md sections the card names.
Do exactly session S07. Open or change only the files the card allows; ask me before touching anything else.
Run only the card's test command. Do not run full research, backtests or training.
Update STATE.md, then commit everything as "S07: <title>" in one commit. Print the commands I need to run, and stop.
```

Paths are relative to the repo; `app/` means `src/stock_gplm/app/`. Each table row below is one card.

## Phase 0: signal trust and CI (S01–S14)

Branch `rebuild/p0` from `bdd0366`. The current app keeps running throughout.

| # | Session | Changes (allowed files) | Done when | You run after |
| --- | --- | --- | --- | --- |
| S01 | Workspace | `docs/rebuild/**`, the two source docs while moving them, and one line in `CLAUDE.md`. Predecessor: `bdd0366` | 58 cards exist; STATE.md names S02 | Nothing |
| S02 | Specs freeze | `docs/rebuild/SPECS.md` from the plan's "Specifications fixed before coding" section and your decisions. Docs only | Every later card's SPECS reference resolves to a section; Shadow is explicitly forbidden from pushing | Read it; reply "frozen" or list corrections |
| S03 | CI and small fixture | `.github/workflows/ci.yml` runs `python -m pytest -q tests/rebuild`; `tests/fixtures/golden-small/`: 3 sessions, 2 stocks, cut from your data | CI green on push | Push; turn off the public Tailscale Funnel link |
| S04 | Long fixture | `tests/fixtures/gen_long.py`: deterministic, seeded generator of 80 sessions of 1-minute bars for 3 stocks with known EMA13/EMA20 crosses, pullbacks, swing lows and EMA200 positions on 5m to 60m | Same seed gives identical bytes; 60m EMA200 is defined from session 33 | Nothing |
| S05 | One strategy state machine | `app/strategy_library.py`, `app/live_lab.py`: one store with states Draft, Backtested, Shadow, Active, Paused, Retired, each change carrying version, `effective_from_bar`, actor and reason; live loads only Shadow and Active; `parked` never loaded | A store with 1 Active strategy loads exactly 1; parked never read; illegal transitions refused | Restart the live lab |
| S06 | Owner rules, part 1 | `app/strategy_dsl.py`, `app/strategy_engine.py`: pullback-to-EMA13 entry state and swing stop | Long-fixture tests: near-cross entry, far-cross pullback entry, stop level | Nothing |
| S07 | Owner rules, part 2 | Same files plus `config/strategies/library/owner/ema13x20.json`: "EMA200 ahead by at least k ATR" target, close-below-EMA20 exit, intraday short cut-off | Tests for both exits and the cut-off, long and short | Nothing |
| S08 | Fidelity review | `app/fidelity.py`: answer key = your marked trades plus reviewed windows (SPECS: fidelity); reports caught, missed, extra and skipped-correctly with candle values | Fixture with 3 takes and 1 reviewed window gives the expected counts | Mark reviewed windows for RELIANCE 15m, then run the report |
| S09 | One evaluator, engine side | `app/strategy_engine.py`: one entry-and-exit function used by backtests for every exit type | Batch backtest on the long fixture unchanged from before | Nothing |
| S10 | One evaluator, live side | `app/live_lab.py`: `evaluate()` and `compute_daily_signals()` call that function; old stop and target maths removed | Long fixture fed bar by bar = batch backtest, same entries, stops, targets | Nothing |
| S11 | Trace and "why not" | `app/live_lab.py`, new `app/trace.py`: each signal stores strategy version, bar and every condition's value; `GET /api/why` | A known non-fire returns its failing condition | One "why" on a live stock |
| S12 | Daily replay check | New `app/parity.py`: after 15:35 replay the day, compare with live alerts, write `var/reports/parity/<date>.json`, page banner on mismatch | Injected mismatch caught | Read the first report |
| S13 | Live strategies panel | `app/live_lab.py`, `static/live.html`: list with state and last signal; state change applies from the next candle; audit log; Shadow is evaluated but never pushes | State change applies at the next candle in a test; log row written; Shadow sends no notification | Change one state in market hours |
| S14 | Warm-up, restart, cut-off | `app/live_lab.py`, `app/settings.py`: seed 60 sessions; after a restart, signals younger than one bar are still sent; short cut-off from settings | 60m EMA200 valid on the first live bar; restart test | Confirm Shoonya's intraday square-off time and set it |

**Gate G0 (yours):** 5 trading days where every alert matches the replay and has a trace, and you accept the fidelity review. Tag `gate-0`.

## Phase 1: feed always on (S15–S21)

Branch `rebuild/p1` from `gate-0`.

| # | Session | Changes (allowed files) | Done when | You run after |
| --- | --- | --- | --- | --- |
| S15 | Raw WebSocket collector | `deploy/oracle/live/live_collector.py`: Shoonya WebSocket ticks kept as an append-only raw tick file, built into append-only raw 1-minute `raw-bars.jsonl`; raw files are never rewritten | Recorded tick file gives the expected `raw-bars.jsonl` | Deploy to Oracle with the printed commands |
| S16 | Reconciler | `deploy/oracle/live/reconcile.py`, `app/cloud_link.py`: REST checks only for gaps, stale symbols, suspicious bars and an end-of-day sample within the shared rate budget; only the reconciler writes `bars.jsonl`; after its test passes the PC switches from the old collector's `bars.jsonl` to this reconciled file and never evaluates unreconciled bars (SPECS: raw vs reconciled) | Fixture gap and bad bar are reconciled, raw is untouched, rate budget is respected, and the PC reads only reconciled `bars.jsonl` | Nothing |
| S17 | systemd and calendar | `deploy/oracle/live/systemd/*` units: timer at 08:30 Asia/Kolkata gated by `config/calendar/nse_2026.json`; collector restarts on failure 08:30–15:35 | Gate correct for a holiday, a trading day and Muhurat | Run the `systemctl enable` commands |
| S18 | Readiness states | New `deploy/oracle/live/readiness.py`: reports SERVICE_UP, AUTHENTICATED, SUBSCRIBED by 08:45 and FIRST_DATA_RECEIVED by 09:16; an auth failure is reported at once and left to your auto-renewal, never "fixed" by a restart (SPECS: readiness) | Each state and each failure produces the right message | Watch the first 08:45 and 09:16 |
| S19 | ntfy relay | ntfy on Oracle with an access token; `app/notify_ntfy.py` on the PC; Shadow is evaluated but never pushes | Message format test; a Shadow signal sends no notification | Install the ntfy Android app and subscribe |
| S20 | Heartbeat and watchdog | `app/notify_ntfy.py`, `deploy/oracle/live/watchdog.py`: the PC heartbeat is an authenticated HTTPS publish every minute to a private ntfy topic on Oracle; the Oracle watchdog reports "PC silent" after 3 missed beats | Fires after 3 missed beats on a fake clock; unauthenticated publishes are refused | Nothing |
| S21 | Minute files from the stream | `app/live_stream_archive.py`, `app/cloud_link.py`: publish each session's minute file from reconciled `bars.jsonl`; cloud sync skips covered sessions; nightly check against the official daily candle | Golden-small day with 2 missing minutes published; covered session not downloaded | Next evening, confirm no re-download for live stocks |

**Gate G1 (yours):** 5 trading days where every live session is complete, nothing is downloaded twice, SERVICE_UP, AUTHENTICATED and SUBSCRIBED are green by 08:45, and FIRST_DATA_RECEIVED is green by 09:16. Tag `gate-1`.

## Phase 2: separate processes and the API (S22–S30)

Branch `rebuild/p2` from `gate-1`.

| # | Session | Changes (allowed files) | Done when | You run after |
| --- | --- | --- | --- | --- |
| S22 | Event log | New `app/eventlog.py`: SQLite in WAL mode; idempotency keys, retention and compaction per SPECS: event log | Duplicate bar ignored, conflicting duplicate logged, compaction keeps signals | Nothing |
| S23 | Supervisor core | New `app/supervisor.py`: starts `receiver`, `engine`, `api` (REST, notifier, MCP) and `research`, restarts with back-off, collects 5-second status | Crashing child restarted with growing delay (fake clock) | Nothing |
| S24 | One script and the service | `app/cli.py`, `windows/install-service.ps1`: `gplm start`, `stop`, `status`, `restart <process>` for the four named processes; supervisor as a Windows service | CLI talks to a fake supervisor in tests | Install the service; run `gplm status` |
| S25 | Engine process | New `app/engine/` (moved from `live_lab.py`): reads bars from the event log, writes signals and traces | S10's parity test passes through the process | `gplm restart engine` |
| S26 | Paper tracker | New `app/paper.py`: next-minute-open fills plus slippage from cost settings; stop, target, trail and square-off exits | Fill price, gapped stop and square-off tests | Nothing |
| S27 | Drift monitor | New `app/drift.py`: rule from SPECS: drift (metric, minimum trades, window, threshold, recovery; pause stops phone alerts only) | Pauses at the threshold and not before; recovery needs your approval | Nothing |
| S28 | API, read side | New `app/api/`: REST and event stream for signals, stocks, strategies, processes, why; OpenAPI file; device tokens stored hashed, revocable (SPECS: API security) | Contract tests; revoked token refused | Open the API docs page on the PC |
| S29 | API, write side | `app/api/`, `app/cli.py`: state changes and Took/Skip; confirmations expire after 2 minutes; idempotent actions; audit log; CSRF protection; until the Strategies page exists, approve with `gplm approve <id>` on the PC or the ntfy action button | Repeated Took recorded once; expired confirmation refused; both temporary approval paths work | Nothing |
| S30 | MCP server | New `app/mcp_server.py` over the API: read tools; write tools only raise a confirmation request | Tool list test; write tool returns "waiting for confirmation" | Add it to Claude in VS Code |

**Gate G2 (yours):** kill each process once in a trading day; it comes back, no signal is lost, the phone is told. Tag `gate-2`.

## Phase 3: strategy store, gate, promotion (S31–S37)

Branch `rebuild/p3` from `gate-2`.

| # | Session | Changes (allowed files) | Done when | You run after |
| --- | --- | --- | --- | --- |
| S31 | Strategy store | `app/strategy_library.py`, `app/api/`: create, edit and version strategies; validation rejects look-ahead and missing exits; edits create a new version in Draft | A rule using a future bar is rejected; an edit never changes the running version | Nothing |
| S32 | Live universe | New `app/universe.py`: per-stock add and remove; Nifty 200 default from the NSE MCP; changes shown before they apply | Empty config gives the Nifty 200 fixture; strategy scope only narrows it | Nothing |
| S33 | Gate statistics | New `app/gate_stats.py`: walk-forward windows; random-entry null; one campaign-wide ledger containing every strategy, scope and timeframe ever tested against the same test window; Benjamini–Hochberg over that cumulative family (SPECS: promotion statistics) | Splitting the same tests into batches cannot improve a verdict; economic and statistical checks pass only together | Nothing |
| S34 | Gate runner | `app/gate.py`, `app/cli.py` (registration only): `gplm gate --batch <name>`, resumable; results append to the campaign ledger with windows and all tested hypotheses | Resume skips finished work; prior batches remain in the correction family | Run the gate for Chartink and Gemini on the PC (long) |
| S35 | Recommender and promotion | `app/recommend.py`, `app/api/`: Promote, Keep, Pause, Retire badges with their numbers; promote and demote via the write API; Shadow never pushes | Each badge from fixture metrics | Nothing |
| S36 | Words or form to rule | `app/text_screener.py`, new `app/rule_builder.py`: phrase to DSL with the local LLM, shown back in words; form blocks | 10 sample phrases give the expected DSL | Try 3 of your own phrases |
| S37 | Strategies page, desktop | New `static/strategies.html` on the API: list, filters, detail, backtest, promote and demote | Loads on fixture data without errors | Use it on the PC |

**Gate G3 (yours):** Chartink and Gemini through the gate, and at least one strategy promoted to Shadow from the page. Tag `gate-3`.

## Phase 4: Android app (S38–S48)

Branch `rebuild/p4` from `gate-3`. The app lives in `android/` (Kotlin, Jetpack Compose), sideloaded like Shuddhi.

| # | Session | Changes (allowed files) | Done when | You run after |
| --- | --- | --- | --- | --- |
| S38 | Project and signing | Gradle project, release signing config (keystore outside the repo), CI job that builds the APK. Scaffolding may exceed 5 files if it contains no logic; list every generated file in STATE.md | CI produces a signed debug and release APK | Create the release keystore and keep it backed up |
| S39 | Secure enrolment | Pairing by QR code shown on the PC; token kept in Android Keystore; revocation honoured | Revoked token stops all calls in a test | Pair your phone |
| S40 | API client and offline cache | Retrofit client, Room cache, background refresh; app opens on cached data | Works offline from cache in a test | Nothing |
| S41 | Today screen | Open signals as cards, closed signals with result | UI test on fixture data | Nothing |
| S42 | Notifications | ntfy subscription; full trade in each notification; one notification per setup, updated in place | Payload-to-notification test | Send a test alert |
| S43 | Notification actions | Took, Skip, Snooze with retry until the PC confirms; idempotent | Lost network then retry records once | Tap each action once |
| S44 | Stock screen | Chart with EMA13, EMA20, EMA200 and signals; timeframe switch | Screenshot test | Nothing |
| S45 | Strategies screen | List with badges; promote, demote, state change with confirm | UI test | Promote one strategy from the phone |
| S46 | Alerts and journal | Alert history with outcomes; paper P&L per strategy; your Took and Skip | UI test | Nothing |
| S47 | System screen | One row per named process on the PC and Oracle; Restart and Stop with confirm | UI test | Restart one process from the phone |
| S48 | Real-device acceptance | Checklist run on your phone: mobile data in the office, battery saver on, phone restarted, app killed | Every checklist item ticked | Run the checklist for 2 trading days |

**Gate G4 (yours):** every screen works on office mobile data and an alert reaches the phone within 60 seconds of its candle closing. Tag `gate-4`.

## Phase 5: burn-in, old and new side by side (S49–S50)

Branch `rebuild/p5` from `gate-4`. The old app stays in place and runnable until G5 passes.

| # | Session | Changes (allowed files) | Done when | You run after |
| --- | --- | --- | --- | --- |
| S49 | Parallel run and rollback | `app/compare_old_new.py`, `windows/rollback.ps1`: old and new run together; daily comparison of their signals; `gplm rollback` switches back to the old app in one command | Comparison report from fixture logs; rollback tested on a dry run | Start both; try the rollback once outside market hours |
| S50 | Burn-in report | New `app/burnin.py`, `app/cli.py` (registration only): `gplm burnin` shows each pass condition per day (uptime, freshness, replay match, alert latency, CI) | Correct report from fixture logs | Run it for 10 trading days |

**Gate G5 (yours):** 10 trading days with every pass condition met. Tag `gate-5`.

## Phase 6: clean-up, nightly promotion and backup, after G5 (S51–S58)

Branch `rebuild/p6` from `gate-5`.

| # | Session | Changes (allowed files) | Done when | You run after |
| --- | --- | --- | --- | --- |
| S51 | Retire the old run path | `Start_StockGLPM_Web.bat`, `windows/*.ps1`: the old live lab, `live.html`, `index.html` and `dashboard.py` leave the run path; the code stays in git at `gate-5` | `gplm start` runs only the new processes; CI green | Nothing |
| S52 | Research move, batch 1 | About 20 research modules (`owner_*`, `cross_*`, `ema_*`) move to `research/` with imports fixed. A mechanical move may exceed 5 files if logic is unchanged except imports; list every moved file in STATE.md | CI green; moved commands still start | Nothing |
| S53 | Research move, batch 2 | About 20 more (`phase_*`, `move_*`, `stock_*`, `pattern_*`). Same mechanical-move exception and STATE.md list | Same | Nothing |
| S54 | Research move, batch 3 | The rest (`m56*`, `tune*`, `discover*`, others). Same mechanical-move exception and STATE.md list | Same; `app/` holds only live code | Nothing |
| S55 | Archive parked | `config/strategies/parked` moved to `archive/` with a README | Nothing loads from it; CI green | Nothing |
| S56 | Nightly evaluate-and-promote | New `app/nightly.py`: after the close, re-test enabled strategies only on data after their last gate (new out-of-sample), refresh badges, propose tomorrow's set for your approval; never re-tunes on the test window | Proposal from fixture data; nothing changes without approval | Approve or reject the first proposals |
| S57 | Backup archive, local | `app/backup.py`, `app/cli.py` (registration only): `gplm backup --dry-run` measures size; one 7-Zip archive per trading day (AES-256, `-mhe=on`), SHA-256 manifest; `restore` and `verify` | Round trip on a 2-file sample: archive, restore, hashes match | Install 7-Zip; run the dry run and put the total size in STATE.md |
| S58 | Backup upload, retention gate | `app/backup.py` (upload part), `app/cloud_retention.py`, `app/cli.py` (registration only): incremental rclone upload with `--drive-stop-on-upload-limit`; before deletion, `rclone about` proves free Drive space and the Windows service account reads rclone credentials and the encryption password without a prompt; Oracle deletion refused until a verified backup exists; warning at 80% full and backfill pauses first | Deletion refused without all checks; fake-disk warning works; non-interactive service-account credential test passes | `rclone config` for Drive, store the password in Credential Manager, run the first upload |

**After the rebuild (not sessions yet):** results-day and corporate-action warnings, position sizing and exposure caps, a prefilled order link to the broker app, and broker trade-book import. Each becomes its own small session when you want it.

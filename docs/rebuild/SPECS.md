# Frozen rebuild specifications

Frozen in S02 on 29 Nov 2026. Later sessions build to these specifications. Changing one requires a new decision recorded in `docs/rebuild/STATE.md`.

## Fidelity answer key

- Positives are the owner's marked trades in `owner_trades.csv`.
- Negatives are the reviewed windows the owner marks by stock, timeframe and date range. Inside a reviewed window, every cross the owner did not mark is a deliberate skip. Outside reviewed windows, unmarked fires are reported as unreviewed, not as errors.
- Times are candle start times in IST, as TradingView shows them. The signal candle is the candle whose close completes the rule; the fill is the next candle's open.
- A match has the same stock, timeframe and side, with the signal candle within one candle of the owner's marked entry candle.

## One strategy state machine

- States are Draft, Backtested, Shadow, Active, Paused and Retired. The strategy library's state is the one store; there is no second registry file.
- Each change records the version, `effective_from_bar`, actor (owner, recommender or drift monitor) and reason.
- Live evaluates Shadow and Active. Only Active pushes alerts. **Shadow never pushes**, from the first notification-capable session onward.
- Any edit creates a new version in Draft.

## Frozen decisions — live universe

- The live universe is configured per stock and defaults to the Nifty 200.
- A strategy's scope may narrow the live universe, but may not expand it.
- NSE cash-equity stocks are first priority. F&O, options, ETFs and index-relative work are deferred.

## Frozen decisions — shorts

- A short strategy that passes the same Backtested -> Shadow -> Active gates is alerted like any other signal.
- Cash-market shorts are intraday only: every short alert carries a square-off time, no short entry is alerted after the configured cut-off, and backtests apply the same rule.
- The cut-off is a setting that must match Shoonya's intraday (MIS) square-off time, which brokers moved earlier after the closing auction session began on 3 Aug 2026.
- Daily and weekly short signals stay warnings until F&O is in scope.

## Frozen decisions — roll-out order

- Roll out the owner EMA13xEMA20 rules first (must), then the 86 Chartink strategies, then the Gemini strategies the recommender proposes.
- Parked strategies never load.

## Processes and transports

- PC processes are `receiver`, `engine`, `api` (REST, notifier, MCP) and `research`.
- There is no cloud spend; the PC runs the live engine and API.
- Alerts go PC -> ntfy relay on Oracle -> phone.
- The PC heartbeat is an authenticated HTTPS publish to a private ntfy topic watched by the Oracle watchdog.
- The phone reads detail from the PC API over Tailscale.

## Raw versus reconciled data

- Raw WebSocket ticks and raw 1-minute `raw-bars.jsonl` are append-only and never rewritten.
- Only the reconciler writes `bars.jsonl`, the dataset used for signals and minute files. Each bar records its source (stream or REST), retrieval time and the reason for any patch.
- The PC keeps reading the old collector's `bars.jsonl` until the reconciler session passes its test, then switches in that documented commit. It never evaluates unreconciled bars.
- REST is called only for gaps, stale symbols, suspicious bars (OHLC inconsistent or a jump beyond a set limit) and an end-of-day sample, inside one rate budget shared with backfill. It is not called for every candle.

## Readiness states

- SERVICE_UP, AUTHENTICATED and SUBSCRIBED must be green by 08:45; FIRST_DATA_RECEIVED by 09:16.
- An authentication failure is pushed at once and left to the owner's auto-renewal. A restart is never treated as a fix for an expired session.

## Event log

- SQLite is the operational ledger, not the history store. Bars are kept for 30 trading days (the minute files are the history); signals, outcomes, traces and audit rows are kept permanently.
- Idempotency keys are stock, timeframe, bar time and source for bars; and strategy, version, stock, timeframe and bar time for signals.
- An exact duplicate is ignored. A conflicting duplicate is logged and the first one wins.
- Compaction runs after 15:35.

## Drift rule

- The metric is average net R per closed paper trade. There is no decision before 20 closed trades. The window is the last 30 trades.
- Pause when the window's average falls below the lower 5th percentile of the backtest's bootstrapped average for the same number of trades.
- Pause stops phone alerts only; evaluation and paper trading continue.
- After the window is back inside the band for 20 trades, the recommender proposes re-activation and the owner approves it.

## Promotion statistics

The backtest is the first gate and Shadow is a short second gate. The app recommends each move; nothing is promoted automatically.

| Stage | What happens | Recommended for the next stage when (defaults, editable) |
| --- | --- | --- |
| Backtested | Run on its scope with real costs; development through 13 Aug 2026, test from 14 Aug 2026 | Test window has at least 30 trades, average net R above 0 after `gplm.json` costs, profit factor at least 1.2, positive average net R in at least 2 of 3 equal test-window parts, and beats random entries after campaign-wide multiple-testing correction |
| Shadow | Fires live and is paper-traded; never sends a phone alert or any other push | At least 20 paper trades or 15 sessions, live signals equal replay every day, and paper results are inside the backtest's expected range |
| Active | Sends phone alerts and is paper-tracked | Live results remain inside the expected range; otherwise the drift monitor pauses it and tells the owner |
| Retired | Off; history kept | The owner may return it to Backtested at any time |

- Every gate run records its windows: development through 13 Aug 2026 and test from 14 Aug 2026 to the run date.
- The test window is never used to choose parameters. A parameter change is a new version that starts again at Backtested.
- The null is 1,000 random-entry strategies with the same side, frequency and exit, producing a p-value.
- The multiple-testing family is the whole research campaign. One ledger holds every strategy, scope and timeframe ever tested against the same test window. Benjamini–Hochberg at 10% runs over that cumulative ledger, so splitting tests into batches cannot help.
- Economic thresholds also apply: at least 30 trades, average net R above 0 after `gplm.json` costs, profit factor at least 1.2, and positive average net R in at least 2 of 3 equal parts of the test window.
- The nightly job in S56 judges only on data after a strategy's last gate.
- Recommendation badges show Promote, Keep, Pause or Retire with trades, average net R, profit factor, null-test result and source stage. Promote and Demote require confirmation, take effect from the next candle and are logged. An owner override is allowed and recorded as an override.

## API security

- There is no public port. The phone connects privately over Tailscale.
- Device tokens are stored hashed on the PC and in Android Keystore on the phone, and are revocable from the System page.
- Write actions require confirmation that expires after 2 minutes, are written to an audit log and are idempotent. A repeated Took or Skip counts once.
- Until the Strategies page exists, confirmation requests are approved with `gplm approve <id>` on the PC or an action button on the ntfy notification.
- The browser page uses a CSRF token.

## Oracle storage while deletion is paused

- A warning is pushed at 80% disk use.
- Backfill pauses before the collector is ever affected.
- Deletion resumes only for files covered by a verified backup.

## Backup scope

- 750 GB is Google Drive's daily upload cap, not the backup size. S57 measures the real size with `gplm backup --dry-run` before any upload.
- The backup uses the owner's existing Drive space, so there is no new spend. If it does not fit, the scope narrows to minute history first.
- Before S58 enables backup-gated deletion on Oracle, `rclone about` must show enough free Drive space and the Windows service account must read both the rclone credentials and encryption password without a prompt.

## Card references

Every non-`none` `SPECS sections to read` reference in the later session cards resolves as follows:

- **Fidelity answer key:** S08
- **One strategy state machine:** S05, S09, S10, S13, S19, S25, S29, S31, S35, S36, S37, S42, S45, S55, S56
- **Frozen decisions — live universe:** S32
- **Frozen decisions — shorts:** S07, S14
- **Processes and transports:** S17, S18, S20, S23
- **Raw versus reconciled data:** S15, S16, S21, S50
- **Readiness states:** S17, S18, S21, S50
- **Event log:** S22, S23, S25, S28
- **Drift rule:** S27
- **Promotion statistics:** S33, S34, S35, S37, S45, S56
- **API security:** S19, S20, S28, S29, S30, S31, S35, S37, S38, S39, S40, S42, S43, S45, S47, S48
- **Oracle storage while deletion is paused:** S57, S58
- **Backup scope:** S57, S58

# Stock GPLM — Live App Rebuild Plan

Nov 29, 2026 · @Gurunath M

Status (29 Nov 2026): plan frozen; S01 done; build continues with S02. Progress is tracked in docs/rebuild/STATE.md.

## Summary

Keep the data layer, rebuild the live app. The cloud storage, transfer ledgers, raw-file rules, strategy DSL and backtest engine are sound and worth keeping. The live signal service (`live_lab.py`, 2,084 lines) and the page (`live.html`, one 94 KB file) are where the 50% comes from, and patching them further will not get to 100%.

Reviewed: branch `feature/m6-prd-v1` at commit `bdd0366` (29 Nov 2026), 591 files, plus the three research notes in this project. Every issue you raised traces to a specific cause in that code (next section).

The rebuilt app does four things reliably:

1. Collects live 1-minute candles on Oracle every trading day without you touching it, using the configured auto-renewal.
2. Runs only the strategies you switch on, through the same engine the backtests use, so a live signal and its backtest always agree on entry, stop and target.
3. Pushes each signal to your phone within about 60 seconds of the candle closing.
4. Gives you a Strategies page to add, edit, test, enable and disable strategies, and a mobile-first web app built page by page.

One honest note up front: the research so far (EMA13 x EMA20, 59 signal families on RELIANCE, the recency check) found no strategy with a proven edge after costs. So the app's first job is to fire *your* signals correctly and track each one as a paper trade, so real forward evidence builds up. It should not dress up weak strategies as HIGH confidence.

The step-by-step build, one VS Code session at a time: Build sessions

## Signal trust comes first

Wrong signals are the core problem, so they are fixed and proven before any work on feeds, apps or pages. "Right signal" has three layers. Each needs its own fix and its own proof, because a failure in any one looks the same to you: an alert you do not trust.

| Layer | Question | Status today | Proof it is fixed |
| --- | --- | --- | --- |
| 1. Rule fidelity | Does the coded rule match what you mean? | Fails. Your rules (pullback entry, swing stop, EMA200 target or EMA20 close exit) are not live. The only EMA13 x EMA20 strategy live is `O1-001`, a plain cross from the parked folder with a default ATR exit | Your marked trades (`owner_trades.csv`, 78 takes) used as the answer key: the rule fires on them and every miss or extra is explained |
| 2. Engine correctness | Does the live engine fire exactly what the rule says, on complete data? | Fails. 404 strategies load (112 library + 292 parked); 120 swing-exit strategies get no live stop or target; on/off is ignored; warm-up is too short for 60m EMA200; restarts hide signals | Every day, live alerts equal a backtest replay of that day, bar for bar, checked automatically after the close |
| 3. Signal quality | Does the rule make money after costs? | Unproven. Research so far shows no edge for the mechanical cross; your own picks did better than the crosses you skipped | Paper results per strategy, shown with trade counts; drift monitor pauses a strategy that falls below its backtest |

Layers 1 and 2 are engineering and can be fully fixed. Layer 3 is research. The app's job there is to measure honestly, not to promise.

### Phase 0 becomes "signal trust"

1. **Cut the live set to what you choose.** Parked strategies never load. Day one runs only your EMA13 x EMA20 rules; everything else stays off until you switch it on.
2. **Encode your rules exactly**, from `config/research/owner_strategy.json`, as one live strategy with its own entry, stop and exits. No default ATR exits.
3. **Fidelity review against your marked trades.** A report lists, per stock and timeframe: your takes the rule caught, takes it missed, and crosses it fired that you would skip, each with the candle values. You mark disagreements; I adjust the rule until you agree. The earlier research matched 64 of your 78 takes to a cross within 4 candles, so the 14 misses are the first thing to explain.
4. **A trace on every signal.** Each alert stores the strategy version, the bar it fired on, and the indicator values that made each condition true. A "why not" query answers "why did RELIANCE 15m not fire at 11:15?" with the condition that failed.
5. **One engine, live and replay.** Live alerts and backtests run through the same code and the same exits. A replay of each day runs after 15:35 and must match the live alerts exactly; any difference sends a phone alert.
6. **A live-strategy control, available now.** A "Live strategies" list on the current page and in the API shows each strategy that is running: name, version, stocks, timeframes, last signal, and an on/off switch. A switch takes effect from the next candle with no restart, and every change is logged with time and before/after.

**Gate:** for 5 trading days, every alert matches the replay, every alert has a trace, and you agree with the fidelity report on your marked trades. Only then does the build move on to phase 1.

## What I found

Each of the five issues has a cause you can point to in the code. Paths are relative to the repo.

### 1. The right signals do not fire

- **Your own strategy is not in the live engine.** The EMA13 x EMA20 rules (pullback entry, swing stop, EMA200 target or close below EMA20) live only in research programs (`app/owner_strategy.py`, `owner_plans.py`, `cross_lab.py`). No library file the live lab loads contains them.
- **Dead strategies are switched on.** `live_lab.main()` loads `config/strategies/library` *and* `config/strategies/parked` by default. Parked holds about 250 strategies your own tests marked DEAD, RARE or BLOCKED, and none of them carry `enabled: false`, so they all run live and drown the signals you care about.
- **Enable/disable is ignored live.** The library's on/off state lives in `state.json` in a writable folder, but the live lab passes a throwaway folder (`_unused-writable`), so nothing you switch off stays off in the live view.
- **Stops and targets are missing for most live signals.** `Lab.evaluate()` reads only `stop_atr` / `target_atr`. The Chartink library uses swing-stop exits (`exit_profiles.trend`, 0.2% below the swing low, 2R target), so most live rows show no stop or target and are tracked only by a time limit.
- **Two signal engines that disagree.** The *Signals* pane (live stream) and the *Algorithm signals* pane (`compute_daily_signals`, stored candles) evaluate the same strategies separately, with different exits and different data, so the same setup can show two different stops.
- **Not enough history for slow indicators.** The collector warms up 10 calendar days and the PC seeds 25 sessions. A 60m EMA200 needs about 32 sessions of bars just to exist, more to settle, so EMA200 rules on 30m/60m are computed on too little data.
- **Nothing runs without the collector.** `Lab.loop()` waits until Oracle's heartbeat leaves `STARTING`/`AUTH_FAILED`. If the token has expired, the whole signal loop stalls, even for signals that need only stored candles.
- **Restarts hide signals.** After a restart every rebuilt signal is marked catch-up and is never notified. The first bar evaluated per symbol and timeframe never counts as a fresh cross.

### 2. Mobile is jumbled

- The page is a desktop trading workstation squeezed down: three panes at 290 / 620+ / 360 px, a 12-column signals table and a 13-column history table. On a phone it hides columns with `nth-child` CSS rules, so the wrong column disappears whenever a column is added.
- `body { overflow: hidden }` plus nested scroll panes means fingers get stuck scrolling inside a table instead of the page.
- Every 15 seconds, and on each push event, the page refetches the whole `/api/state` (all signals, all symbols, 300 algorithm rows) and redraws every table with `innerHTML`. On a phone over Tailscale Funnel this is slow and resets scroll position.
- Fonts and the chart library come from Google Fonts and jsDelivr, so a slow mobile connection shows an unstyled page first.

### 3. The desktop page is not UX friendly

- Everything is on one *Workspace* screen: watchlist, signals, algorithm signals, market activity, chart and details. The status bar alone has seven cells.
- Space goes to the wrong things. KPI cards in *Data link* explain what a number is not ("does not establish all training is complete") instead of saying what to do. *Behaviour* and *Visitors* take full tabs for low-value information.
- The core question, "what should I look at right now, with entry, stop and target", has no single answer view. *Agree* counts how many weak strategies fired together, which reads like strength but is not evidence.

### 4. The cloud push is not always on

- **Daily manual login.** Shoonya moved to OAuth (GenAcsTok). The token is pasted from a browser redirect on the page and lasts about 23 hours. Miss it and the collector stops with `AUTH_FAILED`.
- **The collector only starts when the PC asks.** `Start_StockGLPM_Web.bat` calls `/api/collector/start`. There is a cron watchdog for `cloud_sync.py`, but none for `live_collector.py`. If the PC is off at 09:15, or the collector crashes mid-day, nothing restarts it.
- **REST polling, not streaming.** Every minute the collector calls `get_time_price_series` once per symbol with a 0.12 s pause. That is fine for 64 symbols, but it scales linearly and shares the API limit with the backfill job.
- **The PC side reconnects every 5 seconds over one SSH `tail -F`.** Windows sleep, Wi-Fi changes or an SSH hang show up as a stale feed with no alert to your phone.

### 5. Minute files are downloaded again

- The live stream is written to a journal, but it becomes a usable minute file only if all 375 minutes of the session arrived and agree (`live_stream_archive.py`). One missed minute (late start, reconnect, a crash) and the whole session falls back to the full download after 16:30.
- The stream covers only the 64 watchlist symbols. The other \~2,300 universe symbols always come through the post-close download.
- The download path (`cloud_sync.py` on Oracle, then `cloud_retention.py` on the PC) is a separate pipeline with its own ledger, so the same day is handled twice.

## What "working" means

The PRD objective, ranked cost-adjusted opportunities with entry, stop, target and evidence, becomes these checks. Each one can be measured, and the rebuild is done when all of them pass for 10 straight trading days.

| Area | Pass condition |
| --- | --- |
| Feed uptime | SERVICE_UP, AUTHENTICATED and SUBSCRIBED by 08:45 and FIRST_DATA_RECEIVED by 09:16 on every NSE trading day, with no PC needed and no manual login tap |
| Freshness | A completed 1-minute bar reaches the PC within 20 s of the minute's close; a stale feed (over 120 s) sends a phone alert |
| Signal correctness | For any enabled strategy, the live signal list for a day equals a backtest replay of that day, bar for bar (same entry, stop, target) |
| Your strategy | EMA13 x EMA20 (your rules, with your parameters) fires live on the stocks and timeframes you pick |
| Alert latency | Phone notification within 60 s of the signal candle's close |
| Minute files | Watchlist sessions come from the live stream with no re-download; gaps of a few minutes are patched, not the whole day |
| Strategy control | Add, edit, enable or disable a strategy from the web page; it takes effect on the next candle without a restart |
| Mobile | Every page usable on a 390 px phone: no sideways scrolling, no hidden numbers, tap targets 44 px or larger |
| Honest labels | Confidence comes only from out-of-sample or paper results, shown with the trade count; anything else says "no evidence" |

## Keep vs rebuild

About a third of the code is kept as it is, the live app is rebuilt, and the one-off research programs move out of the app's way.

| Part | Decision | Why |
| --- | --- | --- |
| Raw data rules, triplets, SHA-256 receipts, `transfer_ledger.py`, `cloud_retention.py` | Keep | Correct and audited; they solve a problem that is already solved |
| `strategy_dsl.py` (2,037 lines), `strategy_engine.py`, `strategy_library.py` | Keep, extend | The DSL already covers EMA, RSI, MACD, swing levels, HTF context. Add the few pieces your strategy needs (stateful pullback entry, "EMA200 ahead" target, EMA20 trail) |
| Costs (`costs.py`, `gplm.json` schedule), trading calendar, minute adapter | Keep | Used by every backtest; live must use the same ones |
| Text screener (`text_screener.py`) | Keep, reuse | Becomes the "describe it in words" box on the Strategies page |
| `live_collector.py` (REST polling) | Rewrite | Move to the Shoonya WebSocket feed with REST used only to fill gaps; run under systemd |
| `cloud_sync.py` | Keep, trim | Still needed for the 2,300 non-watchlist symbols and old backfill |
| `live_lab.py`, `cloud_link.py` Stream, `live.html`, `index.html`, `dashboard.py` | Replace | One process does fetching, signals, behaviour, LLM explain, HTTP and auth; the page is one 94 KB file. A clean split is cheaper than more patches |
| `config/strategies/parked` (\~250) | Archive | Stays in git for the record; never loaded live |
| \~60 research modules in `app/` (`owner_*`, `cross_*`, `ema_*`, `phase_*`, `move_*`, `m56*`, `tune*` …) | Move to `research/` | Kept and runnable, but out of the live import path, so a change to research cannot break the live app |
| Behaviour profiles, Visitors tab, pre-market strip | Park | Low value today; can come back later as small widgets |

## Target architecture

The PC runs everything and Oracle stays on the free tier (decided 29 Nov 2026, no cloud spend). Oracle does only what must be always on and cheap: collect live bars, keep session files and backfill, and relay push alerts. The PC is the brain and the live engine: training on the GPU, the strategy store, matching every closed candle, the event log and the API. Frontends (Android app, Claude through MCP) talk only to the engine API.

&#91;embedded content: target architecture · Oracle, PC, phone\]

**What this asks of the PC.** With the engine at home, the PC becomes the one thing that must be up from 09:00 to 15:35. It needs: the engine as a Windows service that starts on boot and restarts on failure; sleep and automatic update restarts blocked in market hours; a UPS for the PC and the router, since a power cut stops everything. The notifier on Oracle checks a heartbeat from the PC each minute and pushes "PC silent since 10:42" to your phone if it stops, so a dead PC is never mistaken for a quiet market.

**One engine for research and live.** Training, backtests and the live engine use the same feature code, DSL and exits on the same PC. A model or rule is never run live on indicators computed differently from how it was tested, and the daily replay check proves it.

### Processes on the PC

The PC side runs as four processes from one code base, talking only through the event log, so a crash in one never takes down the others (decided 29 Nov 2026).

| Process | Job | Live status it reports |
| --- | --- | --- |
| `receiver` | Takes reconciled bars from Oracle, writes minute files | Last bar time, lag behind the market, missing minutes today |
| `engine` | Closed candles to signals, trace, paper trades | Last candle evaluated, strategies running, signals today, evaluation errors |
| `api` | REST, event stream, notifier and MCP | Connected clients, last alert sent, push failures |
| `research` | GPU training, backtests, nightly replay and recommendations | Job running, progress, GPU and memory use, last finished job |

**One command to run them.** A small supervisor starts all four in order, restarts any that dies (with a back-off so a crash loop cannot spin), and stops them cleanly. One script drives it: `gplm start`, `gplm stop`, `gplm status`, and `gplm restart <process>`. The supervisor itself is the Windows service that starts on boot.

**Observability on the frontend.** The System page and the app show one row per process, Oracle's collector, store and relay included: state (running, degraded, stopped), uptime, seconds since its last heartbeat, the status line from the table above, errors in the last hour, and restarts today. Each process reports every 5 seconds. A state change (stopped, restarted, degraded) is pushed to your phone. Restart and Stop buttons sit on each row, with a confirm step, and every action is logged.

### Ready by 08:45 on every trading day

Oracle's collector and alert relay must be up and checked by 08:45 IST on every exchange working day, using the auto-renewal you have already configured.

1. **Calendar-driven start at 08:30.** A systemd timer fires daily at 08:30 Asia/Kolkata. It checks the NSE calendar (`config/calendar/nse_2026.json`: weekdays open except the listed closed dates; special sessions such as Muhurat only with their configured hours) and on a working day starts the collector and the relay. On a closed day it does nothing and logs why.
2. **Readiness check by 08:45.** The check confirms the renewed Shoonya session answers, the WebSocket connects and subscribes every live symbol, the relay can push, and the PC heartbeat is arriving. Pass: "Ready for market" on your phone at 08:45. Fail: the exact reason, then a retry every minute until 09:10 with an alert at each change.
3. **Kept alive in market hours.** systemd restarts the collector if it stops between 08:30 and 15:35, and the restart is reported on the System page and pushed to the phone.
4. **Next year's calendar.** Only 2026 is loaded. On 1 December the system starts reminding you if the 2027 holiday list is not in place. If a day is not in any calendar, the collector runs anyway, because an idle run on a holiday is harmless and a missed trading day is not.

**How the phone reaches the PC.** Alerts never need to reach your PC: the PC sends each alert out to the ntfy relay on Oracle, and ntfy pushes it to the phone, so the PC opens no public port. The PC heartbeat is an authenticated HTTPS publish every minute to a private ntfy topic on Oracle, watched by the Oracle watchdog. The PC accepts private connections from your own devices over Tailscale, guarded by device tokens (see API security below). When you open the app for more detail, it reads the engine API over Tailscale on mobile data, which avoids the office network. The full trade (stock, timeframe, entry, stop, target, evidence) is in the notification itself, so the app is optional for acting on an alert. If you later want the engine on Oracle after all, the same code runs there with a config change.

**API and MCP.** The engine exposes one API: REST for current state, a live event stream for changes, and an MCP server built on the same calls. The Android app uses REST and push; Claude and other agents use MCP to read signals, run backtests and propose strategy changes. Anything that changes live behaviour (switching a strategy on, approving a bundle) needs your confirmation. Until the Strategies page exists, use `gplm approve <id>` on the PC or the action button on the ntfy notification.

## Strategies page

A dedicated page where every strategy is listed, and only the ones you switch on reach the live engine. It is the single source of truth: the live service reads the same store, so a change applies from the next completed candle with no restart.

### List view

One row per strategy, with filters for status, timeframe, side and origin (yours, Chartink, agent, discovered):

| Column | Shows |
| --- | --- |
| On / off | Toggle; turning one on asks which stocks and timeframes |
| Name | Your name for it, plus the rule in words on hover |
| Scope | Stocks (one, a list, Nifty 50/100/200, a sector) × timeframes |
| Status | Draft → Backtested → Shadow → Active → Retired (or Paused), plus the recommended next step |
| Out-of-sample | Trades, average net % after costs, win %, from data after 13 Aug 2026 |
| Paper | Live paper trades since it was switched on, same measures |
| Last signal | Date, stock and timeframe of the most recent fire |

### Add and edit

- **Three ways to write the entry:** plain words through the text screener ("EMA13 crosses above EMA20 and RSI14 above 50"), a form with dropdowns for the common blocks (cross, above/below, pullback to, within N ATR), or the DSL expression directly. All three save the same DSL, and the page shows it back in words so you can check it was understood.
- **Exit as its own block:** stop (swing low with buffer, % or ATR), target (R multiple, EMA level such as EMA200 "if far enough ahead", %), trail (close below EMA20), time limit and intraday square-off.
- **Validation before save:** the DSL parser rejects unknown functions, look-ahead (any `[-1]` future reference) and missing exits. A saved strategy starts as Draft and off.
- **Versioning:** every edit is a new version (the library already keeps `.history`). Signals and paper trades record the version that produced them, so editing never rewrites old results.

### Test before going live

- **Backtest button:** runs this one strategy on its scope with real costs, split at 13 Aug 2026 (dev before, test after), and shows trades on the chart plus the summary row. Small scopes run in the app; big ones queue a command for you to run on the PC, as now.
- **Replay a day:** pick a date and see exactly which signals it would have fired, candle by candle. This is the same check used to prove live and backtest agree.

### Promotion: backtest, shadow, active

The backtest is the first gate and does most of the filtering. Shadow is a short second gate. It catches what a backtest cannot: live data gaps, fills, and a rule that only looked good because many were tried. The app recommends each move and you make it with one tap; nothing is promoted on its own.

| Stage | What happens | Recommended for the next stage when (defaults, editable) |
| --- | --- | --- |
| Backtested | Run on its scope with real costs; dev up to 13 Aug 2026, test after | Test window: at least 30 trades, average net R above 0 after `gplm.json` costs, profit factor at least 1.2, positive in at least 2 of 3 equal test-window parts, and better than random entries after campaign-wide multiple-testing correction |
| Shadow | Fires live and is paper-traded; no phone alert | At least 20 paper trades or 15 sessions, live signals equal the replay every day, and paper results inside the backtest's expected range |
| Active | Phone alerts, paper-tracked | Stays while live results stay inside the range; the drift monitor pauses it and tells you if they fall below |
| Retired | Off; history kept | You can bring it back to Backtested at any time |

Each strategy shows a recommendation badge (Promote, Keep, Pause, Retire) with the numbers behind it: trades, average net R, profit factor, the null-test result and the stage it came from. Promote and Demote are buttons on the Strategies page and in the app, with a confirm step; changes take effect from the next candle and are logged. You can override a recommendation, for example to put your own EMA13 x EMA20 rules straight on Active, and the log records that it was an override.

This also settles which Gemini strategies are "promising": all 7, and all 86 Chartink strategies, go through the backtest, and the recommender proposes which move to Shadow.

### Day one

Roll-out order (decided 29 Nov 2026), each wave going live only after the one before passes the signal-trust checks:

1. **Your EMA13 x EMA20 rules**, encoded exactly from `config/research/owner_strategy.json`. Must have.
2. **Chartink strategies**: 86 in `chartink.json` (36 daily, 22 on 5m, 17 on 15m, 9 on 60m, the rest weekly, monthly and 30m).
3. **The promising Gemini strategies** from the 7 in `gemini-neon.json` (4 daily, 2 on 15m, 1 on both 5m and 15m), chosen by you.

Everything else, including the \~290 parked strategies, stays off.

## Web and mobile UX

Five pages instead of one crowded workspace, designed phone-first and then widened for the desktop. Each page answers one question.

| Page | The question it answers | What it shows |
| --- | --- | --- |
| Today (home) | What should I look at right now? | Open signals as cards: stock, timeframe, strategy, entry, stop, target, risk %, minutes since signal, evidence (trades + avg net) or "no evidence". Then today's closed signals with result. Nothing else |
| Stock | What is happening on this stock? | Chart with EMA13/20/200 and signals marked, timeframe switch, open and past signals for that stock, which strategies are on for it |
| Strategies | What runs, and how has it done? | The page described above |
| Alerts | What was I told, and how did it end? | Every notification with its outcome (target, stop, trail, time, square-off) and running paper P&L per strategy |
| System | Is everything healthy? | Feed status, last bar time, token expiry, collector and sync on Oracle, minute coverage per day, errors. Buttons: log in, restart collector, retry a stock |

### Layout rules

- **Cards on phones, tables on desktop.** A signal is a card under 768 px and a table row above it, from the same data. No column hiding by position.
- **The page scrolls, not the panes.** No `overflow: hidden` on the body, no nested scroll areas except the chart.
- **A bottom tab bar on phones** (Today, Stock, Strategies, Alerts, System), top nav on desktop. Tap targets 44 px or larger.
- **Small updates, not full redraws.** The server pushes only what changed (a new bar, a new signal, a status change) over one event stream; the page patches that card. Scroll position and an open chart are never reset.
- **Fonts and chart library served from the PC**, so the page looks right on a weak signal and works offline on the LAN.
- **One status line, not seven.** A single dot at the top (green, amber, red) with a one-line reason; tap opens the System page.
- **Installable on the phone** (web app manifest), so it opens like an app from the home screen over your Tailscale address.

## Build plan

Phase 0 patches today's app so it is useful this week; phases 1 to 5 build the new one beside it and switch over only after the checks pass. Phase 6 cleans up, runs nightly promotion, then adds Google Drive backup in S57–S58.

&#91;embedded content: build phases · 6 phases, each with its gate\]

Working rules, as in `AGENTS.md`: I build each phase and run small targeted tests; each phase also ships a test program you run on the PC for the full check. The old live lab keeps running until phase 4 passes, so there is never a day with no app. Phases 1 and 3 can be built in parallel because the feed and the strategy store do not depend on each other.

Each session runs as a fresh `codex exec`; Claude then reviews its diff, targeted test output, STATE.md and commit against the card, uses `codex exec resume` for follow-ups, and records the verdict in STATE.md. Implementation is limited to five files except logic-free Gradle scaffolding and mechanical research moves (imports excepted), whose generated or moved files must all be listed in STATE.md. A session adding `gplm backup`, `gplm gate` or `gplm burnin` may also edit `app/cli.py` only to register that subcommand.

## Decisions and risks

### Decisions I need from you

I will ask these one at a time in chat. My suggested answer is in brackets.

1. **Daily Shoonya login.** Decided 29 Nov 2026: auto-renewal is already configured on Oracle. The requirement is that collection and the alert relay are up and verified by 08:45 IST on every exchange working day, with no tap. See "Ready by 08:45" under Target architecture.
2. **Phone alerts channel.** (Telegram bot: free, instant, works on phone and desktop, supports buttons.) Alternatives: ntfy (no account), email, or browser push only.
3. **Where the signal service runs.** Decided 29 Nov 2026: the PC runs the brain and the live engine and API; Oracle stays on the free tier for collection and the push relay only. No cloud spend.
4. **Watchlist size for live.** Decided 29 Nov 2026: the live universe is configurable per stock (add or remove any stock, or a named list, from the app), and when nothing is configured it defaults to the current Nifty 200. Nifty 200 membership is refreshed from NSE when the index is rebalanced, and the change is shown before it applies. A strategy's own scope can only narrow this universe, never widen it.
5. **Short side.** Decided 29 Nov 2026: a short strategy that passes the same Backtested → Shadow → Active gates is alerted like any other signal (this replaces the PRD v1 long-only rule). Cash-market shorts are intraday only and must be bought back the same day, so short alerts carry a square-off time; no short entry is alerted after the cut-off, and backtests apply the same rule. The cut-off must match Shoonya's intraday square-off time, which brokers moved earlier after the closing auction session began on 3 Aug 2026; it is a setting, to be checked against Shoonya before phase 0 ends. Daily and weekly short signals cannot be held overnight in cash, so they stay as warnings until F&O is in scope.

### Risks

| Risk | Effect | What the plan does about it |
| --- | --- | --- |
| Shoonya changes OAuth or WebSocket behaviour | Feed stops | REST fallback kept; System page and phone alert on any auth failure |
| WebSocket ticks miss a minute | Wrong or late candle | REST checks gaps, stale symbols, suspicious bars and an end-of-day sample within the shared rate budget; each reconciliation is logged |
| PC sleeps or Windows updates | No signals | Windows service with auto-restart, sleep disabled in market hours, phone alert when the PC stops reporting |
| Rebuild takes longer than patching | Weeks with a half-working app | The old live lab keeps running until the new one passes its phase check; phases ship one at a time |
| Strategies still have no edge | A working app showing losing trades | That is a result, not a bug. Paper tracking makes it visible early, and the Strategies page makes it quick to switch things off |

### Honest caveats

- A working app does not make a profitable strategy. On current evidence, costs of about 0.2 to 0.5R per trade at 5m/15m stop sizes eat the small gross edge.
- Your marked EMA13 x EMA20 trades did better (+0.11R) than the crosses you skipped (−0.54R), but only 8 of those picks fall after 13 Aug 2026, and it is not yet known whether they were marked live or looking back. Live paper results from this app are the clean test of that judgement.

## Independent audit

The plan fixes the five issues you raised, but it does not by itself make the product useful. An auditor would sign off the plumbing and flag three bigger misses that matter more than the UI.

**Fixed by the plan:** wrong or missing signals, the jumbled mobile page, the cluttered desktop page, the cloud feed not always on, and repeat minute downloads. Each has a named cause and a phase with a check.

**The three biggest misses:**

1. **No path to an edge.** The plan makes signals correct, but the research says no current strategy pays after costs. Best-in-class tools do not just run fixed strategies. Trade Ideas' Holly re-tests every strategy each night and picks the day's active set from the recent winners ([Trade Ideas](https://www.trade-ideas.com/hollyguide/print.html)). The plan needs a nightly evaluate-and-promote loop with honest statistics, plus an automatic pause when live results drift away from the backtest.
2. **Single copies of your data.** Under the retention policy, once the PC verifies a file the Oracle copy is deleted, and `docs/cloud-staging-retention.md` says no separate backup is needed. That makes the PC disk the only copy of the minute history. One disk failure loses the research base. By owner instruction the backup is S57–S58 at the end, so this risk remains until then and Oracle deletion stays backup-gated.
3. **No proof that it stays right.** There is no CI in the repo (no `.github` folder), `main` was last updated on 1 Nov, and the work is spread over six branches. Without automated regression tests on fixed "golden days", a fix in one place can quietly break signals somewhere else, which is how the app drifted to 50%.

On "Fortune 10": a one-person, personal tool will not match Bloomberg's data or infrastructure, and it should not try. The realistic and worthwhile target is a personal trading desk as good as Streak, TradingView and Trade Ideas combined, for your own use. The table below is measured against that target.

## Gaps against best-in-class

Of 18 gaps, 15 are feasible for one person and should be built, 2 are worth doing later, and 1 is not worth chasing. Feasibility here means buildable with your data, PC and Oracle box, with no new paid data.

| # | Area | Gap today | What the best do | Feasible? | Where it goes |
| --- | --- | --- | --- | --- | --- |
| 1 | Edge | Fixed strategy set; no re-ranking | Holly backtests and re-optimises 60+ strategies every night, then trades the day's selection ([Trade Ideas](https://www.trade-ideas.com/hollyguide/print.html)) | Yes | New phase 6: nightly evaluate-and-promote |
| 2 | Edge | Many strategies tested, no multiple-testing correction in live labels | Promotion needs out-of-sample plus paper results, adjusted for how many were tried | Yes | Phase 3 promotion gates |
| 3 | Accuracy | Live results never compared with backtest expectations | Drift monitor: pause a strategy when live R falls well below its backtest band | Yes | Phase 2 |
| 4 | Accuracy | Paper fills at signal close; real entry is the next bar | Fill at next-minute open plus measured slippage; mark gap-throughs | Yes | Phase 2 |
| 5 | Accuracy | Bars not reconciled with official end-of-day data | Nightly check of each session against the exchange daily candle; flag mismatches | Yes | Phase 1 |
| 6 | Accuracy | Events ignored: results days, corporate actions, circuit limits, F&O ban | Event-aware filters and warnings on the signal card | Yes, via the NSE MCP you already use | Phase 4 |
| 7 | Reliability | PC is the only copy of minute history | 3-2-1 backups (two local copies, one off-site) | Yes, urgent | Phase 6, S57–S58 |
| 8 | Reliability | No CI, six branches, stale `main` | Every change runs golden-day regression tests before it ships | Yes | Phase 0 and every phase |
| 9 | Reliability | No health monitoring outside the page | Daily health summary and outage alerts to the phone; clock sync checked | Yes | Phase 1 |
| 10 | Usability | No one-click path from alert to action | Streak's bots send one-click actionable alerts for deployed strategies ([Zerodha](https://zerodha.com/z-connect/?p=7479)) | Yes, as a prefilled order link you confirm in the broker app; no auto-orders | Phase 4 |
| 11 | Usability | No trade journal; can't tell signals taken from skipped | "I took this" with actual fills, read-only import of the broker trade book, plan vs actual | Yes | Phase 4 |
| 12 | Usability | No replay to practise on the chart | TradingView's Bar Replay simulates past price movement to test a strategy ([TradingView](https://in.tradingview.com/support/solutions/43000712747)) | Yes; your owner chart already has a replay mode to reuse | Phase 4 |
| 13 | Usability | Scans need DSL or exact phrases | Trade Ideas turns a plain-English request into a live scan ([Trade Ideas](https://www.trade-ideas.com/best-ai-trading-software/)) | Yes, with the local LLM plus the text screener; always shown back as a rule to confirm | Phase 3 |
| 14 | Risk | No position sizing or exposure limits | Size from capital and stop distance; cap open trades and sector exposure | Yes | Phase 4 |
| 15 | Security | Public Funnel with a shared Basic-auth password | Private network only, or proper login with per-person access | Yes: Tailscale-only access | Phase 0 |
| 16 | Product | Native phone apps | Streak launched an iOS app in early 2024 ([Chittorgarh](https://www.chittorgarh.com/article/zerodha-streak-review-algo-trading-for-retail-investors/516/)) | Later: an installable web app covers it for one user | After phase 5 |
| 17 | Product | Automatic order placement | Broker-connected algo deployment | Later, and only with compliance: retail API trading needs a static IP whitelisted by the broker ([Zerodha](https://zerodha.com/z-connect/business-updates/explaining-the-latest-sebi-algo-trading-regulations)) | Out of V1 |
| 18 | Data | Tick-level or order-book data, co-located low latency | Institutional feeds and infrastructure | No: cost and licensing out of proportion for 5m to daily strategies | Not planned |

Two rows carry compliance weight. Sharing buy signals with family over a public link can look like giving advice, so row 15 keeps access private. Row 17 stays out of V1, as the PRD already says.

## Changes to the build plan

The audit adds work to four phases and one new phase. The corrected session order puts backup last, in S57–S58; until those pass, the PC remains the only copy of minute history.

- **Phase 0 (now first, before any rebuild):** merge the branches into `main`, add CI with a few golden-day tests, and switch the web app to Tailscale-only access.
- **Phase 1:** nightly reconciliation of each session against the official daily candle, a daily health summary to the phone, and a clock-sync check on Oracle and the PC.
- **Phase 2:** paper fills at next-minute open with measured slippage, and the drift monitor that pauses a strategy whose live results fall below its backtest band.
- **Phase 3:** promotion gates that account for how many strategies were tried, and the plain-English scan box with the rule shown back for confirmation.
- **Phase 4:** trade journal and broker trade-book import, position sizing and exposure caps, event warnings on signal cards, chart replay, and the prefilled order link.
- **New phase 6, after burn-in:** the nightly evaluate-and-promote loop. Each night it re-tests every enabled strategy on recent data and proposes which ones should be active tomorrow, and you approve the changes on the Strategies page. Then S57–S58 back up minute and daily history to Google Drive: encrypted one-day 7-Zip archives, SHA-256 manifests, monthly sample restore, incremental upload, and deletion on Oracle paused until the first full backup is verified.

The success table gains three rows: a verified backup no older than 24 hours, CI green on every change, and live results within each strategy's backtest band or paused automatically.

The PC-brain, Oracle-runner decision (29 Nov 2026) adds to the phases as well:

- **Phase 1:** ntfy on Oracle as the push channel, so alerts reach the phone on office mobile data while the engine still runs on the PC.
- **Phase 2:** the engine API (REST, event stream, MCP) on the PC, the heartbeat to Oracle, and the engine as a Windows service.
- **Phase 4:** a native Android app (Kotlin, Jetpack Compose, Firebase push) becomes the main frontend; the web page is optional.
- **After phase 5:** the engine stays on the PC; moving it to Oracle remains possible later as a config change, but is not planned.

## Specifications fixed before coding

These answer the independent review of 29 Nov 2026 and are copied into `docs/rebuild/SPECS.md` in session S02. Later sessions build to them; changing one means a new decision recorded in STATE.md.

**Fidelity answer key**

- Positives: your marked trades in `owner_trades.csv`. Negatives: "reviewed windows" you mark (stock, timeframe, date range) inside which every cross you did not mark counts as a deliberate skip. Outside reviewed windows, unmarked fires are reported as "unreviewed", not as errors.
- Times are candle start times in IST, as TradingView shows them. The signal candle is the candle whose close completes the rule; the fill is the next candle's open.
- A match is same stock, timeframe and side, with the signal candle within one candle of your marked entry candle.

**One strategy state machine**

- States: Draft, Backtested, Shadow, Active, Paused, Retired. One store (the strategy library's state), no second registry file.
- Each change records version, `effective_from_bar`, actor (you, recommender, drift monitor) and reason. Live evaluates Shadow and Active; only Active pushes alerts. Shadow never pushes, from the first notification-capable session onward. Any edit creates a new version in Draft.

**Raw versus reconciled data**

- Raw WebSocket ticks and raw 1-minute `raw-bars.jsonl` are append-only and never rewritten.
- Only the reconciler writes `bars.jsonl`, the dataset used for signals and minute files. Each bar records its source (stream or REST), retrieval time, and the reason for any patch. The PC keeps reading the old collector's `bars.jsonl` until the reconciler session passes its test, then switches in that documented commit; it never evaluates unreconciled bars.
- REST is called only for gaps, stale symbols, suspicious bars (OHLC inconsistent, or a jump beyond a set limit) and an end-of-day sample, inside one rate budget shared with backfill. It is not called for every candle.

**Readiness states**

- SERVICE\_UP, AUTHENTICATED and SUBSCRIBED must be green by 08:45; FIRST\_DATA\_RECEIVED by 09:16.
- An authentication failure is pushed at once and left to your auto-renewal. A restart is never treated as a fix for an expired session.

**Event log**

- SQLite is the operational ledger, not the history store. Bars are kept for 30 trading days (the minute files are the history); signals, outcomes, traces and audit rows are kept permanently.
- Idempotency keys: bars by stock, timeframe, bar time and source; signals by strategy, version, stock, timeframe and bar time. An exact duplicate is ignored; a conflicting duplicate is logged and the first one wins. Compaction runs after 15:35.

**Drift rule**

- Metric: average net R per closed paper trade. No decision before 20 closed trades. Window: the last 30 trades.
- Pause when the window's average falls below the lower 5th percentile of the backtest's bootstrapped average for the same number of trades.
- Pause stops phone alerts only; evaluation and paper trading continue. Recovery: once the window is back inside the band for 20 trades, the recommender proposes re-activation and you approve it.

**Promotion statistics**

- Every gate run records its windows: development up to 13 Aug 2026, test from 14 Aug 2026 to the run date. The test window is never used to choose parameters; a parameter change is a new version that starts again at Backtested.
- Null: 1,000 random-entry strategies with the same side, frequency and exit, giving a p-value. The multiple-testing family is the whole research campaign: one ledger holds every strategy, scope and timeframe ever tested against the same test window, and Benjamini–Hochberg at 10% runs over that cumulative ledger, so splitting tests into batches cannot help. Economic thresholds also apply: at least 30 trades, average net R above 0 after `gplm.json` costs, profit factor at least 1.2, and positive average net R in at least 2 of 3 equal parts of the test window.
- The nightly job (S56) judges only on data after a strategy's last gate.

**API security**

- No public port. The phone connects privately over Tailscale.
- Device tokens: stored hashed on the PC and in Android Keystore on the phone; revocable from the System page.
- Write actions need a confirmation that expires after 2 minutes, are written to an audit log, and are idempotent (a repeated Took or Skip counts once). The browser page uses a CSRF token.

**Oracle storage while deletion is paused**

- A warning is pushed at 80% disk use. Backfill pauses before the collector is ever affected. Deletion resumes only for files covered by a verified backup.

**Backup scope**

- 750 GB is Google Drive's daily upload cap, not the backup size. The real size is measured with `gplm backup --dry-run` in S57 before any upload. The backup uses your existing Drive space, so there is no new spend; if it does not fit, the scope narrows to minute history first.
- Before S58 enables backup-gated deletion on Oracle, `rclone about` must show enough free Drive space and the Windows service account must read both the rclone credentials and encryption password without a prompt.

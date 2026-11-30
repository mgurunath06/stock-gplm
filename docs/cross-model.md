# Cross model: profitable EMA13 x EMA20 conditions and plans

Program: `src/stock_gplm/app/cross_model.py`. Configuration: `config/research/cross_model.json`.

This is an owner-run research tool. It finds which signal-bar conditions, entry, exit and stop combinations work for
EMA13 x EMA20 crosses pooled across stocks and timeframes. Kite adjusted NSE minute candles are the default and sole
research price source; Shoonya can be selected only for a separate cross-reference run. The program writes derived
checkpoints and reports, and never changes raw data or a live strategy. Codex/Claude write and smoke-test the program;
the owner runs it on real data.

## Owner commands

Build phase 1 (owner/Claude real-data run, never an agent coding session):

```powershell
cd H:\Guru\Learning\StockGLPM\app
$env:PYTHONPATH='src'
.venv\Scripts\python.exe -m stock_gplm.app.cross_model --source kite --universe nifty200 --tf 3m,5m,15m,30m,60m,1d --workers 24 --device auto --build-only --run-id s60-phase1
```

After phase 1 completes, run phase 2 from the same config-hash cache:

```powershell
$env:PYTHONPATH='src'
.venv\Scripts\python.exe -m stock_gplm.app.cross_model --source kite --universe nifty200 --tf 3m,5m,15m,30m,60m,1d --workers 24 --device auto --model-only --run-id s60-phase2
```

Repeat the same command to resume. Completed stock/timeframe units are skipped. `--build-only` stops after candle,
event, feature and plan-outcome checkpoints. `--model-only` reads an already completed cache and performs only phase 2.
Use `--source shoonya` only for an intentionally separate cross-reference. Use `--samples N` to change the random-entry repetitions (default 1000), `--quiet` to suppress live progress,
`--symbols A,B` to override the universe, and `--config path` for another compatible configuration.

The full Nifty 200 grid is large: runtime is expected to be hours rather than minutes and depends mostly on minute
history length, storage speed, number of CPU workers and CUDA availability. The cache makes interruption safe. Avoid
running more workers than memory and storage can sustain; 24 is an owner-selected starting point.

## Data and causal event construction

- Universes are `nifty100`, `nifty200`, `nifty500`, `total`, or an explicit symbol list.
- Kite windows are read only from `data/raw/kite-minute/NSE/<SYMBOL>/`; manifest SHA-256 values are verified, input is
  bounded, missing minutes are never filled, and daily bars are derived from the same Kite minutes. Shoonya is never
  mixed into a Kite run.
- Before 3 August 2026 continuous trading ends at 15:30. From 3 August through 4 December F&O stocks end at 15:15
  because of the NSE closing auction; from 7 December they end at 15:30 again. The configured schedule drives
  resampling completeness, short last-entry (45-minute buffer by default), and square-off (15-minute buffer). An
  optional F&O constituent file supplies membership; otherwise a day ending at 15:14 is inferred and recorded.
- The last continuous run after a greater-than-60-calendar-day gap wins, and optional listing dates apply a second
  lower bound. Non-reverting one-minute moves over 20% are flagged, not deleted. `data_quality.csv` records source
  coverage, early-ending days, guards and spikes per symbol.
- Features are calculated at the signal close using bars no later than that close. They include EMA/ATR distances,
  owner swing risk, chop counts, ADX and DI, RSI, MACD histogram, slopes, VWAP, Bollinger width, ATR%, volume, time,
  gap, higher/daily trends, timeframe and liquidity/slippage bucket.
- Costs come from `config/app/gplm.json`; the configured liquidity bucket adjusts round-trip slippage.

Phase 1 runs one process per symbol/timeframe unit. Each unit is written atomically below
`state/cross_model/cache/<config-hash>/`. `--device auto` uses CUDA when the installed torch build can execute a CUDA
operation and otherwise uses NumPy. Each unit has one compressed event/features table and one memory-mappable float32
events-by-plans outcome matrix; phase 2 reads only the eight development-selected plans per side and streams one
timeframe at a time. `--device gpu` fails before work starts if CUDA is unusable.

## Plan grid

The configuration expands the Cartesian product of:

- entry: next open, or EMA13 pullback when the cross is more than 0.5/0.75/1.0 ATR away;
- exit: owner EMA200-ahead target thresholds 1/2/3/4 ATR, EMA20 close, reverse cross, EMA200-only, 1.5/2/3 R, or
  2/3 ATR trail;
- stop: owner swing, swing minus 0.25/0.5 ATR in risk direction, or 1/1.5/2 ATR.

Every valid cross is simulated under every expanded plan. `max_bars` is set separately for every timeframe.

## Split, model and statistical controls

One cutoff applies to every timeframe: development ends on 2023-12-31, the first observed session from 2024-01-01 is
embargoed, and test follows it. A symbol-date cannot occur in both sets. Inside development, LightGBM predictions and plan/
take-threshold selection use expanding chronological folds grouped by date. Test is evaluated only after those choices.

Regime inputs use NIFTY 50 from the same Kite folder: signal-timeframe close versus EMA20/EMA200, previous-close daily
close versus EMA20/EMA200, previous-close 20-day realised-volatility percentile, and the day's change so far. Values
are aligned no later than the stock signal bar.

The run ledger records each plan, fold model and take threshold tried. A depth-3-or-less decision tree distils the
development predictions into a readable condition and reports how much development-CV edge it retains. Final test
rules are compared with all crosses using the same plan and a deterministic frequency-matched random baseline.
Confidence intervals resample whole dates. Benjamini-Hochberg is applied across final test claims, and effective sample
size is the number of distinct symbol-dates.

## Configuration fields

- `contract`: schema identifier; must be `stock-gplm.cross-model.v1`.
- `kite_minute_root`: primary adjusted Kite minute root. `data_roots` remain for explicit `--source shoonya` runs.
- `fo_stocks_path`, `session_schedule`, and session buffer fields: date/stock-aware continuous-session controls.
- `listing_dates`, `symbol_reuse_gap_days`, `spike_threshold`, `spike_revert_minutes`: data-quality guards and flags.
- `daily_root`, `corporate_actions_root`: inputs to the adjusted daily loader.
- `cache_root`, `out_root`: derived checkpoint and report destinations.
- `universes`: universe name to constituent CSV mapping.
- `timeframes`: default lanes; CLI `--tf` overrides them.
- `minimum_bars`: minimum usable bars for a unit.
- `cache_lock_stale_seconds`: age after which an abandoned minute/GPU lock from a crashed run may be reclaimed.
- `long_overnight`: whether minute longs may cross sessions.
- `pullback_max_wait`: maximum bars to wait for a far-cross EMA13 pullback.
- `random_entry_pool_multiplier`: deterministic non-cross candidate events built per side for the final random-entry null.
- `session.short_last_entry`, `session.squareoff`: cash-short time controls.
- `max_bars`: per-timeframe time stop plus a fallback.
- `split.development_end`, `split.test_start`, `split.embargo_sessions`: shared date split policy.
- `costs`: `cross_lab.round_trip_costs` source and documented fallbacks.
- `base_slippage_bps`: slippage already included by the base costs, replaced by the event bucket.
- `liquidity_buckets`: descending traded-value thresholds, names and per-side slippage bps.
- `plan_grid.entry.next_open`, `pullback_near_atr`: enable next-open and set the far-cross thresholds.
- `plan_grid.exit.fixed`, `owner_e200_atr`, `rr`, `atr_trail`: fixed exit names plus owner target, fixed-R and trail grids.
- `plan_grid.stop.swing_offset_atr`, `atr`: swing extensions and fixed-ATR stop grids.
- `features`: numeric model inputs retained from the causal event record.
- `model.seed`, `cv_folds`, `min_dev_trades`, `take_threshold_quantiles`: deterministic CV and selection controls.
- `model.rule_tree_depth`, `rule_tree_min_leaf`: plain-rule distillation controls (depth is capped at 3).
- `model.lightgbm`: arguments passed to `LGBMRegressor`; CPU threads are set from `--workers`.
- `statistics.fdr_q`, `bootstrap_samples`: BH false-discovery rate and whole-date bootstrap repetitions.

## Reading `report.md`

Start with **What to take**. A lane is never called profitable unless its test mean R is positive and its random-entry
p-value survives the run-wide BH correction. The listed plan encodes entry, exit and stop. Compare test with dev-CV and
with the same-plan all-cross baseline. Treat distinct symbol-dates as the effective sample size, not raw trade count.
The per-stock section calls out RELIANCE separately. `summary.json` has full metrics and feature importance,
`rules.csv` is the flat rule table, `ledger.csv` is the complete tried-configuration ledger, and `progress.log` is the
resumable execution trail.

The historical universe is survivorship-biased: today's configured index constituent list is applied to past years.

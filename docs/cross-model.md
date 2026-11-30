# Cross model: profitable EMA13 x EMA20 conditions and plans

Program: `src/stock_gplm/app/cross_model.py`. Configuration: `config/research/cross_model.json`.

This is an owner-run research tool. It finds which signal-bar conditions, entry, exit and stop combinations work for
EMA13 x EMA20 crosses pooled across stocks and timeframes. It only reads published Shoonya files, writes derived
checkpoints and reports, and never changes raw data or a live strategy. Codex/Claude write and smoke-test the program;
the owner runs it on real data.

## Owner commands

Run the small real-data smoke unit first (the owner runs this, not an agent):

```powershell
cd H:\Guru\Learning\StockGLPM\app
$env:PYTHONPATH='src'
.venv\Scripts\python.exe -m stock_gplm.app.cross_model --symbols RELIANCE --tf 15m --limit-units 1 --workers 1 --device auto --run-id s59-smoke
```

Then run the complete build and model:

```powershell
$env:PYTHONPATH='src'
.venv\Scripts\python.exe -m stock_gplm.app.cross_model --universe nifty200 --tf 3m,5m,15m,30m,60m,1d --workers 24 --device auto --run-id s59-full
```

Repeat the same command to resume. Completed stock/timeframe units are skipped. `--build-only` stops after candle,
event, feature and plan-outcome checkpoints. `--model-only` reads an already completed cache and performs only phase 2.
Use `--samples N` to change the random-entry repetitions (default 1000), `--quiet` to suppress live progress,
`--symbols A,B` to override the universe, and `--config path` for another compatible configuration.

The full Nifty 200 grid is large: runtime is expected to be hours rather than minutes and depends mostly on minute
history length, storage speed, number of CPU workers and CUDA availability. The cache makes interruption safe. Avoid
running more workers than memory and storage can sustain; 24 is an owner-selected starting point.

## Data and causal event construction

- Universes are `nifty100`, `nifty200`, `nifty500`, `total`, or an explicit symbol list.
- Minute lanes are resampled from published (`.done`) Shoonya minute files with the same 09:15 session alignment and
  incomplete-candle rules as `cross_lab`. Daily uses the full adjusted history returned by `cross_lab.load_daily`.
- Every EMA13 x EMA20 cross is an event. Minute longs may hold overnight. Minute shorts must enter no later than 14:45
  and square off at 15:15. Daily shorts are excluded.
- Features are calculated at the signal close using bars no later than that close. They include EMA/ATR distances,
  owner swing risk, chop counts, ADX and DI, RSI, MACD histogram, slopes, VWAP, Bollinger width, ATR%, volume, time,
  gap, higher/daily trends, timeframe and liquidity/slippage bucket.
- Costs come from `config/app/gplm.json`; the configured liquidity bucket adjusts round-trip slippage.

Phase 1 runs one process per symbol/timeframe unit. Each unit is written atomically below
`state/cross_model/cache/<config-hash>/`. `--device auto` uses CUDA when the installed torch build can execute a CUDA
operation and otherwise uses NumPy. `--device gpu` fails before work starts if CUDA is unusable.

## Plan grid

The configuration expands the Cartesian product of:

- entry: next open, or EMA13 pullback when the cross is more than 0.5/0.75/1.0 ATR away;
- exit: owner EMA200-ahead target thresholds 1/2/3/4 ATR, EMA20 close, reverse cross, EMA200-only, 1.5/2/3 R, or
  2/3 ATR trail;
- stop: owner swing, swing minus 0.25/0.5 ATR in risk direction, or 1/1.5/2 ATR.

Every valid cross is simulated under every expanded plan. `max_bars` is set separately for every timeframe.

## Split, model and statistical controls

Minute development ends on 2026-08-13; daily development ends on 2023-12-31. The next observed session is embargoed,
and test begins after it. A symbol-date cannot occur in both sets. Inside development, LightGBM predictions and plan/
take-threshold selection use expanding chronological folds grouped by date. Test is evaluated only after those choices.

The run ledger records each plan, fold model and take threshold tried. A depth-3-or-less decision tree distils the
development predictions into a readable condition and reports how much development-CV edge it retains. Final test
rules are compared with all crosses using the same plan and a deterministic frequency-matched random baseline.
Confidence intervals resample whole dates. Benjamini-Hochberg is applied across final test claims, and effective sample
size is the number of distinct symbol-dates.

## Configuration fields

- `contract`: schema identifier; must be `stock-gplm.cross-model.v1`.
- `data_roots`: ordered Shoonya minute roots used by `cross_lab.load_minutes`.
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
- `split.minute_cutoff`, `split.daily_cutoff`, `split.embargo_sessions`: date split policy.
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

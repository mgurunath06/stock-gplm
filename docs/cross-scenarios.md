# Crossover scenario discovery

## Adaptive upside threshold (November 24 update)

`--overview-only` writes per-stock/timeframe `upside_distribution.csv` with min, max, median and percentiles
in ATR and percent from next executable open over 26 candles. This overview uses all available labels and is
descriptive only; it never supplies automatic training thresholds.

`--win-threshold 2 --win-unit percent` sets a user-defined 2% upside label. Without a threshold, each window uses
the 75th percentile of the target stock's known past upside (configurable with `--win-quantile`). If fewer than 12
target labels exist, it uses the selected borrowing source's past distribution and records that fact. The threshold
is frozen for the later window and supplied to both source discovery and target evaluation. These new labels
replace the original bucket labels in memory only. A win means maximum excursion reaches the threshold; it does
not mean the move happened before a stop or that a trade was profitable. Actual net plan returns remain separate.
Automatic thresholds define a reproducible research target, not an optimized profit target. User thresholds chosen
after inspecting the full overview also remain development choices requiring future confirmation.

The older benchmark paragraph below describes the saved input labels; the adaptive mode now reconstructs move
labels from the saved excursions. No candle extraction is required.

Run from the app directory:

```powershell
$env:PYTHONPATH="src"; & 'E:\Guru\Learning\Alekhya\venv\Scripts\python.exe' -m stock_gplm.app.cross_scenarios --device cuda
```

No Ollama is needed. CPU is the default; CUDA accelerates rule scoring. This is a readable numerical rule search,
not neural training. The default reads the corrected pool2335 extraction checkpoints and local total-market
sector snapshot. It performs independent searches for each stock, starting evaluation on August 14, 2026, then
refitting monthly using only labels and plan outcomes known before the cutoff. The owner runs the full job.

Results are in `var/cross-scenarios/<input-and-code-hash>/REPORT.md`. Each stock/timeframe/window has an atomic JSON
checkpoint. The same command resumes completed windows. Changes to code, inputs, sectors or settings produce a
separate folder. The manifest records input hashes. JSON contains exact thresholds, matching BIG/SMALL/FAIL counts,
nonmatching controls, plan comparisons, target-window results, ablations and example candle-start IST timestamps.

Borrowing order: own history (60 known labels by default), up to five same-sector peers on the same timeframe,
then the same stock on its closest available timeframe by log duration. Peers are selected using historical median
ATR percentage, relative volume, Bollinger width and EMA slope. Relative volume is only a proxy; absolute liquidity
is not stored in these checkpoints. Unknown sectors cannot borrow peer data. Borrowed rules remain low-confidence
exploratory candidates; no automatic profitability claim is made. Peer source symbols are saved in every window.

Supply additional compatible datasets with repeated `--dataset` arguments, for example:

```powershell
python -m stock_gplm.app.cross_scenarios --dataset '15=H:\path\to\15m-report' --dataset '30=H:\path\to\30m-report'
```

Only 15m data currently exists from this workflow. Additional timeframe extraction must be independently verified;
the existing extractor has 15m-specific hourly aggregation and must not simply be relabelled as another timeframe.
The program does not fabricate neighbouring timeframe data. `--symbols RELIANCE,TCS` limits target stocks while
retaining other stocks as possible peer sources.

Benchmark limitation: existing labels mean MFE >=3 ATR within 26 candles AND +1 ATR before -1 ATR, measured from
next open. They do **not** establish +3 ATR before -1 ATR. The program explicitly retains that definition rather
than relabelling cached outcomes. Each timeframe has a different elapsed horizon. Only the primary 26-bar labels
are supported. Checkpoint sources must use the same label definition and feature semantics.

Plans are selected on source training data using mean net R minus 1 standard error, with at least 12 filled trades;
otherwise SKIP. Selection is frozen before target evaluation. Missing/ineligible/unresolved outcomes are disclosed.
Cached outcomes inherit simulator and extraction limitations. Scenario matches overlap and returns must not be
summed into portfolio returns. Current sector snapshots are not historical membership. These previously inspected
months provide development evidence, not untouched confirmation. Multiple-search significance and independent
forward confirmation are still required before promoting any scenario to a validated profitable rule.

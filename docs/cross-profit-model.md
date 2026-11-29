# Hierarchical EMA-cross profitability model

`stock_gplm.app.cross_profit_model` consumes existing `owner_discover` stock checkpoints and trains
pooled, plan-specific boosted-tree models. It does not re-extract candles. Stock/timeframe,
sector/timeframe, same-stock nearby-timeframe and pooled-market empirical context are fitted only from
causally closed training outcomes. Every test crossover receives exactly one frozen `TRADE <plan>` or
`SKIP` decision.

The four configured windows begin on 2026-08-14, 2026-09-01, 2026-10-01 and 2026-11-01. A 26-bar
embargo is applied in addition to requiring the plan outcome to have closed before the cutoff. The tail
of each training slice calibrates prediction bias and residual uncertainty; it is not used to fit trees.

## Backends

The configured backend is `xgboost-cuda`. It is strict: XGBoost must report a CUDA build and every
trained booster must report a CUDA device. There is no silent CUDA-to-CPU training fallback. `auto`
remains available for a portable CPU run: it uses XGBoost on CPU when installed and otherwise the
declared scikit-learn CPU dependency.

XGBoost is an optional `boosted` project dependency and is also recorded in
`requirements/boosted-gpu.txt`. Select verified CUDA execution explicitly:

```powershell
$env:PYTHONPATH='src'
python -m stock_gplm.app.cross_profit_model --backend xgboost-cuda
```

For a dependency-free setup check or smaller owner-run dry run, use `--backend sklearn-cpu`. Heavy
training and the complete walk-forward run are owner work under the project agreement.

## Outputs and resume

The run directory is content-addressed by configuration, input checkpoint hashes, code and requested
backend. Completed windows are reused when `summary.json`, `decisions.csv` and `plan_outcomes.csv` all
exist. Each `plan_outcomes.csv` retains every plan's available fill, net-R, target, excursion and timing
labels. Missing checkpoint detail remains blank and is never inferred.

`REPORT.md` and `pooled_summary.json` report monthly and pooled all-universe/Nifty-100 results, costs
already embedded in checkpoint net R, profit factor, drawdown, concentration and suggested gates.

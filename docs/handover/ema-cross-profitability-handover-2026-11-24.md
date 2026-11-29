# EMA13 x EMA20 profitability research handover - 2026-11-24

## Owner objective

Discover which additional conditions around a bullish EMA13 x EMA20 crossover produce
profitable cash-equity trades after realistic costs. Results may differ by stock and timeframe.
When a stock/timeframe has too few examples, knowledge may be borrowed in this order, with
lower confidence clearly reported:

1. Same stock and timeframe.
2. Same sector and timeframe.
3. Same stock at the nearest available timeframe.
4. Broad pooled market evidence.

The owner has minute data only from January 2026. Do not ask for or assume additional history.

## Project rules that matter

- Working directory: `H:\Guru\Learning\StockGLPM\app`.
- Python 3.12; typed code and minimal dependencies.
- Owner runs heavy research, training and backtests. Agents run only small targeted tests.
- Never fabricate, fill or silently repair candles or performance.
- Long jobs must be checkpointed and resumable. Do not poll owner-run jobs.
- Current owner split: train/validate through 2026-08-13, test after that, then walk-forward.
- The post-2026-08-13 data has now been inspected repeatedly. It is useful for honest rolling
  research, but must not be described as an untouched final holdout. Future paper trading is the
  first genuinely unseen confirmation.

## Work completed in this checkout

The worktree is dirty. Preserve all unrelated changes and artifacts.

Research code and documentation created or changed during this task:

- `src/stock_gplm/app/owner_discover.py`
- `config/research/owner_discover.json`
- `tests/test_owner_discover.py`
- `src/stock_gplm/app/owner_strategy.py`
- `docs/handover/owner-plans-handover-2026-11-24.md`
- `src/stock_gplm/app/cross_scenarios.py`
- `tests/test_cross_scenarios.py`
- `docs/cross-scenarios.md`

Unrelated local items visible at handover include `.git.wsl-backup`, other `.test-tmp` content,
`config/strategies/ChartInk/`, `deploy/oracle/live/universe.before-2026-11-21.txt`, and
`notifications1.mp4`. Do not delete or overwrite them.

## Completed heavy runs and conclusions

### `owner_discover`

Report:

`H:\Guru\Learning\StockGLPM\state\reports\tuning\owner-discover-15m-pool2335\REPORT.md`

- 80,282 crossovers from 1,245 stocks, seven walk-forward windows.
- No executable discovered rule survived.
- GPU multi-task model: 8,249 pooled unseen trades, -1,219.91R total,
  -0.148R per trade.
- Nifty 100 subset: 881 trades, -207.37R total, -0.2354R per trade,
  profit factor 0.643.
- This did not establish profitable additional EMA crossover parameters.

### `cross_scenarios`

Report directory:

`H:\Guru\Learning\StockGLPM\app\var\cross-scenarios\d4a7c431a773958a`

Important files:

- `REPORT.md`
- `upside_distribution.csv`
- `manifest.json`
- 4,980 per-stock/per-window JSON checkpoints

Run parameters included 15-minute data, 26-bar horizon, automatic training-only 75th-percentile
upside threshold, minimum history 60, sector peers 5, and `device=cuda`.

Coverage and threshold summary:

- 4,980 stock-month windows, 30,318 test crossovers.
- 2,248 windows used own history.
- 741 borrowed same-sector history.
- 1,991 had insufficient history.
- No nearest-timeframe borrowing was possible because the supplied dataset contained only 15m.
- Automatic thresholds ranged from 1.49 to 8.34 ATR; median 4.67 ATR.

The report contains 17,169 overlapping exploratory scenarios. Do not add their returns together.
For a non-overlapping diagnostic, the first-ranked scenario in each stock-month was evaluated:

| Universe | Baseline big-move rate | Filtered big-move rate | Filtered executable result |
|---|---:|---:|---:|
| Supported stocks | 24.57% | 25.07% | -511.11R / 1,945 fills = -0.263R/fill |
| Nifty 100 | 25.26% | 24.50% | -91.56R / 308 fills = -0.297R/fill |

The comparable unfiltered selected-plan baselines were -0.196R/fill overall and -0.242R/fill
for Nifty 100. The scenario filters therefore made executable performance worse. Nifty 100
coverage was 99/100 constituents; `IDEA` was absent.

Evidence of sparse repeatability:

- 7,390 scenarios had zero matches in the following month.
- 3,828 had one match.
- Only 46 had at least ten matches.
- Only 26 of those 46 exceeded their stock-month big-move baseline, before correcting for the
  extensive search/multiple comparisons.

Conclusion: adaptive big-move labelling and rule mining were implemented, but did not find a
dependable or profitable parameter group. Do not claim that the method works on Nifty 100.

## Agreed next direction

Do not continue expanding thousands of independent AND-rules per stock. With less than one year
of history, stock-specific samples are too small. Replace this with a hierarchical pooled,
profitability-based learner.

### Unit of prediction

Create exactly one causal row per EMA crossover. Features must contain only information available
at the decision timestamp. For every supported entry/stop/exit plan, retain:

- filled or not;
- executable net R after costs and slippage;
- target-before-stop result;
- MFE and MAE;
- time to fill and time to exit;
- unresolved/ineligible status.

Maximum upside is a useful secondary target, not the definition of profitable success.

### Hierarchical information sharing

Train a shared model across stocks. Include causal stock, sector and timeframe identity/context,
but do not fit independent per-stock models unless effective sample size supports them. Confidence
and source should fall back explicitly:

1. stock/timeframe adjustment when supported;
2. sector/timeframe adjustment;
3. stock/nearby-timeframe adjustment;
4. pooled market prediction.

Minute candles may be causally resampled to 5m, 15m, 30m and 60m. These are correlated views of
the same history, not independent extra observations. Keep timeframe identity and do not allow
future higher-timeframe bars into features.

### Model and decision

Start with GPU gradient-boosted trees (XGBoost preferred if available) rather than another neural
network or Ollama. Tabular features and the limited sample favour boosted trees. Verify actual GPU
tree training in the run evidence; accepting `--device cuda` alone is not evidence.

The model should estimate, for every execution plan:

- expected net R;
- probability of positive net R or target before stop;
- downside/risk estimate;
- uncertainty or effective-sample confidence.

At each unseen crossover emit exactly one frozen decision:

`TRADE <plan>` with predicted net R and confidence, or `SKIP`.

Do not choose among scenarios using the test outcome. A plan is selected solely from training data
available at that cutoff.

### Validation

Use nested chronological evaluation. All feature selection, hyperparameters, thresholds and plan
selection occur within the training portion of each window. Suggested expanding windows:

- train through 2026-08-13, test the remainder of August;
- extend through August, test September;
- extend through September, test October;
- extend through October, test November.

Add purging/embargo for overlapping 26-bar outcomes. Report one non-overlapping portfolio result,
not summed overlapping candidate rules. Produce all-universe and Nifty 100 reports separately.

Suggested research acceptance criteria (owner may change them):

- positive net R after costs;
- profit factor above 1.20;
- at least 200 unseen filled trades;
- positive in at least three of four monthly windows;
- better than taking every EMA crossover under the comparable execution plan;
- no result dominated by one stock or sector;
- uncertainty interval does not indicate likely negative expectancy.

## Recommended next implementation task

Create a new resumable program rather than overloading `cross_scenarios.py`, for example
`src/stock_gplm/app/cross_profit_model.py`, with a small JSON configuration and targeted tests.

Minimum deliverables:

1. Load existing owner-discover stock checkpoints without re-extracting candles unnecessarily.
2. Construct causal, per-plan profit labels and categorical stock/sector/timeframe context.
3. Implement pooled GPU boosted-tree training with CPU fallback and recorded backend evidence.
4. Use training-only calibration and one frozen decision per crossover.
5. Implement explicit fallback source and confidence labels.
6. Checkpoint every walk-forward window and support resume.
7. Write a compact report containing monthly and pooled results, baselines, costs, drawdown,
   concentration, confidence and Nifty 100 subset.
8. Add only small synthetic/fixture tests; leave the heavy command for the owner.

Before implementation, inspect whether XGBoost is already installed and CUDA-enabled. Do not
reinstall working PyTorch/CUDA. If adding XGBoost would change dependencies, document the exact
change and obtain owner agreement before installing it.

## Last targeted verification

The last recorded targeted checks for the scenario program were:

```powershell
$env:PYTHONPATH='src'
python -m pytest -q tests/test_cross_scenarios.py --basetemp .test-tmp/scenarios-threshold -p no:cacheprovider
```

Result: 5 passed. Ruff also passed for the scenario work. Do not describe the complete repository
test suite as passing; it was intentionally not run under the project working agreement.

## Later implementation completed in this chat

The recommended hierarchical implementation now exists but remains uncommitted:

- `src/stock_gplm/app/cross_profit_model.py`
- `config/research/cross_profit_model.json`
- `tests/test_cross_profit_model.py`
- `docs/cross-profit-model.md`
- `requirements/boosted-gpu.txt`
- optional dependency `boosted = ["xgboost>=3.4,<3.5"]` in `pyproject.toml`

It consumes the saved owner-discover checkpoints, constructs plan-specific executable outcomes,
trains pooled plan models, calibrates decisions on the training tail and emits one frozen
`TRADE <plan>` or `SKIP` per crossover. The configured walk-forward tests begin on 2026-08-14,
2026-09-01, 2026-10-01 and 2026-11-01, with a 26-bar embargo. The strict `xgboost-cuda` backend
records CUDA build and booster-device evidence rather than silently treating a requested CUDA run
as proof of GPU training.

The owner's first direct run exposed a metrics bug when baseline rows had `realized_net_r=None`.
That failure was fixed by computing baseline metrics from `baseline_*` status/fill/net-R fields;
the regression fixture is in `tests/test_cross_profit_model.py`. The XGBoost warning about CPU
input versus a CUDA booster concerned prediction data placement and possible extra memory/copying;
it was not the exception that stopped the run.

## Objective-specific EMA agent now available, not yet run

These files were added:

- `src/stock_gplm/app/ema_profit_agent.py`
- `config/research/ema_profit_agent.json`
- `tests/test_ema_profit_agent.py`
- `docs/ema-profit-agent.md`

This is the program intended to answer the owner's actual question. Every experiment retains a
mandatory completed-bar bullish EMA13 cross above EMA20. Local Ollama and optional cloud models may
propose only bounded feature subsets, execution-plan subsets and tree settings; they cannot replace
the crossover, see test outcomes, change gates or manufacture performance. Each experiment invokes
the strict GPU XGBoost profitability model. The target report is Nifty 100, while broader-stock
history supplies pooled hierarchical support where samples are sparse.

Acceptance currently requires at least 200 unseen fills and at least three positive walk-forward
windows, in addition to the profitability, baseline, concentration and uncertainty gates produced
by `cross_profit_model`. At handover there is no `var/ema-profit-agent/` run directory: this agent
has not yet been executed.

Owner command (repeat the identical command to resume):

```powershell
cd H:\Guru\Learning\StockGLPM\app
$env:PYTHONPATH = 'src'
python -m stock_gplm.app.ema_profit_agent --mode hybrid --allow-cloud
```

Results will be under `var/ema-profit-agent/ema13x20-agent-<id>/`. `hybrid --allow-cloud` asks the
local Ollama model first and may also call the configured MWAPI/StartupAPI provider for hypotheses;
all heavy evaluation remains deterministic local GPU work. API keys must come from the existing
environment/secret configuration.

## Completed generic Nifty 100 agent run

The owner also ran the generic all-strategy agent. It completed at 20:20:31 IST with 12/12 local
tasks complete, no task failures, verified GPU-assisted Ollama use and no cloud spend. The report is:

`H:\Guru\Learning\StockGLPM\app\var\strategy-agent\nifty100-agent-e6ea14173327\REPORT.md`

It produced 11 accepted records, but five are exit variants of the same discovered
`TrendStrengthBreakout` entry, so they represent seven distinct entry setups. All accepted records
were daily long candidates. No 5m, 15m or 60m candidate passed, and no bearish candidate passed.
The apparently strongest balanced variant was the 0.75-RR `TrendStrengthBreakout`: 43 CONFIRM
trades across 18 stocks, 76.5% recency-weighted win rate, PF 3.51, average +5.45%, and 9/10 positive
months. This is a development result after 295 tried ideas, not live-trading approval.

Do not use this generic result as the answer to the EMA13 x EMA20 objective. It tuned the whole
strategy library, and its daily TUNE/CONFIRM split is before 2025 versus 2025 onward, rather than
the agreed post-2026-08-13 walk-forward. It found no EMA13 x EMA20-specific candidate. Cloud tasks
were skipped because local candidates exceeded `stop_after_candidates=1`.

Direction handling was inspected after confusing console labels. Bear strategies remained
`direction=short` from their definitions through variants and the simulator; short profits were
computed from declines, and their LLM prompts explicitly said `direction short`. The console label
`best-win` meant a profitable trade in the configured direction, not a bullish trade. However,
daily/monthly shorts are research-only for NSE cash equity and the generic agent still spent time
tuning them before preventing promotion. That workload/logging issue has not yet been fixed.

## Verification at this handover

Only small targeted tests were run, consistent with the project agreement:

```powershell
$env:PYTHONPATH='src'
python -m pytest -q tests/test_cross_profit_model.py tests/test_ema_profit_agent.py tests/test_strategy_agent.py --basetemp .test-tmp/handover-ema-agent -p no:cacheprovider
```

Result: 9 passed in 0.15 seconds. No complete repository suite or heavy EMA agent run was performed
by Codex.

## Exact next-chat action

1. Do not rerun the completed generic `strategy_agent` unless its research design is intentionally
   changed.
2. Have the owner run the objective-specific `ema_profit_agent` command above in its own PowerShell
   window. The command is checkpointed and resumable.
3. When it finishes, inspect its `REPORT.md`, `state.json`, every experiment's
   `pooled_summary.json`, CUDA evidence and failed-experiment records. Report Nifty 100 separately.
4. Treat a passing experiment only as a development candidate because this history has already
   been repeatedly inspected. Freeze the winning rule/model and require genuinely future paper
   trading before any live-use claim.
5. If the run fails, repair the program and its targeted regression test; do not weaken gates or
   reinterpret rejected outcomes to force a winner.

## Current dirty-worktree warning

Nothing in this research series is committed. `git status` also showed owner/unrelated local items,
including `.git.wsl-backup`, `config/strategies/ChartInk/`,
`deploy/oracle/live/universe.before-2026-11-21.txt`, `notifications1.mp4` and inaccessible portions
of `.test-tmp`. Preserve them. Do not clean, reset, delete, stage or commit broadly without the
owner's explicit instruction and a fresh status/diff review.

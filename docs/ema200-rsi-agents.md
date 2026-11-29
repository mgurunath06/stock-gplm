# EMA200 + RSI divergence multi-agent research

`stock_gplm.app.ema200_rsi_agents` searches the owner's general hypothesis across the stock universe and each timeframe independently. It is not tied to HDFCLIFE.

## Agent roles

1. **Identification Agent** creates a bounded, deduplicated mix of aggressive and confirmed-divergence candidates.
2. **Attribution Agent** measures which parameter values are associated with stronger validation results and records interactions as an open limitation.
3. **Owner Advocate Agent** acts like the owner: rejects complacent ranking, demands improvement, retains both entry modes, and selects strong challengers for the next iteration.
4. **Local LLM Advisor Agent** uses local Ollama when available to suggest diverse parameter combinations from aggregate attribution and critic feedback. Suggestions are restricted to the configured grid and must pass the deterministic evaluator.
5. **Critic Agent** rejects insufficient samples, weak adjusted expectancy, unstable months, low profit factor, and stock concentration.
6. **Coordinator / Validator** iterates until convergence or a hard budget, freezes the champion, and reads the post-2026-08-13 test only once.

The Owner Advocate and Local LLM Advisor can demand more exploration but cannot see the locked final test early, change results, or weaken the Critic's gates. If Ollama or the configured local model is unavailable, the deterministic agents continue and record the failure in `local_llm_advice.json`.

To avoid repeatedly backtesting millions of stock-candidate combinations, iterative discovery uses a deterministic 240-stock sample. The best exploration candidate is frozen, then evaluated once across all 2,378 configured stocks; that single traversal records its full-universe development evidence and locked final test without using either to revise the parameters. The sample makes hypothesis iteration affordable while the reported verdict remains a full-universe result.

## Signal definitions

- **Aggressive/live:** a prior swing low is already confirmed. A completed candle tests EMA200, makes a lower/equal low, has stronger RSI than RSI at that earlier price low, and satisfies the selected reversal confirmation. The fill is the next candle's open, never the touch candle's low.
- **Confirmed:** two price swing lows are compared after the second pivot is confirmed. RSI is read at those exact price-low candles. This is later than the owner's yellow-arrow entry but strictly causal.

The grid tests RSI period, pivot strength, EMA-touch tolerance, equal-low tolerance, minimum RSI improvement, reclaim, EMA200 slope context, confirmation, stop, target, and holding horizon. RSI(3) is the owner-example seed; RSI(14) and other periods compete normally.

## Chronology and stopping

- Intraday training starts 2026-01-01 and validation starts 2026-06-01, matching the shorter minute-history coverage.
- Daily/weekly/monthly training starts 2010-01-01 and validation starts 2025-01-01.
- Both development lanes end on 2026-08-13.
- Locked final test: 2026-08-14 onward, read once after convergence.
- Stop: configured maximum iterations/evaluations, exhausted neighbours, or three iterations without a material adjusted-LCB improvement.

The program applies a candidate-count penalty to the lower confidence bound. It may finish with `NO_ROBUST_WINNER`; it never loops until chance produces a profitable backtest.

## Owner commands

Plan only:

```powershell
cd H:\Guru\Learning\StockGLPM\app
$env:PYTHONPATH = "src"
python -m stock_gplm.app.ema200_rsi_agents --stocks all --timeframes "1m,3m,5m,15m,30m,60m,4h,1d,1w,1mo" --workers 20 --dry-run
```

Full resumable run:

```powershell
cd H:\Guru\Learning\StockGLPM\app
$env:PYTHONPATH = "src"
python -m stock_gplm.app.ema200_rsi_agents --stocks all --timeframes "1m,3m,5m,15m,30m,60m,4h,1d,1w,1mo" --workers 20 --name "ema200-rsi-full"
```

Rerun the same command to resume. Results go to `var/ema200-rsi-agents/<name>-<fingerprint>/`. Each timeframe contains iteration proposals, parameter attribution, Owner Advocate demands, critiques, `leaderboard.csv`, `final_test_trades.csv`, `state.json`, and `REPORT.md`. `candidate.json` is written only when both development and final gates pass.

The current universe snapshot creates survivorship bias, and short minute-history coverage may bias the lowest timeframes. Reports must retain those limitations. A development candidate still requires prospective paper trading.

# EMA13 x EMA20 profitability agent

This is the objective-specific agent. Every candidate begins with a mandatory completed-bar bullish
EMA13 cross above EMA20. It cannot substitute another strategy. It searches causal feature subsets,
hierarchical stock/sector context, the saved entry/stop/exit plans, and strict trade/skip thresholds.

The target report is Nifty 100. Broader-stock history is used only to support pooled model training
when individual Nifty 100 samples are sparse. Each GPU XGBoost plan model selects its decision
threshold from the chronological training-tail calibration slice; test-month outcomes never select a
threshold or plan.

Local or cloud models may propose bounded feature subsets and tree settings from the saved feature
names. They receive no candle rows and cannot alter outcomes or gates. Built-in experiments ensure the
agent still runs if an LLM is unavailable. All proposals are fixed before walk-forward evaluation.

Run:

```powershell
cd H:\Guru\Learning\StockGLPM\app
$env:PYTHONPATH = 'src'
python -m stock_gplm.app.ema_profit_agent --mode hybrid --allow-cloud
```

Repeat the identical command to resume. Outputs are under
`var/ema-profit-agent/ema13x20-agent-<id>/`. Historical months have already been inspected, so even a
passing result is a development candidate requiring frozen future paper trading.

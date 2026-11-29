# Autonomous strategy research agent

`stock_gplm.app.strategy_agent` is a resumable supervisor over the existing exact-library tuner and
the move-first/probe discovery engines. It tests the configured strategy library as written, asks a
local or cloud model for bounded declarative hypotheses, evaluates all proposals after costs, and
keeps the CONFIRM segment out of model prompts.

The default hybrid order is local Ollama first, across 1d, 15m, 60m and 5m. It tunes existing
strategies and independently performs move-first and probe discovery. If any local result passes the
configured gates, paid cloud stages are skipped. Otherwise, `--allow-cloud` permits MWAPI with
StartupAPI fallback within the agent's USD cap. Keys remain in the existing environment/.env setup;
they are never written into agent state or prompts. Only aggregate facts, not candle rows, are sent.

The local model's Ollama process is inspected after calls. The report records `size_vram` and does not
claim GPU assistance unless the requested model is actually resident in VRAM.

Run from PowerShell:

```powershell
cd H:\Guru\Learning\StockGLPM\app
$env:PYTHONPATH = 'src'
python -m stock_gplm.app.strategy_agent --mode hybrid --allow-cloud
```

For the recommended first focused run on the current Nifty 100 snapshot:

```powershell
python -m stock_gplm.app.strategy_agent --mode hybrid --allow-cloud --stocks nifty100 --name nifty100-agent
```

The run records the source symbols in `universe.json`. Current constituents introduce survivorship
bias, so a pass is still a development/paper-trading candidate rather than historical proof.

The command is intentionally substantial and owner-run. It prints continuous progress and is
resumable: repeat the identical command after interruption. Limit a first run when desired:

```powershell
python -m stock_gplm.app.strategy_agent --mode local --timeframes 1d --tracks tune,discover_moves
```

Outputs are under `var/strategy-agent/profit-agent-<id>/`. `REPORT.md` ends in either
`DEVELOPMENT_CANDIDATES` or `NO VALIDATED STRATEGY`. A candidate is not live-trading approval because
the historical CONFIRM period has already been inspected; it must be frozen and paper-traded on new
data.

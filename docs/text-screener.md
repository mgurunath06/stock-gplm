# Text screener

Open Text screener in the Live Lab navigation. Type a filter, choose a timeframe and universe, and press Run. It converts the text (using the local LLM when needed), validates the expression, and immediately scans. The interpreted expression appears alongside the results. Changing inputs clears old results; responses for older inputs are discarded.

Searches run in small batches and update progress and partial matches after every batch. A run loads missing watchlist or all-universe candles on demand instead of marking symbols unavailable merely because dashboard startup is still loading them. Daily searches ingest only daily files. Intraday screens validate and compose only the newest bounded minute sessions required for indicator warmup, rather than loading every historical minute file for every stock. Stop immediately cancels the browser request and unlocks Run. Changing inputs during a search also stops that search. The server checks cancellation between symbols; a current single-symbol file ingestion or local model request may finish before its result is discarded. A new search can start immediately.

Standard Bollinger wording is deterministic: `candle outside Bollinger Bands` means the latest completed close is above `SMA(close, 20) + 2 * stdev(close, 20)` or below `SMA(close, 20) - 2 * stdev(close, 20)`, unless the text supplies another period or deviation multiplier. Hard HTTP/parser/scan failures are shown in red; unavailable-symbol details are also red and remain separate from a valid zero-match result. Starting a new filter clears the prior selected stock and chart.

Click a result row or Chart to open its symbol and searched timeframe directly beside the results on Text screener, without navigating to the workspace. On narrow screens the chart is below the results. The chart shows the searched expression and matching candle timestamp; EMA/SMA(close, period) clauses receive indicator lines calculated over displayed candles. Other clauses remain visible as text. This display-window calculation can differ from the screener's full-history warmup. Matching symbols outside the watchlists remain available for charting in server memory.

Examples:

- `stocks having EMA 13xEMA 20`: EMA13 crosses above EMA20 on the latest completed candle.
- `EMA13 above EMA20 and RSI14 above 50`: ongoing EMA relationship plus RSI condition.
- `price above EMA50`: closing price above its 50-bar EMA.
- `volume above 1000000`: volume in the selected candle.
- `stocks near 0.1 % of EMA 200 daily`: close between EMA200 × 0.999 and EMA200 × 1.001, inclusive. Proximity means a symmetric percentage tolerance. Insufficient indicator history is reported as skipped rather than a non-match.

Simple indicator phrases use a deterministic converter. If conversion fails, the local Ollama `qwen3:14b` model deciphers natural language into a candidate expression and interpretation. The existing DSL parses and validates that output before it can run. Ambiguous requests return clarification text; unsupported or invalid expressions return errors. Conversion identifies its source. Run uses the exact reviewed expression, with no second model interpretation. No cloud model or model installation is used.

Daily, 5m, 15m, 30m and 60m use stored completed candles. Matching rows show their individual dates. All named watchlists is the default; entire local universe enumerates locally available cash-equity directories and may take several minutes. Missing/insufficient data is listed separately. No full-universe scan is run by the agent during delivery.

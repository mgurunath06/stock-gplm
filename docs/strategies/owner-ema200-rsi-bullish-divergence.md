# Owner pattern: EMA 200 support with RSI bullish divergence

Recorded 2026-11-25 from the owner's HDFCLIFE TradingView example.

## Observation

- Example: HDFCLIFE, 3-minute chart.
- The yellow-arrow entry was taken as price tested the 200 EMA near Rs 590.
- Buy thesis: a test of the 200 EMA is worth considering on any timeframe when RSI is strengthening and shows bullish divergence.
- The chart uses RSI(3). The screenshot is an example, not evidence that the setup is profitable.

## Testable, causal interpretation

Evaluate each timeframe independently. Do not use a later pivot or later RSI value to justify an earlier entry.

1. **EMA 200 test:** the candle low touches or briefly crosses the EMA 200 within a configurable tolerance.
2. **Price low:** price makes a lower low or approximately equal low versus an earlier completed swing low.
3. **RSI strength / bullish divergence:** RSI at the new price low is above RSI at the earlier price low and is rising at the decision candle.
4. **Entry:** test both (a) an aggressive entry at the EMA 200 test when the divergence is already observable and (b) a confirmed entry after price turns up. The owner's marked entry is the aggressive form.
5. **Invalidation:** a protective stop belongs below the new swing low, with costs, slippage and tick size included.

## Parameters to test

- Timeframe: all available candle timeframes; preserve 3-minute data when supported rather than silently replacing it with 5-minute data.
- RSI period: start with 3 to match the example; compare 14 separately.
- EMA-touch tolerance: percentage and ATR-normalized variants.
- Earlier-low lookback and minimum RSI improvement.
- Rising-EMA-200 versus flat/falling-EMA-200 context as separate cohorts, not an assumed rule.
- Aggressive touch entry versus confirmed reversal entry.

## Evidence status

`OWNER_OBSERVED_HYPOTHESIS` only. No backtest, cross-stock validation or profitability claim has been made. Preserve the HDFCLIFE 3-minute example as a labelled case when the source candles and exact entry timestamp are available.

The general iterative research program and owner-run command are documented in `docs/ema200-rsi-agents.md`.

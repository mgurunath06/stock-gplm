# Cross lab - when is an EMA fast x slow cross worth taking?

Program: `src/stock_gplm/app/cross_lab.py`. Config: `config/research/cross_lab.json`. Owner request 2026-11-25.

```powershell
cd H:\Guru\Learning\StockGLPM\app; $env:PYTHONPATH="src"; $py="E:\Guru\Learning\Alekhya\venv\Scripts\python.exe"
& $py -m stock_gplm.app.cross_lab --symbols RELIANCE --tf 15m
& $py -m stock_gplm.app.cross_lab --universe nifty100 --tf 5m,15m,30m,60m --workers 16
& $py -m stock_gplm.app.cross_lab --universe nifty100 --tf 15m --llm local     # + LLM-proposed rules
```
Repeat the same command to resume. `--rebuild` recomputes trades. `--run NAME` picks the output folder.
Output: `H:\Guru\Learning\StockGLPM\state\reports\cross_lab\<run>\` - REPORT.md, leaderboard.csv,
candidates.json (enabled=false), results.json, trades/<tf>/<SYM>.csv.gz, progress.log.

## Steps
1. Candles from raw Shoonya minute files (both roots, `.done` required, raw untouched, bad candles dropped and
   counted, incomplete candles dropped, nothing filled). Minute cache: `state/cross_lab/cache/minute`.
2. Every cross (signal = cross candle close, entry = next open) is traded with each exit plan in `exits`, costs from
   `config/app/gplm.json` (intraday vs delivery when held overnight). Cash shorts are same-day only.
3. ~33 indicator values at the signal; directional ones flipped for shorts (high = with the trade; RSI = 100-RSI).
4. Information check: share of crosses reaching +2 ATR before -1 ATR vs random candles.
5. Dev scan (up to `cutoff`): all single conditions + all pairs of different features, thresholds at dev
   quantiles; ranked by lower confidence bound of avg R; both dev halves must be positive.
6. Permutation test (R shuffled in dev, whole scan repeated) -> p-value of the best rule (multiple-testing guard).
7. One look at the test window. Gates in `acceptance` (stock / pooled).
8. Pooled scan across the universe; the top pooled rules are also tested per stock.
9. `--llm local|cloud|both`: providers from `config/research/providers.json` via `tune_llm.call`; the model sees
   only aggregate dev tercile statistics (no candles, no test data) and proposes 1-3 condition rules, which are
   evaluated like any other (Bonferroni over the LLM rules). Cloud spend capped by `llm.max_cloud_usd`.

## Daily trend
11 daily trend states from the previous daily close (Shoonya raw daily, bonus/split factor applied only when the raw
series still shows the jump; missing recent days taken from that day's minute candles): d_close_e20, d_close_e50,
d_close_e200, d_e20_e50, d_e50_e200, d_e20_rising, d_e13_e20, d_ret20, d_di_adx20, d_close_e50_e200,
d_close_e20_rising. +1 = daily trend with the trade (shorts flipped), -1 against, 0 neither. The scan learns which
(if any) helps, as conditions like `d_close_e50 == 1`.

## Exit plans
`owner2` (owner 2026-11-25) = near the cross -> buy next open; far from EMA13 (> `near_atr` ATR) -> wait for a candle
that dips to EMA13 and closes back above it (shorts mirror), buy next open; swing stop; EMA200 is the target only
when it lies ahead by >= `e200_atr` ATR, otherwise exit on a close beyond EMA20. List values in a plan form a grid;
the variant is chosen on dev per stock and pooled (REPORT section 2b, learned_settings.json), test looked at once.
`owner` = swing stop (extreme of the last opposite EMA run), target EMA200 if the signal closes on the wrong side
of it, else exit on a close beyond EMA20. `atr_trail` = 1.5 ATR stop, 2 ATR trailing. `swing_rr2`, `atr_rr2` =
fixed 2R target. `opp_cross` = exit on the reverse cross. Add more in the config without code changes.

## Findings 2026-11-25 (RELIANCE 15m; Nifty 100 15m/60m) - see the chat report
Unfiltered EMA13x20 loses after costs on every exit plan; crosses reach +2 ATR before -1 ATR no more often than
random candles (pooled 32.7%/34.1% vs 32.9%/32.8%); best dev filters have permutation p 0.2-0.9 and fail on test.

2026-11-25 (owner2): learned near_atr / e200_atr on RELIANCE 15m still loses (long dev -0.43R / test -0.55R; short
-0.17R / -0.67R). Against the owner's own marked trades (owner_trades*.csv, 64 matched to a cross): the same mechanical
exits on HIS picked crosses give +0.11R (PF 1.63, win 46%); on the crosses he did not pick -0.54R. His picks have
stronger momentum at the cross (ret_8, MACD histogram, EMA20 slope, distance above VWAP and EMA13), fewer recent
crosses, and bigger stops. A logistic model of his picks did not reproduce the edge on dev.

2026-11-25 (daily trend): none of the 11 definitions helps. RELIANCE longs with a bullish daily trend do worse;
Nifty 100 pooled 15m: every definition within +-0.05R of unfiltered, all negative. The owner's RELIANCE picks were less
often with the short-term daily trend than the skipped crosses (after a daily pullback).

# Live dashboard

`Start_StockGLPM_Web.bat` starts (or reuses) the local dashboard and watchdog, then calls the dashboard's
idempotent collector-start endpoint before opening the browser. That endpoint publishes the current named-
watchlist union to Oracle and starts both `live_collector.py` and `cloud_sync.py` when absent. Existing Oracle
processes are left running. A cloud or authentication failure is printed in the startup window and remains
visible in Data Link; it does not prevent the read-only dashboard from opening.

Market cards use the live feed when available and otherwise show dated official local index daily candles, including sector indices. An unavailable market regime is shown explicitly.

Behaviour profiles are calculated from local completed candles even with the collector stopped. Monthly direction, price character and volatility are described in words; these are descriptive statistics, separate from model training.

Data Link summarizes the oldest and newest stored daily dates for monitored stocks. Its table contains only incomplete stocks or stocks behind the newest monitored daily date. This is relative local completeness, not a claim that the exchange's latest session has arrived. Collector start/stop/restart and local analysis refresh are available there.

Research coverage is the research feeder's ledger count. It does not include every separately executed agent run and does not establish neural training completion. The strategy evaluation report (formerly labelled scorecard) ranks historical strategy evidence.

When live filters match no setups, the workspace shows the latest 50 recorded setups ordered by bar timestamp, then agreement. These retain their historical dates and outcomes. Algorithm rows include frozen rule descriptions and the exact expression in the tooltip.

Timeframe buttons apply to both the recorded top-50 fallback and the algorithm panel, including a separate 1D toggle. Selected-stock extras also respect disabled timeframes. The top-50 fallback relaxes the time window but preserves timeframe and minimum agreement.

Explain resolves current and historical recorded groups directly and reports contributing rules, reference levels and evidence without requiring a local language model. Confidence displays historical win percentage and `n` (trade sample count); pooled indicates market-wide evidence. LOW follows the recorded evidence rule, including negative cautious net returns or insufficient samples; it is not another name for the win percentage.
# Startup loading

The dashboard publishes locally stored prices one stock at a time during startup instead of waiting for the
whole watchlist to finish. A progress strip distinguishes index loading, watchlist price loading, algorithm
evaluation and behaviour-profile generation. Algorithm rows are also published in small batches. `GET /api/state` exposes this as `data_load`
with `state`, `phase`, `done`, `total`, `available`, `current` and `elapsed_s` fields.

## Pre-market opening outlook

Between 06:00 and 09:15 IST on weekdays, the workspace shows a pre-market strip. It reports a qualified
gap-up, near-flat or gap-down bias only when `data/derived/premarket/latest.json` contains a fresh bounded
`stock-gplm.premarket.v1` snapshot from an `OFFICIAL_EXCHANGE` or `LICENSED_VENDOR` source. It prefers a
fresh `nifty_indicative_open` after 09:00; otherwise it uses the percentage move supplied for `gift_nifty`.
Values older than 15 minutes are displayed as stale and never become a directional call.

## Live candle durability and day rollover

The PC journals every received live one-minute bar under the configured
`data.minute_derived_roots`. After the 15:29 bar, a symbol/session is published as an immutable
derived triplet only when all 375 regular-session minutes are present and duplicates agree.
Incomplete or conflicting streams remain in the journal and use the historical cloud download as
fallback. The derived files are never written into the provider raw tree and their audit is
`var/runs/live-stream-candle-audit.jsonl`.

When Live Lab was started without an explicit `--date`, it replaces its process after the IST date
changes. The replacement selects the new `~/gplm-live/data/YYYY-MM-DD` stream, so a healthy process
cannot remain pinned to the prior trading day.

Example derived snapshot (the dashboard reads it but never edits provider data):

```json
{
  "contract": "stock-gplm.premarket.v1",
  "source": "licensed NSE IX feed",
  "source_kind": "LICENSED_VENDOR",
  "asof": "2026-11-25T08:35:00+05:30",
  "gift_nifty": {"last": 25410.0, "reference": 25340.0, "change_pct": 0.28},
  "nifty_indicative_open": null
}
```

The displayed opening level is an approximation based on the previous stored NIFTY close and the supplied
GIFT percentage move. It is labelled as an estimate, not a prediction or trading signal. The repository does
not scrape NSE or NSE IX websites; a licensed/official feed connector must publish the derived snapshot.

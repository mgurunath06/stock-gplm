from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from stock_gplm.app import cross_model, kite_download, minute_sources


def cfg(tmp_path: Path) -> dict:
    value = cross_model.load_config()
    value["kite_minute_root"] = str(tmp_path / "kite-minute" / "NSE")
    value["fo_symbols"] = ["FOCO"]
    return value


def write_kite(tmp_path: Path, symbol: str, timestamps: list[str], closes: list[float]) -> None:
    root = tmp_path / "kite-minute" / "NSE"
    path = kite_download.window_path(root, symbol, pd.Timestamp(timestamps[0]).date(), pd.Timestamp(timestamps[-1]).date())
    candles = [[ts, close, close + 1, close - 1, close, 100] for ts, close in zip(timestamps, closes, strict=True)]
    kite_download.write_window(path, symbol, 1, pd.Timestamp(timestamps[0]).date(),
                               pd.Timestamp(timestamps[-1]).date(), candles)


def test_kite_reader_shape_and_never_fills_missing_minutes(tmp_path):
    stamps = ["2026-01-05T09:15:00+0530", "2026-01-05T09:17:00+0530"]
    write_kite(tmp_path, "ABC", stamps, [100, 102])
    frame, info = minute_sources.load_minutes_kite("ABC", cfg(tmp_path), tmp_path / "cache")
    assert list(frame.columns) == ["open", "high", "low", "close", "volume"]
    assert list(frame.index.strftime("%H:%M")) == ["09:15", "09:17"]
    assert len(frame) == 2 and info["source"] == "kite"


def test_session_schedule_boundaries_control_squareoff_and_last_entry(tmp_path):
    value = cfg(tmp_path)
    index = pd.DatetimeIndex(["2026-08-02 10:00", "2026-08-03 10:00", "2026-12-07 10:00"])
    ends, square = minute_sources.session_controls("FOCO", index, value)
    last = minute_sources.short_last_entries("FOCO", index, value)
    assert ends.tolist() == ["15:30", "15:15", "15:30"]
    assert square.tolist() == ["15:15", "15:00", "15:15"]
    assert last.tolist() == ["14:45", "14:30", "14:45"]


def test_missing_fo_list_infers_auction_membership_per_day(tmp_path):
    stamps = ["2026-08-03T09:15:00+0530", "2026-08-03T15:14:00+0530"]
    write_kite(tmp_path, "INFER", stamps, [100, 101])
    value = cfg(tmp_path)
    value.pop("fo_symbols")
    _, info = minute_sources.load_minutes_kite("INFER", value, tmp_path / "cache")
    assert info["inferred_fo_dates"] == ["2026-08-03"]
    ends, square = minute_sources.session_controls("INFER", pd.DatetimeIndex(["2026-08-03 10:00"]), value,
                                                   inferred_dates=info["inferred_fo_dates"])
    assert ends.tolist() == ["15:15"] and square.tolist() == ["15:00"]


def test_auction_day_controls_resampling_entry_and_squareoff(tmp_path):
    value = cfg(tmp_path)
    raw_index = pd.date_range("2026-08-03 14:55", "2026-08-03 15:19", freq="min")
    raw = pd.DataFrame({"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1.0}, index=raw_index)
    resampled = minute_sources.resample(raw, 5, "FOCO", value)
    assert resampled.index.max().strftime("%H:%M") == "15:10"
    assert set(resampled._squareoff) == {"15:00"}
    bar_index = pd.to_datetime(["2026-08-03 14:25", "2026-08-03 14:30",
                                "2026-08-03 14:35", "2026-08-03 15:00"])
    bars = pd.DataFrame({"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1.0}, index=bar_index)
    bars["_squareoff"] = "15:00"
    bars["_short_last_entry"] = "14:30"
    feat = pd.DataFrame({"e13": 100.0, "ef": 90.0, "es": 110.0, "atr": 10.0,
                         "e20": 200.0, "e200": 50.0, "swing": 110.0}, index=bars.index)
    plan = [{"plan_id": "p", "entry": "next_open", "exit": "ema20", "stop": "atr", "stop_atr": 1.0}]
    late = pd.DataFrame({"i": [1], "side": [-1], "slippage_bps": [5.0]})
    settings = {**value["session"], "long_overnight": True, "max_bars": {"15m": 20, "default": 20},
                "timeframe": "15m", "base_slippage_bps": 5.0}
    assert cross_model.simulate_plan_grid_numpy(bars, feat, late, plan, settings, (0.0, 0.0)).entry_i[0, 0] == -1
    entered = pd.DataFrame({"i": [0], "side": [-1], "slippage_bps": [5.0]})
    sim = cross_model.simulate_plan_grid_numpy(bars, feat, entered, plan, settings, (0.0, 0.0))
    assert sim.entry_i[0, 0] == 1
    assert sim.exit_i[0, 0] == 3 and sim.reason[0, 0] == "squareoff"


def test_symbol_reuse_guard_drops_segment_before_last_long_gap(tmp_path):
    stamps = ["2016-01-04T09:15:00+0530", "2016-01-04T09:16:00+0530",
              "2019-09-19T09:15:00+0530", "2019-09-19T09:16:00+0530"]
    write_kite(tmp_path, "360ONE", stamps, [57, 58, 300, 301])
    frame, info = minute_sources.load_minutes_kite("360ONE", cfg(tmp_path), tmp_path / "cache")
    assert frame.index.min().date().isoformat() == "2019-09-19"
    assert info["reuse_guard_date"] == "2019-09-19"


def test_listing_date_override(tmp_path):
    stamps = ["2020-01-02T09:15:00+0530", "2021-01-04T09:15:00+0530"]
    write_kite(tmp_path, "NEWCO", stamps, [100, 110])
    value = cfg(tmp_path)
    value["listing_dates"] = {"NEWCO": "2021-01-01"}
    frame, info = minute_sources.load_minutes_kite("NEWCO", value, tmp_path / "cache")
    assert frame.index.min().date().isoformat() == "2021-01-04"
    assert info["listing_date"] == "2021-01-01"


def test_non_reverting_spike_is_flagged_not_dropped(tmp_path):
    stamps = [f"2026-01-05T09:{minute:02d}:00+0530" for minute in range(15, 22)]
    write_kite(tmp_path, "SPIKE", stamps, [100, 100, 130, 131, 132, 133, 134])
    frame, info = minute_sources.load_minutes_kite("SPIKE", cfg(tmp_path), tmp_path / "cache")
    assert len(frame) == 7
    assert info["spikes_flagged"] == 1
    assert "09:17:00" in info["spike_timestamps"][0]


def test_nifty_features_are_causal_at_signal_bar(tmp_path):
    del tmp_path
    index = pd.date_range("2023-01-02 09:15", periods=240, freq="15min")
    stock = pd.DataFrame({"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1.0}, index=index)
    market = stock.copy()
    market["close"] = np.linspace(100, 130, len(index))
    daily_index = pd.bdate_range("2022-01-03", periods=260)
    daily = pd.DataFrame({"close": np.linspace(100, 150, len(daily_index))}, index=daily_index)
    base = cross_model.add_market_features(pd.DataFrame(index=index), stock, market, daily, 15)
    signal_i = 210
    changed_market = market.copy()
    changed_market.iloc[signal_i + 1:, changed_market.columns.get_loc("close")] += 1000
    changed_daily = daily.copy()
    changed_daily.loc[changed_daily.index > index[signal_i].normalize(), "close"] += 1000
    changed = cross_model.add_market_features(pd.DataFrame(index=index), stock, changed_market, changed_daily, 15)
    cols = [x for x in base if x.startswith("nifty_")]
    np.testing.assert_allclose(base.iloc[signal_i][cols].to_numpy(float),
                               changed.iloc[signal_i][cols].to_numpy(float), equal_nan=True)


def test_compact_cache_round_trip_matches_long_outcomes(tmp_path):
    events = pd.DataFrame({"symbol": ["A", "A"], "timeframe": ["15m", "15m"],
                           "signal": pd.to_datetime(["2024-01-02 10:00", "2024-01-03 10:00"]),
                           "side": [1, -1], "event_kind": ["cross", "cross"]})
    plans = [{"plan_id": "p1"}, {"plan_id": "p2"}]
    matrix = np.array([[1.25, np.nan], [-0.5, 2.0]], dtype=np.float64)
    paths = cross_model.write_compact_unit(tmp_path, "A", "15m", events, plans, matrix)
    restored = cross_model.read_compact_unit(paths["events"]).pivot(index="signal", columns="plan_id", values="net_r")
    restored = restored.reindex(columns=["p1", "p2"])
    np.testing.assert_allclose(restored.to_numpy(), matrix.astype(np.float32), equal_nan=True)
    assert np.load(paths["outcomes"], mmap_mode="r").dtype == np.float32

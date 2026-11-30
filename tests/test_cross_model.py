from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from stock_gplm.app import cross_lab, cross_model
from stock_gplm.app.compute import torch_status


def candles(days: int = 24, bars_per_day: int = 20) -> pd.DataFrame:
    idx = []
    for day in pd.bdate_range("2026-01-02", periods=days):
        idx.extend(pd.date_range(pd.Timestamp(day) + pd.offsets.Minute(555), periods=bars_per_day, freq="15min"))
    n = len(idx)
    wave = 100 + np.linspace(0, 8, n) + 3 * np.sin(np.arange(n) / 7)
    return pd.DataFrame({"open": wave - .08, "high": wave + .7, "low": wave - .7,
                         "close": wave, "volume": 1_000_000 + np.arange(n) * 100}, index=pd.DatetimeIndex(idx))


def config(tmp_path: Path | None = None) -> dict:
    cfg = cross_model.load_config()
    if tmp_path is not None:
        cfg["cache_root"] = str(tmp_path / "cache")
        cfg["out_root"] = str(tmp_path / "reports")
    return cfg


def setup_events(cfg: dict):
    bars = candles()
    feat, events = cross_model.event_features(bars, bars, 15, pd.DataFrame(), cfg)
    events = events[events.i > 205].reset_index(drop=True)
    assert len(events)
    return bars, feat, events


def settings(cfg: dict, tf: str = "15m") -> dict:
    return {**cfg["session"], "long_overnight": cfg["long_overnight"],
            "pullback_max_wait": cfg["pullback_max_wait"], "max_bars": cfg["max_bars"],
            "timeframe": tf, "base_slippage_bps": cfg["base_slippage_bps"]}


def scalar_reference(bars, feat, event, plan, cfg, costs):
    i, side = int(event.i), int(event.side)
    o, h, l, c = (bars[x].to_numpy(float) for x in ("open", "high", "low", "close"))
    atr, e13, e20, e200 = (feat[x].to_numpy(float) for x in ("atr", "e13", "e20", "e200"))
    up = (feat.ef > feat.es).to_numpy(bool)
    day = bars.index.normalize().to_numpy()
    hm = np.array([x.strftime("%H:%M") for x in bars.index])
    q = i
    if plan["entry"] == "pullback" and abs(c[i] - e13[i]) > plan["near_atr"] * atr[i]:
        q = -1
        for k in range(i + 1, min(len(bars) - 1, i + 1 + cfg["pullback_max_wait"])):
            if up[k] != up[i] or (side == -1 and (day[k] != day[i] or hm[k] > cfg["session"]["short_last_entry"])):
                break
            if (side == 1 and l[k] <= e13[k] and c[k] > e13[k]) or (side == -1 and h[k] >= e13[k] and c[k] < e13[k]):
                q = k
                break
    if q < 0 or q + 1 >= len(bars):
        return np.nan
    ei = q + 1
    if side == -1 and (day[ei] != day[q] or hm[q] > "14:45" or hm[ei] > "14:45"):
        return np.nan
    entry = o[ei]
    if plan["stop"] == "swing":
        stop = feat.swing.iloc[i] - side * plan["swing_offset_atr"] * atr[q]
    else:
        stop = entry - side * plan["stop_atr"] * atr[q]
    risk = (entry - stop) * side
    if not risk > 0:
        return np.nan
    target = entry + side * plan.get("rr", np.nan) * risk
    current, best = stop, entry
    owner_target = (e200[q] - entry) * side >= plan.get("e200_atr", np.nan) * atr[q]
    max_bars = cfg["max_bars"]["15m"]
    for k in range(ei, len(bars)):
        if side == -1 and (day[k] != day[ei] or hm[k] >= "15:15"):
            exit_ = o[k] if day[k] == day[ei] else c[k - 1]
            break
        if (side == 1 and l[k] <= current) or (side == -1 and h[k] >= current):
            exit_ = min(o[k], current) if side == 1 else max(o[k], current)
            break
        kind = plan["exit"]
        if kind == "owner" and ((owner_target and ((side == 1 and h[k] >= e200[k - 1]) or (side == -1 and l[k] <= e200[k - 1]))) or
                                (not owner_target and (c[k] - e20[k]) * side < 0)):
            exit_ = (max(o[k], e200[k - 1]) if side == 1 else min(o[k], e200[k - 1])) if owner_target else c[k]
            break
        if kind == "ema20" and (c[k] - e20[k]) * side < 0:
            exit_ = c[k]
            break
        if kind == "reverse_cross" and up[k] != up[i]:
            exit_ = c[k]
            break
        if kind == "ema200_only" and ((side == 1 and h[k] >= e200[k - 1]) or (side == -1 and l[k] <= e200[k - 1])):
            exit_ = max(o[k], e200[k - 1]) if side == 1 else min(o[k], e200[k - 1])
            break
        if kind == "rr" and ((side == 1 and h[k] >= target) or (side == -1 and l[k] <= target)):
            exit_ = max(o[k], target) if side == 1 else min(o[k], target)
            break
        if kind == "atr_trail":
            best = max(best, h[k]) if side == 1 else min(best, l[k])
            proposed = best - side * plan["trail_atr"] * atr[k]
            current = max(current, proposed) if side == 1 else min(current, proposed)
        if k - ei >= max_bars:
            exit_ = c[k]
            break
    else:
        return np.nan
    slip = float(event.slippage_bps)
    rate = costs[1 if day[k] != day[ei] else 0] + 2 * (slip - cfg["base_slippage_bps"]) / 1e4
    return ((exit_ - entry) * side - rate * entry) / risk


def test_signal_features_and_next_open_entry_have_no_lookahead():
    cfg = config()
    bars, feat, events = setup_events(cfg)
    event = events.iloc[0]
    plan = [{"plan_id": "x", "entry": "next_open", "exit": "ema20", "stop": "atr", "stop_atr": 1.5}]
    original = cross_model.simulate_plan_grid_numpy(bars, feat, events.iloc[[0]], plan, settings(cfg), (.001, .002))
    changed = bars.copy()
    changed.iloc[int(event.i) + 2:, changed.columns.get_indexer(["open", "high", "low", "close"])] += 500
    feat2, events2 = cross_model.event_features(changed, changed, 15, pd.DataFrame(), cfg)
    same = events2[events2.signal == event.signal].iloc[[0]]
    again = cross_model.simulate_plan_grid_numpy(changed, feat2, same, plan, settings(cfg), (.001, .002))
    cols = ["dist_e13_atr", "dist_e20_atr", "rsi3", "adx", "macd_hist_atr", "swing_stop_atr"]
    np.testing.assert_allclose(event[cols].to_numpy(float), same.iloc[0][cols].to_numpy(float), equal_nan=True)
    assert original.entry_i[0, 0] == again.entry_i[0, 0]
    assert original.entry[0, 0] == again.entry[0, 0]


def test_every_plan_matches_slow_reference():
    cfg = config()
    bars, feat, events = setup_events(cfg)
    event = events.iloc[[0]].copy()
    plans = cross_model.expand_plans(cfg)
    costs = (.001, .002)
    got = cross_model.simulate_plan_grid_numpy(bars, feat, event, plans, settings(cfg), costs).net_r[0]
    want = np.array([scalar_reference(bars, feat, event.iloc[0], p, cfg, costs) for p in plans])
    np.testing.assert_allclose(got, want, atol=1e-12, rtol=1e-12, equal_nan=True)


@pytest.mark.skipif(not torch_status().get("usable"), reason="CUDA unavailable")
def test_torch_and_numpy_plan_grid_match():
    cfg = config()
    bars, feat, events = setup_events(cfg)
    plans = cross_model.expand_plans(cfg)[:30]
    cpu = cross_model.simulate_plan_grid_numpy(bars, feat, events.iloc[:3], plans, settings(cfg), (.001, .002))
    gpu = cross_model.simulate_plan_grid_torch(bars, feat, events.iloc[:3], plans, settings(cfg), (.001, .002))
    np.testing.assert_allclose(cpu.net_r, gpu.net_r, atol=1e-12, equal_nan=True)
    np.testing.assert_array_equal(cpu.exit_i, gpu.exit_i)


def test_three_minute_resample_is_session_aligned_and_drops_incomplete():
    idx = pd.date_range("2026-01-05 09:15", periods=7, freq="min")
    raw = pd.DataFrame({"open": np.arange(7) + 10, "high": np.arange(7) + 11, "low": np.arange(7) + 9,
                        "close": np.arange(7) + 10.5, "volume": 1}, index=idx)
    got = cross_lab.resample(raw, 3)
    assert list(got.index.strftime("%H:%M")) == ["09:15", "09:18"]
    assert got.iloc[0].open == 10 and got.iloc[0].close == 12.5 and got.iloc[0].volume == 3


def test_no_daily_shorts_and_no_late_short_entry():
    events = pd.DataFrame({"side": [1, -1], "signal": pd.to_datetime(["2026-01-01", "2026-01-02"])})
    assert cross_model.eligible_events(events, "1d").side.tolist() == [1]
    cfg = config()
    bars, feat, actual = setup_events(cfg)
    short = actual[actual.side == -1].iloc[[0]].copy()
    i = int(short.iloc[0].i)
    shifted = bars.copy()
    shifted.index = pd.DatetimeIndex([pd.Timestamp(x).normalize() + pd.offsets.Minute(886)
                                      for x in shifted.index])
    feat.index = shifted.index
    short.signal = shifted.index[i]
    plans = [{"plan_id": "x", "entry": "next_open", "exit": "ema20", "stop": "atr", "stop_atr": 1.0}]
    got = cross_model.simulate_plan_grid_numpy(shifted, feat, short, plans, settings(cfg), (.001, .002))
    assert got.entry_i[0, 0] == -1


def test_date_split_embargo_and_no_shared_symbol_date():
    cfg = config()
    cfg["split"] = {"development_end": "2023-12-31", "test_start": "2024-01-01", "embargo_sessions": 1}
    rows = pd.DataFrame({"symbol": ["A"] * 4, "signal": pd.to_datetime(["2023-12-29", "2024-01-01", "2024-01-02", "2024-01-03"])})
    dev, embargo, test = cross_model.split_by_date(rows, "15m", cfg)
    assert dev.signal.dt.date.astype(str).tolist() == ["2023-12-29"]
    assert embargo.signal.dt.date.astype(str).tolist() == ["2024-01-01"]
    assert test.signal.dt.date.astype(str).tolist() == ["2024-01-02", "2024-01-03"]
    assert not set(zip(dev.symbol, dev.signal.dt.date)) & set(zip(test.symbol, test.signal.dt.date))


def test_resume_skips_finished_unit(tmp_path):
    cfg = config(tmp_path)
    cache = tmp_path / "cache"
    cache.mkdir()
    paths = cross_model.compact_paths(cache, "RELIANCE", "15m")
    paths["events"].write_bytes(b"complete")
    paths["outcomes"].write_bytes(b"complete")
    paths["plans"].write_text("{}", encoding="utf-8")
    paths["done"].write_text("{}", encoding="utf-8")
    got = cross_model.build_unit("RELIANCE", "15m", cfg, str(cache), "cpu")
    assert got["status"] == "skipped"


def test_random_baseline_is_deterministic():
    a = cross_model.deterministic_random_baseline(np.arange(20), 5, 30, "rule-1")
    b = cross_model.deterministic_random_baseline(np.arange(20), 5, 30, "rule-1")
    assert a == b


def test_tiny_end_to_end_cli_writes_owner_outputs(tmp_path, monkeypatch):
    pytest.importorskip("lightgbm")
    cfg = config(tmp_path)
    cfg["timeframes"] = ["15m"]
    cfg["split"]["development_end"] = "2026-01-20"
    cfg["split"]["test_start"] = "2026-01-21"
    cfg["model"]["cv_folds"] = 2
    cfg["model"]["min_dev_trades"] = 2
    cfg["model"]["take_threshold_quantiles"] = [0.5]
    cfg["model"]["rule_tree_min_leaf"] = 1
    cfg["model"]["lightgbm"].update(n_estimators=4, min_child_samples=1, num_leaves=3)
    cfg["statistics"]["bootstrap_samples"] = 10
    dates = pd.bdate_range("2026-01-02", periods=20)
    toy_plans = cross_model.expand_plans(cfg)[:2]
    rows = []
    for n, day in enumerate(dates):
        for plan, bump in ((toy_plans[0], .2), (toy_plans[1], -.1)):
            rows.append({"symbol": "RELIANCE", "timeframe": "15m", "signal": pd.Timestamp(day) + pd.offsets.Hour(10),
                         "side": 1, "plan_id": plan["plan_id"], "net_r": np.sin(n) * .1 + bump,
                         "dist_e13_atr": n / 10, "e200_ahead_atr": 1.0, "exit_type": "ema20",
                         "stop_type": "atr", "timeframe_minutes": 15, "event_kind": "cross"})
    frame = pd.DataFrame(rows)
    cfg_path = tmp_path / "cross-model.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    def fake_build(symbol, tf, passed_cfg, cache_dir, device):
        path = Path(cache_dir)
        path.mkdir(parents=True, exist_ok=True)
        events = frame[frame.plan_id == toy_plans[0]["plan_id"]].drop(columns=["plan_id", "net_r", "exit_type", "stop_type"])
        matrix = frame.pivot(index="signal", columns="plan_id", values="net_r").reindex(columns=[p["plan_id"] for p in toy_plans]).to_numpy()
        cross_model.write_compact_unit(path, symbol, tf, events.reset_index(drop=True), toy_plans, matrix)
        return {"symbol": symbol, "timeframe": tf, "status": "complete"}

    monkeypatch.setattr(cross_model, "build_unit", fake_build)
    assert cross_model.main(["--symbols", "RELIANCE", "--tf", "15m", "--workers", "1", "--device", "cpu",
                             "--samples", "10", "--config", str(cfg_path), "--run-id", "tiny", "--quiet"]) == 0
    run = tmp_path / "reports" / "tiny"
    result = json.loads((run / "summary.json").read_text(encoding="utf-8"))
    assert result["hypotheses_tried"] > 0
    for name in ("report.md", "summary.json", "ledger.csv"):
        assert (run / name).exists() and (run / name).stat().st_size > 0
    assert "RELIANCE" in (run / "report.md").read_text(encoding="utf-8")

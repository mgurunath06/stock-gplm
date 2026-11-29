from __future__ import annotations

from pathlib import Path
from collections import defaultdict

import numpy as np
import pandas as pd
import pytest

from stock_gplm.app import strategy_dsl as dsl
from stock_gplm.app import live_lab
from stock_gplm.app.live_lab import Lab, evaluate_strategy_frame, live_strategy
from stock_gplm.app.strategy_engine import Exit, evaluate_entry_exit, exit_for, simulate
from stock_gplm.app.strategy_library import StrategyLibrary
from stock_gplm.m54.backtest import LaneMarket
from tests.fixtures.gen_long import generate_with_manifest


ROOT = Path(__file__).resolve().parents[2]


def _strategies():
    loaded = StrategyLibrary(
        [ROOT / "config" / "strategies" / "library", ROOT / "config" / "strategies" / "examples"],
        ROOT / ".tmp" / "s10" / "unused-library",
    ).load(record=False)
    assert not loaded.invalid
    return loaded.strategies


def _bars(timeframe: str) -> pd.DataFrame:
    minute, _ = generate_with_manifest(seed=1010, symbols=("RELIANCE",))
    minute = minute.copy()
    minute["volume"] *= 100
    if timeframe == "1d":
        grouped = minute.groupby("session", sort=True)
    else:
        width = int(timeframe.removesuffix("m"))
        minute["bucket"] = minute["minute"] // width
        grouped = minute.groupby(["session", "bucket"], sort=True)
    bars = grouped.agg(
        timestamp=("timestamp", "last"), open=("open", "first"), high=("high", "max"),
        low=("low", "min"), close=("close", "last"), volume=("volume", "sum"),
    ).reset_index()
    bars["session"] = bars["timestamp"].dt.date.astype(str)
    bars["end_ns"] = bars["timestamp"].astype("int64")
    return bars


def _market(frame: pd.DataFrame, timeframe: str) -> LaneMarket:
    sessions = frame["session"].to_numpy()
    session_id = pd.factorize(sessions, sort=True)[0].astype(np.int64) + 1
    close = frame["close"].to_numpy(float)
    high = frame["high"].to_numpy(float)
    low = frame["low"].to_numpy(float)
    previous = np.r_[close[0], close[:-1]]
    true_range = np.maximum(high - low, np.maximum(abs(high - previous), abs(low - previous)))
    atr = pd.Series(true_range).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
    intraday = timeframe.endswith("m")
    n = len(frame)
    return LaneMarket(
        timeframe, sessions, session_id, frame["end_ns"].to_numpy(np.int64),
        frame["open"].to_numpy(float), high, low, close, frame["volume"].to_numpy(float), atr / close,
        np.zeros(n, bool), np.zeros(n, bool), intraday, 98_550.0 if intraday else 252.0,
    )


def _ledger(result) -> list[tuple]:
    return [
        (int(trade["signal_t"]), int(trade["entry_index"]), round(float(trade["entry_price"]), 8),
         int(trade["exit_index"]), round(float(trade["exit_price"]), 8), trade["exit_reason"])
        for trade in result.trades
    ]


def _live_frame(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.copy()
    out["complete"] = True
    out["label"] = pd.to_datetime(out["timestamp"]).dt.strftime("%Y-%m-%d %H:%M")
    return out


def _lab(strategy: dict, frame: pd.DataFrame) -> Lab:
    lab = Lab.__new__(Lab)
    lab.day = str(frame["session"].iloc[-1])
    lab.strats = [strategy]
    lab._test_frame = frame
    lab.frame = lambda _symbol, _width: lab._test_frame
    lab.strategy_context = lambda _symbol, tf, data, live=False: dsl.Context.from_frame(data, tf, tf.endswith("m"))
    lab.evaluated_until = {("RELIANCE", next(iter(strategy["tfs"]))): "already-running"}
    lab.signals = defaultdict(dict)
    lab.bear = defaultdict(dict)
    lab.alerts = []
    lab.bear_events = []
    lab.strategy_errors = {}
    lab.setups = {}
    lab.behaviour = {}
    lab.evidence = None
    lab.last_eval = {}
    lab.log = lambda *_args, **_kwargs: None
    lab.add_note = lambda *_args, **_kwargs: None
    return lab


def _newest_pending(strategy_id: str, timeframe: str, end: int, monkeypatch) -> tuple[dict, pd.DataFrame]:
    definition = _strategies()[strategy_id]
    if strategy_id == "O2-020-ATR-T1":
        definition.doc["exit"] = {"max_hold_bars": 25, "stop_atr": 1.0, "target_atr": 2.0}
    strategy = live_strategy(definition)
    strategy["tfs"] = {timeframe}
    strategy["apply"] = lambda _symbol, _timeframe: True
    frame = _live_frame(_bars(timeframe).iloc[:end].reset_index(drop=True))
    lab = _lab(strategy, frame)
    monkeypatch.setattr(live_lab.NT, "setup", lambda *_args, **_kwargs: ({"key": "test"}, {}))
    lab.evaluate("RELIANCE", catch_up=False)
    pending = [alert for alert in lab.alerts if alert["state"] == "PENDING_ENTRY"]
    assert len(pending) == 1
    return pending[0], frame


@pytest.mark.parametrize(
    ("strategy_id", "timeframe"),
    [("owner-ema13x20-long", "15m"), ("O2-020-ATR-T1", "1d")],
)
def test_completed_candle_live_path_matches_one_batch(strategy_id: str, timeframe: str) -> None:
    definition = _strategies()[strategy_id]
    strategy = live_strategy(definition)
    bars = _bars(timeframe)

    last_live = None
    for end in range(2, len(bars) + 1):
        completed = bars.iloc[:end].reset_index(drop=True)
        context = dsl.Context.from_frame(completed, timeframe, timeframe.endswith("m"))
        last_live = evaluate_strategy_frame(strategy, completed, context, "RELIANCE", timeframe)
        assert len(last_live.signals) == end

    assert last_live is not None
    context = dsl.Context.from_frame(bars, timeframe, timeframe.endswith("m"))
    market = _market(bars, timeframe)
    policy = exit_for(definition.doc["exit"], "RELIANCE", timeframe, definition.id)
    batch = evaluate_entry_exit(definition, context, market, (0, len(market)), 0.0, 0.0,
                                definition.defaults(), exit_policy=policy)

    np.testing.assert_array_equal(last_live.signals, batch.signals)
    assert last_live.exit == batch.exit
    assert _ledger(last_live) == _ledger(batch)

    if strategy_id == "owner-ema13x20-long":
        assert any(not np.isclose(trade["entry_price"], market.open[trade["entry_index"]])
                   for trade in batch.trades), "fixture must exercise the owner's far-cross limit fill"


def test_live_aggregation_excludes_an_uncompleted_strategy_candle() -> None:
    from stock_gplm.app.live_lab import build_frame

    bars = [
        {"s": "RELIANCE", "t": f"2026-01-05T09:{15 + minute:02d}",
         "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 1_000}
        for minute in range(5)
    ]
    partial = build_frame(bars[:4], 5, "2026-01-05")
    complete = build_frame(bars, 5, "2026-01-05")
    assert not partial["complete"].any()
    assert complete["complete"].tolist() == [True]


@pytest.mark.parametrize(
    ("strategy_id", "timeframe", "end", "finite_target"),
    [("O2-020-ATR-T1", "15m", 461, True), ("owner-ema13x20-long", "15m", 364, False)],
)
def test_newest_signal_creates_one_pending_alert_with_entry_levels(
        strategy_id: str, timeframe: str, end: int, finite_target: bool, monkeypatch) -> None:
    alert, _ = _newest_pending(strategy_id, timeframe, end, monkeypatch)
    assert alert["entry"] is None
    assert alert["reference_entry"] is not None
    assert alert["stop"] is not None
    assert "target" in alert
    if finite_target:
        assert alert["target"] is not None
    assert alert["levels_reference"] is True


def test_candle_replay_alert_moves_pending_to_open_to_batch_exit(monkeypatch) -> None:
    definition = _strategies()["owner-ema13x20-long"]
    strategy = live_strategy(definition)
    strategy["apply"] = lambda _symbol, _timeframe: True
    bars = _bars("15m")
    signal_i, exit_i = 363, 376
    first = _live_frame(bars.iloc[:signal_i + 1].reset_index(drop=True))
    lab = _lab(strategy, first)
    monkeypatch.setattr(live_lab.NT, "setup", lambda *_args, **_kwargs: ({"key": "test"}, {}))

    states = []
    target_id = f"RELIANCE|15m|{definition.id}|{first['label'].iloc[signal_i]}"
    for end in range(signal_i + 1, exit_i + 2):
        lab._test_frame = _live_frame(bars.iloc[:end].reset_index(drop=True))
        lab.evaluate("RELIANCE", catch_up=False)
        alert = next(row for row in lab.alerts if row["id"] == target_id)
        if not states or alert["state"] != states[-1]:
            states.append(alert["state"])

    assert states == ["PENDING_ENTRY", "OPEN", "EMA_BREACH"]
    batch_frame = bars.iloc[:exit_i + 1].reset_index(drop=True)
    context = dsl.Context.from_frame(batch_frame, "15m", True)
    batch = evaluate_entry_exit(
        definition, context, _market(batch_frame, "15m"), (0, len(batch_frame)), 0.0, 0.0,
        definition.defaults(), exit_policy=exit_for(definition.doc["exit"], "RELIANCE", "15m", definition.id),
        open_end=True,
    )
    trade = next(row for row in batch.trades if int(row["signal_t"]) == signal_i)
    alert = next(row for row in lab.alerts if row["id"] == target_id)
    assert alert["entry"] == round(float(trade["entry_price"]), 2)
    assert alert["stop"] == round(float(trade["stop"]), 2)
    assert alert["target"] == (round(float(trade["target"]), 2) if trade["target"] is not None else None)
    assert alert["exit"] == pytest.approx(float(trade["exit_price"]))
    assert alert["exit_reason"] == trade["exit_reason"]


@pytest.mark.parametrize(
    ("kind", "timeframe", "signal_i", "policy_doc", "expected"),
    [
        ("atr", "1d", 20, {"max_hold_bars": 25, "stop_atr": 1.0, "target_atr": 2.0},
         (20, 21, 126.74248702, 22, 136.24887150, "TARGET")),
        ("swing", "1d", 20, {"max_hold_bars": 25,
                               "swing_stop": {"buffer": 0.002, "rr": 2.0, "lookback": 20}},
         (20, 21, 126.74248702, 44, 179.47626064, "TARGET")),
        ("pullback", "15m", 363, {"max_hold_bars": 25, "target_pct": 0.02, "overnight": True,
                                    "pullback_stop": {"fast": 13, "slow": 20, "buffer": 0.0,
                                                      "lookback": 400, "mode": "last_swing", "strength": 3}},
         (363, 364, 109.43829696, 397, 111.62706290, "TARGET")),
        ("regime", "15m", 363, {"max_hold_bars": 2000, "stop_pct": 0.03, "overnight": True,
                                  "ema_regime": {"anchor": 200, "trail": 20, "target": "live",
                                                 "breach_fill": "close"}},
         (363, 364, 109.43829696, 376, 109.54532901, "EMA_BREACH")),
    ],
)
def test_open_end_false_preserves_pre_change_simulation(
        kind: str, timeframe: str, signal_i: int, policy_doc: dict, expected: tuple) -> None:
    del kind
    market = _market(_bars(timeframe), timeframe)
    mask = np.zeros(len(market), dtype=bool)
    mask[signal_i] = True
    trades = simulate(market, mask, (0, len(market)), Exit.of(policy_doc), 0.0, 0.0, open_end=False)
    assert len(trades) == 1
    trade = trades[0]
    actual = (int(trade["signal_t"]), int(trade["entry_index"]), round(float(trade["entry_price"]), 8),
              int(trade["exit_index"]), round(float(trade["exit_price"]), 8), trade["exit_reason"])
    assert actual == expected

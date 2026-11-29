from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from stock_gplm.app import strategy_dsl as dsl
from stock_gplm.app.strategy_engine import Exit, _compact, evaluate_entry_exit, exit_for
from stock_gplm.app.strategy_library import StrategyDef, StrategyLibrary, normalize, validate
from stock_gplm.m54.backtest import LaneMarket
from tests.fixtures.gen_long import generate_with_manifest


ROOT = Path(__file__).resolve().parents[2]
REPRESENTATIVE = {
    "O2-020-ATR-T1": "1d",
    "O2-066": "1d",
    "O2-043-L-OPEN": "5m",
    "O2-043-S-OPEN": "5m",
    "RELIANCE-15m-ChopDropVolSurgeLowMfi-3d": "15m",
    "USR-RELIANCE-GAP-RECLAIM": "1d",
}
PRE_REFACTOR_BASELINE = {
    "O2-020-ATR-T1": (32, 4, "90c25c5bed2ad070d453"),
    "O2-066": (15, 14, "6865b8d4d575092aa3f7"),
    "O2-043-L-OPEN": (20, 11, "3315c381cb1ba1482e92"),
    "O2-043-S-OPEN": (20, 13, "7838ffd0710bf2a612b2"),
    "RELIANCE-15m-ChopDropVolSurgeLowMfi-3d": (0, 0, "4f53cda18c2baa0c0354"),
    "USR-RELIANCE-GAP-RECLAIM": (0, 0, "4f53cda18c2baa0c0354"),
}


def _bars(timeframe: str) -> pd.DataFrame:
    frame, _ = generate_with_manifest(seed=909, symbols=("RELIANCE",))
    frame = frame.copy()
    frame["volume"] *= 100
    if timeframe == "1d":
        grouped = frame.groupby("session", sort=True)
    else:
        minutes = int(timeframe.removesuffix("m"))
        frame["bucket"] = frame["minute"] // minutes
        grouped = frame.groupby(["session", "bucket"], sort=True)
    bars = grouped.agg(
        timestamp=("timestamp", "last"),
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
        minute=("minute", "last"),
    ).reset_index()
    bars["session"] = bars["timestamp"].dt.date.astype(str)
    bars["end_ns"] = bars["timestamp"].astype("int64")
    bars["minute_of_session"] = bars["minute"].astype(float)
    return bars


def _lane(timeframe: str) -> tuple[dsl.Context, LaneMarket]:
    bars = _bars(timeframe)
    intraday = timeframe.endswith("m")
    ctx = dsl.Context.from_frame(bars, timeframe, intraday)
    session_id = pd.factorize(bars["session"], sort=True)[0].astype(np.int64) + 1
    n = len(bars)
    market = LaneMarket(
        timeframe,
        bars["session"].to_numpy(),
        session_id,
        bars["end_ns"].to_numpy(dtype=np.int64),
        bars["open"].to_numpy(dtype=float),
        bars["high"].to_numpy(dtype=float),
        bars["low"].to_numpy(dtype=float),
        bars["close"].to_numpy(dtype=float),
        bars["volume"].to_numpy(dtype=float),
        np.full(n, 0.01),
        np.zeros(n, dtype=bool),
        np.zeros(n, dtype=bool),
        intraday,
        98_550.0 if intraday else 252.0,
    )
    return ctx, market


def _library() -> dict[str, StrategyDef]:
    library = StrategyLibrary(
        [ROOT / "config" / "strategies" / "library", ROOT / "config" / "strategies" / "examples"],
        ROOT / ".tmp" / "s09" / "unused-library",
    )
    loaded = library.load(record=False)
    assert not loaded.invalid
    return loaded.strategies


def _digest(trades: list[dict[str, object]]) -> str:
    rounded = [_compact(trade) for trade in trades]
    payload = json.dumps(rounded, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:20]


def test_representative_library_batch_matches_pre_refactor_baseline() -> None:
    strategies = _library()
    lanes = {timeframe: _lane(timeframe) for timeframe in set(REPRESENTATIVE.values())}
    actual: dict[str, tuple[int, int, str]] = {}
    for strategy_id, timeframe in REPRESENTATIVE.items():
        strategy = strategies[strategy_id]
        ctx, market = lanes[timeframe]
        params = strategy.defaults()
        policy = exit_for(strategy.doc["exit"], "RELIANCE", timeframe, strategy.id)
        evaluated = evaluate_entry_exit(strategy, ctx, market, (0, len(market)), 0.0001, 0.0002, params,
                                        exit_policy=policy)
        actual[strategy_id] = (int(evaluated.signals.sum()), len(evaluated.trades), _digest(evaluated.trades))

    assert actual == PRE_REFACTOR_BASELINE


def _strategy(strategy_id: str, exit_block: dict[str, object], *, direction: str = "long",
              entry: str = "close > 0") -> StrategyDef:
    doc = normalize({
        "id": strategy_id,
        "name": strategy_id,
        "origin": "USER_DEFINED",
        "direction": direction,
        "entry": entry,
        "exit": exit_block,
        "applicability": {"symbols": "*", "timeframes": ["1m"]},
    })
    entry_node, exit_node, needs = validate(doc)
    return StrategyDef(doc, "", "", entry_node, exit_node, needs=needs)


def test_one_evaluator_runs_every_supported_exit_family() -> None:
    ctx, market = _lane("1m")
    exits = {
        "atr": {"max_hold_bars": 12, "stop_atr": 1.0, "target_atr": 2.0, "trail_atr": 0.8},
        "swing": {"max_hold_bars": 20, "swing_stop": {"buffer": 0.002, "rr": 2.0, "lookback": 20}},
        "pullback": {"max_hold_bars": 20, "pullback_stop": {"fast": 13, "slow": 20, "lookback": 400}},
        "percent": {"max_hold_bars": 12, "stop_pct": 0.01, "target_pct": 0.02, "overnight": True},
        "ema_target": {"max_hold_bars": 12, "target_ema": 20, "overnight": True},
        "ema_regime": {"max_hold_bars": 20, "ema_regime": {"anchor": 50, "trail": 20}},
        "time": {"max_hold_bars": 3},
        "intraday_short": {"max_hold_bars": 200, "entry_cutoff": "14:45", "square_off": "15:15"},
    }
    directions = {"ema_target": "short", "intraday_short": "short"}
    counts = {}
    for name, exit_block in exits.items():
        strategy = _strategy(name, exit_block, direction=directions.get(name, "long"))
        result = evaluate_entry_exit(strategy, ctx, market, (0, len(market)), 0.0001, 0.0002)
        counts[name] = len(result.trades)
    assert all(count > 0 for count in counts.values()), counts

    short = _strategy("short-session", exits["intraday_short"], direction="short")
    trades = evaluate_entry_exit(short, ctx, market, (0, len(market)), 0.0, 0.0).trades
    assert all(int((market.end_ns[trade["t"]] // 60_000_000_000 + 330) % 1440) <= 14 * 60 + 45
               for trade in trades)
    assert any(trade["exit_reason"] == "SESSION_CLOSE" for trade in trades)


def test_owner_far_cross_uses_limit_fill_without_changing_the_signal_mask() -> None:
    strategy = _library()["owner-ema13x20-long"]
    ctx, market = _lane("1m")
    expected_signals = dsl.signal(strategy.entry_node, ctx, strategy.defaults())
    result = evaluate_entry_exit(strategy, ctx, market, (0, len(market)), 0.0, 0.0,
                                 exit_policy=Exit(5, None, None, None))
    np.testing.assert_array_equal(result.signals, expected_signals)
    limit_fills = [trade for trade in result.trades
                   if not np.isclose(trade["entry_price"], market.open[trade["entry_index"]])]
    assert limit_fills
    for trade in limit_fills:
        expected = min(float(market.open[trade["entry_index"]]),
                       float(dsl.ema(ctx.close, 13)[trade["entry_index"] - 1]))
        assert trade["entry_price"] == expected

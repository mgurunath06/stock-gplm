from __future__ import annotations

import numpy as np
import pandas as pd

from stock_gplm.app import strategy_dsl as dsl
from stock_gplm.app.strategy_engine import Exit, owner_pullback_fill, pullback_level, simulate
from stock_gplm.m54.backtest import LaneMarket
from tests.fixtures.gen_long import generate_with_manifest


def _one_symbol(seed: int = 606) -> tuple[pd.DataFrame, dict[str, object]]:
    frame, planted = generate_with_manifest(seed=seed, symbols=("RELIANCE",))
    return frame.reset_index(drop=True), planted


def _event(planted: dict[str, object], kind: str, **details: object) -> dict[str, object]:
    matches = [
        event
        for event in planted["events"]
        if event["kind"] == kind
        and event["symbol"] == "RELIANCE"
        and all(event.get(key) == value for key, value in details.items())
    ]
    assert len(matches) == 1
    return matches[0]


def _index(frame: pd.DataFrame, event: dict[str, object]) -> int:
    matches = np.flatnonzero(frame["timestamp"].eq(pd.Timestamp(event["timestamp"])))
    assert len(matches) == 1
    return int(matches[0])


def _context(frame: pd.DataFrame) -> dsl.Context:
    data = frame.assign(
        session=frame["timestamp"].dt.date.astype(str),
        end_ns=np.arange(len(frame), dtype=np.int64),
        minute_of_session=frame["minute"].to_numpy(dtype=float),
    )
    return dsl.Context.from_frame(data, "1m", intraday=True)


def _ema(frame: pd.DataFrame, period: int) -> np.ndarray:
    ctx = _context(frame)
    return np.asarray(dsl.evaluate(dsl.compile_text(f"ema(close, {period})"), ctx), dtype=float)


def _market(frame: pd.DataFrame) -> LaneMarket:
    n = len(frame)
    return LaneMarket(
        "1m",
        frame["timestamp"].dt.date.astype(str).to_numpy(),
        frame["session"].to_numpy(dtype=np.int64),
        np.arange(n, dtype=np.int64),
        frame["open"].to_numpy(dtype=float),
        frame["high"].to_numpy(dtype=float),
        frame["low"].to_numpy(dtype=float),
        frame["close"].to_numpy(dtype=float),
        frame["volume"].to_numpy(dtype=float),
        np.full(n, 0.01),
        np.zeros(n, dtype=bool),
        np.zeros(n, dtype=bool),
        False,
        98_550.0,
    )


def _reference_pullback(
    frame: pd.DataFrame, fast: np.ndarray, slow: np.ndarray, t: int, short: bool, entry: float
) -> tuple[float, int] | None:
    lo = max(0, t - 400)
    in_pullback = (lambda i: fast[i] > slow[i]) if short else (lambda i: fast[i] < slow[i])
    k = t
    while k >= lo and not in_pullback(k):
        k -= 1
    if k < lo:
        return None
    start = k
    while start - 1 >= lo and in_pullback(start - 1):
        start -= 1
    values = frame["high"].to_numpy(dtype=float) if short else frame["low"].to_numpy(dtype=float)
    for i in range(t - 3, start - 1, -1):
        value = float(values[i])
        window = values[i - 3 : i + 4]
        pivot = value >= window.max() if short else value <= window.min()
        protective = value > entry if short else value < entry
        if pivot and protective:
            return value, i
    segment = values[start : t + 1]
    offset = int(np.argmax(segment) if short else np.argmin(segment))
    return float(segment[offset]), start + offset


def test_owner_entries_near_open_and_far_limit_fill_are_causal() -> None:
    frame, planted = _one_symbol()
    far = _index(frame, _event(planted, "ema13_ema20_cross", proximity="far"))

    ema13, ema20 = _ema(frame, 13), _ema(frame, 20)
    cross_up = (ema13 > ema20) & (np.roll(ema13, 1) <= np.roll(ema20, 1))
    cross_up[0] = False
    distance = np.abs(frame["close"].to_numpy(dtype=float) - ema13) / ema13
    near = int(np.flatnonzero(cross_up & (distance <= 0.003))[0])

    near_fill = owner_pullback_fill(_market(frame), near)
    assert near_fill == (near + 1, float(frame.loc[near + 1, "open"]))

    # Keep the planted far cross, then make a deterministic first touch within
    # the owner's 400-bar wait without changing closes (and therefore EMAs).
    controlled = frame.copy()
    ema13 = _ema(controlled, 13)
    touch = far + 2
    first_level = float(ema13[far])
    assert controlled.loc[far + 1, "close"] > first_level
    controlled.loc[far + 1, "open"] = max(float(controlled.loc[far + 1, "open"]), first_level * 1.002)
    controlled.loc[far + 1, "low"] = (min(
        float(controlled.loc[far + 1, "open"]), float(controlled.loc[far + 1, "close"])
    ) + first_level) / 2
    controlled.loc[far + 1, "high"] = max(
        float(controlled.loc[far + 1, "high"]), float(controlled.loc[far + 1, "open"])
    )
    level = float(ema13[touch - 1])
    controlled.loc[touch, "open"] = level * 1.002
    controlled.loc[touch, "low"] = level * 0.999
    controlled.loc[touch, "high"] = max(float(controlled.loc[touch, "high"]), float(controlled.loc[touch, "open"]))

    far_fill = owner_pullback_fill(_market(controlled), far)
    assert far_fill == (touch, min(float(controlled.loc[touch, "open"]), level))
    assert far_fill[1] != float(controlled.loc[far + 1, "open"])

    signal = np.zeros(len(controlled), dtype=bool)
    signal[far] = True
    trades = simulate(
        _market(controlled), signal, (0, len(controlled)), Exit(1, None, None, None), 0.0, 0.0,
        fills={far: far_fill},
    )
    assert len(trades) == 1
    assert trades[0]["t"] == touch - 1
    assert trades[0]["signal_t"] == far
    assert trades[0]["entry_index"] == touch
    assert trades[0]["entry_price"] == far_fill[1]

    changed = controlled.copy()
    changed.loc[touch + 1 :, ["open", "high", "low", "close"]] *= 7.0
    assert owner_pullback_fill(_market(changed), far) == far_fill


def test_far_fill_cancels_only_after_a_completed_candle_undoes_cross() -> None:
    frame, planted = _one_symbol()
    far = _index(frame, _event(planted, "ema13_ema20_cross", proximity="far"))
    changed = frame.copy()

    # Isolate cancellation from touch: force completed closes to undo the cross,
    # while deliberately keeping the test candle lows above every pending limit.
    changed.loc[far + 1 : far + 20, "close"] = 0.01
    changed.loc[far + 1 : far + 20, "open"] = 1_000_000.0
    changed.loc[far + 1 : far + 20, "low"] = 1_000_000.0
    changed.loc[far + 1 : far + 20, "high"] = 1_000_001.0
    ema13, ema20 = _ema(changed, 13), _ema(changed, 20)
    undo = next(i for i in range(far + 1, far + 20) if ema13[i] <= ema20[i])
    assert undo > far
    assert owner_pullback_fill(_market(changed), far) is None


def test_simulate_without_fills_matches_plain_exit_reference() -> None:
    frame, _ = _one_symbol()
    market = _market(frame)
    same_session = (
        (market.session_id[:-2] == market.session_id[1:-1])
        & (market.session_id[1:-1] == market.session_id[2:])
        & market.entry_ok[:-2]
    )
    t = int(np.flatnonzero(same_session)[0])
    signal = np.zeros(len(market), dtype=bool)
    signal[t] = True

    entry_index, exit_index = t + 1, t + 2
    entry = float(market.open[entry_index])
    exit_price = float(market.open[exit_index])
    gross = exit_price / entry - 1
    reference = [{
        "t": t,
        "exit_index": exit_index,
        "session_id": int(market.session_id[t]),
        "entry_price": entry,
        "entry_index": entry_index,
        "exit_price": exit_price,
        "gross_return": gross,
        "net_return": gross,
        "bars_held": 2,
        "exit_reason": "TIME",
        "mfe": float(market.high[entry_index:exit_index + 1].max()) / entry - 1,
        "mae": float(market.low[entry_index:exit_index + 1].min()) / entry - 1,
        "signal_t": t,
        # S10: every trade also carries its entry stop/target levels (infinite levels as None).
        "stop": None,
        "target": None,
        "levels_reference": False,
    }]

    assert simulate(market, signal, (0, len(market)), Exit(1, None, None, None), 0.0, 0.0) == reference


def test_owner_stop_matches_last_run_last_swing_for_long_and_short() -> None:
    frame, planted = _one_symbol()
    ema13, ema20 = _ema(frame, 13), _ema(frame, 20)
    near = _index(frame, _event(planted, "ema13_ema20_cross", proximity="near"))

    cross_down = (ema13 < ema20) & (np.roll(ema13, 1) >= np.roll(ema20, 1))
    cross_down[0] = False
    candidates = np.flatnonzero(cross_down)
    short_t = next(
        int(t) for t in candidates
        if t + 1 < len(frame)
        and _reference_pullback(frame, ema13, ema20, int(t), True, float(frame.loc[t + 1, "open"])) is not None
    )

    for t, short in ((near, False), (short_t, True)):
        entry = float(frame.loc[t + 1, "open"])
        expected = _reference_pullback(frame, ema13, ema20, t, short, entry)
        actual = pullback_level(
            frame["low"].to_numpy(dtype=float), frame["high"].to_numpy(dtype=float),
            ema13, ema20, t, short, 400, mode="last_swing", strength=3, entry=entry,
        )
        assert actual == expected


def test_both_owner_cross_entries_use_the_same_near_far_signal_rule() -> None:
    frame, _ = _one_symbol()
    ctx = _context(frame)
    ema13 = _ema(frame, 13)
    for slow in (20, 200):
        ema_slow = _ema(frame, slow)
        crosses = (ema13 > ema_slow) & (np.roll(ema13, 1) <= np.roll(ema_slow, 1))
        crosses[0] = False
        near = crosses & (np.abs(frame["close"].to_numpy(dtype=float) - ema13) / ema13 <= 0.003)
        entries = dsl.signal(f"ema_pullback_entry(13, {slow}, 0.003, 400, 'long', 20)", ctx)
        assert crosses.any()
        np.testing.assert_array_equal(entries[crosses & near], np.ones(np.count_nonzero(crosses & near), dtype=bool))

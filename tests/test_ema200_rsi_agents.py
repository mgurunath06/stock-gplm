from __future__ import annotations

import numpy as np
import pandas as pd

from stock_gplm.app import strategy_dsl as dsl
from stock_gplm.app.ema200_rsi_agents import (
    AttributionAgent,
    Candidate,
    CriticAgent,
    IdentificationAgent,
    OwnerAdvocateAgent,
    entry_expression,
    window_summary,
)


def candidate(**overrides) -> Candidate:
    values = {"mode": "live", "rsi_period": 3, "pivot_strength": 1,
              "price_tolerance": .001, "rsi_delta": 2.0, "touch_tolerance": .001,
              "reclaim": True, "ema_slope_bars": 5, "confirmation": "rsi_rising",
              "stop_atr": 1.0, "target_atr": 2.0, "max_hold_bars": 12}
    return Candidate(**{**values, **overrides})


def context(low: list[float], close: list[float]) -> dsl.Context:
    n = len(low)
    frame = pd.DataFrame({"session": pd.date_range("2020-01-01", periods=n).strftime("%Y-%m-%d"),
        "open": close, "high": np.asarray(close) + 1, "low": low, "close": close,
        "volume": np.full(n, 10000.0), "end_ns": np.arange(n, dtype=np.int64) * 86_400 * 10**9})
    return dsl.Context.from_frame(frame, "1d", False)


def test_swing_value_is_released_only_when_price_pivot_is_confirmed() -> None:
    ctx = context([5, 4, 5, 3.8, 5], [10, 20, 30, 40, 50])
    latest = dsl.evaluate(dsl.parse("swing_low_value(close, 1, 1)"), ctx)
    prior = dsl.evaluate(dsl.parse("swing_low_value(close, 1, 2)"), ctx)
    assert np.isnan(latest[:2]).all()
    assert latest[2] == 20 and latest[4] == 40
    assert np.isnan(prior[:4]).all() and prior[4] == 20
    cut = context([5, 4, 5], [10, 20, 30])
    assert np.allclose(latest[:3], dsl.evaluate(dsl.parse("swing_low_value(close, 1, 1)"), cut), equal_nan=True)


def test_entry_modes_are_explicit_and_next_open_safe() -> None:
    live = entry_expression(candidate(), "15m", {"turnover": 0, "min_price": 0})
    confirmed = entry_expression(candidate(mode="confirmed", confirmation="green_close"), "15m",
                                 {"turnover": 0, "min_price": 0})
    assert "swing_low_value(rsi(close, 3), 1, 1)" in live and "rsi(close, 3) > rsi(close, 3)[1]" in live
    assert "swing_low_age(1, 1) == 1" in confirmed and "pivot_confirmed" not in confirmed
    assert candidate(mode="confirmed", confirmation="green_close").confirmation == "pivot_confirmed"


def test_identifier_deduplicates_irrelevant_confirmed_confirmation() -> None:
    base = candidate()
    grid = {k: [v] for k, v in vars(base).items()}
    grid["mode"] = ["confirmed"]
    grid["confirmation"] = ["rsi_rising", "green_close", "break_previous_high"]
    rows = IdentificationAgent(grid, 10).seed()
    assert len(rows) == 1 and rows[0].confirmation == "pivot_confirmed"


def test_adjusted_lcb_and_critic_reject_concentration() -> None:
    days = np.array([np.datetime64(f"2026-0{m}-01", "D").astype(int) for m in range(1, 7)] * 10)
    raw = {"day": days, "net": np.full(60, .01, np.float32), "stock": np.zeros(60, np.int32)}
    result = window_summary(raw, int(days.min()), int(days.max()) + 1, 100, .05)
    gates = {"min_train_trades": 1, "min_validation_trades": 1, "min_test_trades": 1,
             "min_stocks": 2, "min_profit_factor": 1, "min_lcb": 0,
             "min_positive_months": .5, "max_stock_share": .5, "alpha": .05}
    assert result["lcb"] > 0
    assert "too few stocks" in CriticAgent(gates).review(result, result)
    assert "one-stock concentration" in CriticAgent(gates).review(result, result)


def test_attribution_and_owner_advocate_demand_improvement() -> None:
    rows = []
    for i, (period, score, rejected) in enumerate([(3, .01, []), (14, -.02, ["LCB"])]):
        c = candidate(rsi_period=period)
        rows.append({"candidate": vars(c), "score": score, "critic_rejections": rejected})
    attribution = AttributionAgent().explain(rows)
    note = OwnerAdvocateAgent().challenge(rows, attribution, 2)
    assert attribution["parameter_effects"]["rsi_period"]["spread"] > 0
    assert note["voice"] == "OWNER_ADVOCATE" and note["critic_passing_candidates"] == 1
    assert set(note["selected_parent_ids"]) == {candidate(rsi_period=3).id, candidate(rsi_period=14).id}

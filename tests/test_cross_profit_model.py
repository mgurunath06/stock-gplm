"""Small deterministic checks for hierarchy, causal masks, and frozen decisions."""
from __future__ import annotations

import numpy as np

from stock_gplm.app.cross_profit_model import (
    ConstantEstimator,
    Hierarchy,
    PlanModel,
    Pool,
    decision_rows,
    known_plan_mask,
    metrics,
)


def fixture() -> Pool:
    n = 6
    return Pool(F=np.arange(n * 2, dtype=np.float32).reshape(n, 2), fnames=["a", "b"],
        sym=np.array(["A", "A", "A", "B", "B", "C"]),
        sector=np.array(["S1", "S1", "S1", "S1", "S1", "S2"]),
        tf=np.array([15, 15, 30, 15, 15, 15]), dec_ns=np.arange(100, 700, 100, dtype=np.int64),
        times=np.array([f"2026-01-01 0{x}:00" for x in range(n)]), t=np.arange(n),
        R=np.array([[1.0], [-1.0], [.5], [.2], [-.1], [.3]], np.float32),
        filled=np.ones((n, 1), np.int8), close_ns=np.arange(150, 750, 100, dtype=np.int64)[:, None],
        open_end=np.zeros((n, 1), np.int8), plans=["NEXT_OPEN|SWING|T2R"],
        move_mfe_atr=np.ones(n), move_mae_atr=-np.ones(n), details=[])


def test_known_plan_mask_applies_per_timeframe_embargo_and_closed_label():
    pool = fixture()
    pool.close_ns[1, 0] = 999
    # One nanosecond minute keeps this synthetic fixture compact.
    from stock_gplm.app import cross_profit_model as module
    old = module.NS_MINUTE
    module.NS_MINUTE = 1
    try:
        got = known_plan_mask(pool, 0, 500, 10)
    finally:
        module.NS_MINUTE = old
    assert got.tolist() == [True, False, False, False, False, False]


def test_hierarchy_falls_back_in_declared_order():
    pool = fixture()
    hierarchy = Hierarchy({"STOCK_TIMEFRAME": 2, "SECTOR_TIMEFRAME": 3, "STOCK_NEAR_TIMEFRAME": 2}, 1)
    hierarchy.fit(pool, np.array([True, True, True, True, False, False]), pool.R[:, 0])
    _, sources, counts = hierarchy.rows(pool, np.array([0, 2, 5]))
    assert sources == ["STOCK_TIMEFRAME", "STOCK_NEAR_TIMEFRAME", "POOLED_MARKET"]
    assert counts.tolist() == [2, 3, 4]


def test_one_frozen_trade_or_skip_per_cross():
    pool = fixture()
    hierarchy = Hierarchy({"STOCK_TIMEFRAME": 1, "SECTOR_TIMEFRAME": 1, "STOCK_NEAR_TIMEFRAME": 1}, 1)
    hierarchy.fit(pool, np.ones(pool.n, bool), pool.R[:, 0])
    model = PlanModel(ConstantEstimator(.2), ConstantEstimator(.7), hierarchy, np.array([], int),
                      0, -.1, .2, .05, .52, 6)
    cfg = {"require_positive_lower_bound": False, "confidence_high_n": 10, "confidence_medium_n": 2}
    decisions, outcomes = decision_rows(pool, np.array([0, 1]), [model], cfg, 0)
    assert [x["action"] for x in decisions] == ["TRADE", "TRADE"]
    assert len(decisions) == 2 and len(outcomes) == 2
    model.min_probability = .8
    decisions, _ = decision_rows(pool, np.array([0]), [model], cfg, 0)
    assert decisions[0]["action"] == "SKIP"


def test_baseline_metrics_use_baseline_outcomes_for_every_cross():
    rows = [
        {"action": "SKIP", "symbol": "A", "sector": "S1", "baseline_status": "FILLED",
         "baseline_filled": 1, "baseline_net_r": 1.0, "realized_net_r": None},
        {"action": "TRADE", "symbol": "B", "sector": "S2", "baseline_status": "FILLED",
         "baseline_filled": 1, "baseline_net_r": -0.5, "realized_net_r": 2.0},
    ]
    result = metrics(rows, prefix="baseline_")
    assert result["net_r"] == 0.5
    assert result["filled"] == 2
    assert result["max_stock_abs_r_share"] == 2 / 3

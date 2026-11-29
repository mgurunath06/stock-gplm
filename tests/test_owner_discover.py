"""Small deterministic checks for causal labels, bounded search, and walk-forward eligibility."""
from types import SimpleNamespace

import numpy as np

from stock_gplm.app.owner_discover import (Search, WalkForward, aggregate, bucket, known_training_masks,
                                            move_labels, rule_mask)
from stock_gplm.app.owner_plans import Bars


TF = 15 * 60 * 10 ** 9


def bars(o, h, lo, c, atr=1.0):
    n = len(c)
    a = lambda x: np.asarray(x, float)  # noqa: E731
    return Bars(a(o), a(h), a(lo), a(c), np.ones(n), np.ones(n), np.ones(n), np.ones(n),
                np.full(n, atr), np.zeros(n, np.int64), np.arange(1, n + 1, dtype=np.int64) * TF,
                [f"t{i}" for i in range(n)], 0.0, 0.0, TF)


def test_move_label_uses_next_open_and_adverse_first_on_same_candle():
    B = bars([100, 101, 100, 100], [100, 102.2, 104.5, 101], [100, 99.5, 100, 99], [100, 101, 103, 100])
    cfg = {"fav_atr": 1.0, "adv_atr": 1.0, "small_atr": 1.0, "big_atr": 3.0}
    mv = move_labels(B, 0, 2, cfg)
    assert mv is not None
    assert mv["mfe_atr"] == 3.5  # measured from executable next open 101, not cross close 100
    assert mv["fav_first"] == 0.0  # candle 1 touches both; conservative adverse-first
    assert bucket(mv, cfg) == 0


def test_outcomes_enter_training_only_after_their_own_close_or_known_time():
    D = SimpleNamespace(
        horizons=[2], dec_ns=np.array([10, 20, 30]), known_ns=np.array([[35], [45], [-1]]),
        bucket=np.array([2, 1, -1]), close_ns=np.array([[36, 50], [42, 60], [-1, -1]]),
        open_end=np.zeros((3, 2), np.int8), R=np.ones((3, 2)),
    )
    cfg = {"move": {"primary": 2}}
    move, trade = known_training_masks(D, 40, cfg)
    assert move.tolist() == [True, False, False]
    assert trade.tolist() == [[True, False], [False, False], [False, False]]


def test_beam_search_learns_thresholds_and_plan_from_training_rows_only():
    n = 120
    F = np.column_stack([np.arange(n, dtype=float), np.tile([0.0, 1.0], n // 2)])
    y = (F[:, 0] >= 80).astype(float)
    R = np.column_stack([np.full(n, -0.2), np.where(F[:, 0] >= 80, 1.0, -0.5)])
    cfg = {"quantiles": [.25, .5, .75], "max_depth": 2, "top_singles": 10, "top_pairs": 10,
           "keep": 4, "min_support_move": 20, "min_support_trade": 20, "max_frac": .8, "z_select": .5}
    search = Search(cfg)
    moves, tried_m = search.beam(F, {1}, "move", y=y, w=np.ones(n))
    trades, tried_t = search.beam(F, {1}, "trade", R=R, w=np.ones(n))
    assert tried_m > 0 and tried_t > 0
    assert moves[0]["conds"][0][0] == 0 and moves[0]["conds"][0][1] == ">="
    assert trades[0]["plan"] == 1
    assert rule_mask(F, tuple(tuple(c) for c in trades[0]["conds"])).sum() >= 20


def test_monthly_walk_forward_scores_frozen_rules_without_duplicate_structures():
    per, months = 24, [f"2026-{m:02d}" for m in range(1, 7)]
    n = per * len(months)
    x = np.tile(np.arange(per, dtype=float), len(months))
    dec = np.arange(n, dtype=np.int64) * 10 + 10
    big = x >= 12
    D = SimpleNamespace(
        n=n, fnames=["signal"], F=x[:, None], bool_feats=set(), plans=["NEXT_OPEN|SWING|T2R"], horizons=[2],
        mv_names=["mfe_atr"], month=np.repeat(months, per),
        times=np.array([f"{m}-01 09:15" for m in months for _ in range(per)]), dec_ns=dec,
        known_ns=(dec + 2)[:, None], close_ns=(dec + 3)[:, None], open_end=np.zeros((n, 1), np.int8),
        R=np.where(big, 1.0, -0.4)[:, None], filled=np.ones((n, 1), np.int8),
        bucket=np.where(big, 2, 0).astype(np.int8), MV=np.zeros((n, 1, 1)),
        sym=np.array(["RELIANCE"] * n), t=np.arange(n), details={},
    )
    cfg = {
        "move": {"primary": 2},
        "search": {"quantiles": [.25, .5, .75], "max_depth": 1, "top_singles": 5, "top_pairs": 5,
                   "keep": 5, "min_support_move": 10, "min_support_trade": 10, "max_frac": .8,
                   "z_select": .5, "recency_decay_sessions": 100, "recency_power": 2},
        "walk_forward": {"min_train_months": 2},
        "survival": {"seed": 7, "random_draws": 10, "min_windows": 2, "min_oos_trades": 10,
                     "alpha": .05, "min_positive_window_share": .5},
    }
    records, windows = WalkForward(D, cfg).run()
    assert len(windows) == 4 and records
    assert len({(r["month"], r["signature"]) for r in records}) == len(records)
    rules = aggregate(records, D, cfg)
    assert any(r["kind"] == "trade" and r["mean"] > 0 for r in rules)

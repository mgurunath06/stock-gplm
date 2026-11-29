"""Bounded parser and calibration tests; no model/API calls or real-data runs."""
from __future__ import annotations

import numpy as np

from stock_gplm.app.cross_profit_model import calibrate_decision
from stock_gplm.app.ema_profit_agent import parse_reply


def test_llm_proposal_is_restricted_to_known_features_and_plans():
    text = '{"experiments":[{"name":"quality","features":["a","b","c","d","e","unknown"],"plans":["P","BAD"],"tree":{"n_estimators":9999,"learning_rate":9,"max_leaves":999,"l2":99}}]}'
    rows = parse_reply(text, {"a", "b", "c", "d", "e"}, {"P"}, 2)
    assert rows[0]["feature_names"] == ["a", "b", "c", "d", "e"]
    assert rows[0]["plans"] == ["P"]
    assert rows[0]["tree"]["n_estimators"] == 600
    assert rows[0]["tree"]["max_leaves"] == 63


def test_training_tail_calibration_selects_only_positive_supported_cell():
    expected = np.arange(100, dtype=float) / 100
    probability = expected.copy()
    actual = np.where(expected >= .7, .4, -.2)
    cfg = {"min_expected_r": .05, "min_positive_probability": .5,
           "calibrate_decision_thresholds": True, "expected_r_quantiles": [.5, .7, .8],
           "probability_quantiles": [.5, .7, .8], "min_calibration_decisions": 20,
           "min_calibration_profit_factor": 1.05, "calibration_lcb_z": 1.0}
    er, pp, evidence = calibrate_decision(expected, probability, actual, cfg)
    selected = actual[(expected >= er) & (probability >= pp)]
    assert len(selected) >= 20 and np.all(selected > 0)
    assert evidence["status"] == "SELECTED" and evidence["actual_mean_r"] > 0

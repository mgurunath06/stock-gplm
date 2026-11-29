from pathlib import Path

import pytest

from stock_gplm.app.drift import (
    alerts_muted,
    approve_recovery,
    bootstrap_lower_threshold,
    evaluate_drift,
)
from stock_gplm.app.eventlog import EventLog


STRATEGY = "synthetic-drift"
VERSION = "1"
BACKTEST = [-0.2, 0.0, 0.3, 0.6, 0.8, 1.0]
SEED = 2718
RESAMPLES = 400


def _log(name: str) -> EventLog:
    import tempfile

    # a fresh private folder per database: tests must not share a fixed path in the repo
    path = Path(tempfile.mkdtemp(prefix="gplm-s27-")) / f"{name}.sqlite"
    return EventLog(path)


def _outcome(log: EventLog, index: int, net_r: float) -> None:
    log.append_outcome(
        f"paper-{index}",
        {
            "strategy_id": STRATEGY,
            "strategy_version": VERSION,
            "strategy_state": "Active",
            "signal_key": f"signal-{index}",
            "r_multiple": net_r,
        },
    )


def _evaluate(log: EventLog):
    return evaluate_drift(
        log, STRATEGY, VERSION, BACKTEST, resamples=RESAMPLES, seed=SEED
    )


def test_no_decision_at_19_then_first_below_mutes_but_does_not_pause_lifecycle() -> None:
    with _log("minimum") as log:
        for index in range(19):
            _outcome(log, index, -10.0)
        result = _evaluate(log)
        assert result.lower_threshold is None
        assert not alerts_muted(log, STRATEGY, VERSION)

        _outcome(log, 19, -10.0)
        result = _evaluate(log)
        assert result.event == "muted"
        assert alerts_muted(log, STRATEGY, VERSION)

        outcomes = [event for event in log.tail(0) if event.kind == "outcome"]
        assert len(outcomes) == 20
        assert all(event.payload["payload"]["strategy_state"] == "Active" for event in outcomes)


def test_just_below_threshold_mutes_and_just_above_does_not() -> None:
    threshold = bootstrap_lower_threshold(BACKTEST, 20, resamples=RESAMPLES, seed=SEED)
    with _log("below") as below:
        for index in range(20):
            _outcome(below, index, threshold - 1e-9)
        assert _evaluate(below).event == "muted"

    with _log("above") as above:
        for index in range(20):
            _outcome(above, index, threshold + 1e-9)
        assert _evaluate(above).event is None
        assert not alerts_muted(above, STRATEGY, VERSION)


def test_20_good_trades_propose_recovery_but_owner_must_clear() -> None:
    with _log("recovery") as log:
        for index in range(20):
            _outcome(log, index, -10.0)
        assert _evaluate(log).event == "muted"

        for offset in range(19):
            _outcome(log, 20 + offset, 300.0)
            assert _evaluate(log).event != "recovery_proposed"
        assert alerts_muted(log, STRATEGY, VERSION)

        _outcome(log, 39, 300.0)
        assert _evaluate(log).event == "recovery_proposed"
        assert alerts_muted(log, STRATEGY, VERSION)
        with pytest.raises(PermissionError):
            approve_recovery(
                log, STRATEGY, VERSION, actor="api", reason="looks recovered"
            )
        assert approve_recovery(
            log, STRATEGY, VERSION, actor="owner", reason="reviewed paper outcomes"
        )
        assert not alerts_muted(log, STRATEGY, VERSION)


def test_fixed_seed_is_deterministic() -> None:
    first = bootstrap_lower_threshold(BACKTEST, 30, resamples=RESAMPLES, seed=SEED)
    second = bootstrap_lower_threshold(BACKTEST, 30, resamples=RESAMPLES, seed=SEED)
    assert first == second

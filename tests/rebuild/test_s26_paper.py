from __future__ import annotations

from stock_gplm.app.eventlog import Bar, EventLog
from stock_gplm.app.paper import run_paper_tracker, track_paper_trade


def alert(**updates):
    item = {
        "key": "owner|1|RELIANCE|1m|2026-11-27T09:15:00",
        "strategy": "owner",
        "version": "1",
        "strategy_state": "Active",
        "symbol": "RELIANCE",
        "timeframe": "1m",
        "bar_time": "2026-11-27T09:15:00",
        "direction": "long",
        "stop": 98.0,
        "target": 105.0,
    }
    item.update(updates)
    return item


def bar(minute, open_, high, low, close, **updates):
    item = {"minute_start": f"2026-11-27T{minute}:00", "open": open_, "high": high, "low": low, "close": close}
    item.update(updates)
    return item


def test_next_minute_open_fill_has_configured_slippage_and_costs():
    outcome = track_paper_trade(
        alert(),
        [bar("09:15", 90, 110, 80, 100), bar("09:16", 100, 106, 99, 105)],
        costs={"delivery": {"slippage_bps": 5, "commission_bps": 2}},
    )
    assert outcome is not None
    assert outcome["entry_time"] == "2026-11-27T09:16:00"
    assert outcome["entry_price"] == 100.05
    assert outcome["exit_reason"] == "TARGET"
    assert outcome["net_return_pct"] < outcome["gross_return_pct"]


def test_gapped_stop_fills_at_bar_open():
    outcome = track_paper_trade(
        alert(), [bar("09:16", 100, 101, 99, 100), bar("09:17", 95, 97, 94, 96)],
        costs={"slippage_bps": 0},
    )
    assert outcome is not None
    assert outcome["exit_reason"] == "STOP_GAP"
    assert outcome["exit_price"] == 95.0


def test_target_hit_and_trailing_stop_moves_then_exits():
    target = track_paper_trade(
        alert(target=103), [bar("09:16", 100, 104, 99, 103)], costs={"slippage_bps": 0}
    )
    trailing = track_paper_trade(
        alert(stop=None, target=None, trailing_stop_pct=0.02),
        [bar("09:16", 100, 101, 100, 101), bar("09:17", 102, 110, 105, 108), bar("09:18", 108, 109, 107, 107)],
        costs={"slippage_bps": 0},
    )
    assert target is not None and target["exit_reason"] == "TARGET"
    assert trailing is not None and trailing["exit_reason"] == "TRAILING_STOP"
    assert trailing["exit_price"] == 107.8


def test_intraday_square_off_uses_configured_minute_close():
    outcome = track_paper_trade(
        alert(stop=None, target=None, intraday=True, square_off="15:15"),
        [bar("09:16", 100, 101, 99, 100), bar("15:14", 102, 103, 101, 102), bar("15:15", 102, 104, 101, 103)],
        costs={"slippage_bps": 0},
    )
    assert outcome is not None
    assert outcome["exit_reason"] == "SQUARE_OFF"
    assert outcome["exit_time"] == "2026-11-27T15:15:00"
    assert outcome["exit_price"] == 103.0


def test_runner_is_idempotent_and_tracks_shadow(tmp_path):
    path = tmp_path / "events.sqlite3"
    with EventLog(path) as log:
        shadow = alert(strategy_state="Shadow", target=103)
        log.append_alert(shadow["key"], shadow)
        for minute, values in [("09:16", (100, 101, 99, 100)), ("09:17", (100, 104, 99, 103))]:
            log.append_bar(Bar("RELIANCE", f"2026-11-27T{minute}:00", *values, 10, "test", "now"))
        assert run_paper_tracker(log, costs={"slippage_bps": 0}) == 1
        assert run_paper_tracker(log, costs={"slippage_bps": 0}) == 0
        outcomes = [event for event in log.tail(0) if event.kind == "outcome"]
    assert len(outcomes) == 1
    assert outcomes[0].payload["payload"]["strategy_state"] == "Shadow"

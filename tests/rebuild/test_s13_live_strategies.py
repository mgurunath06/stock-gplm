from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from stock_gplm.app import live_lab
from stock_gplm.app.live_lab import Lab, live_strategy, strategy_transition_response
from stock_gplm.app.strategy_library import StrategyLibrary


IST = ZoneInfo("Asia/Kolkata")


def _write_strategy(root: Path, sid: str = "alpha") -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{sid}.json").write_text(json.dumps({
        "id": sid,
        "name": "Alpha",
        "origin": "USER_DEFINED",
        "direction": "long",
        "entry": "close > open",
        "exit": {"max_hold_bars": 10},
        "applicability": {"symbols": "*", "timeframes": ["5m"]},
    }), encoding="utf-8")


def _promote_shadow(library: StrategyLibrary, sid: str = "alpha") -> None:
    for state in ("Backtested", "Shadow"):
        library.transition(sid, state, effective_from_bar="2026-11-29T09:15",
                           actor="owner", reason=f"promote to {state}")


def test_mid_session_change_is_audited_and_applies_from_next_candle(tmp_path: Path) -> None:
    root, home = tmp_path / "library", tmp_path / "strategy-home"
    _write_strategy(root)
    library = StrategyLibrary([root], home)
    _promote_shadow(library)
    lab = Lab("2026-11-29", tmp_path / "live", 90, [root], strategy_home=home)

    status, response = strategy_transition_response(
        lab, "alpha", {"to_state": "Active", "reason": "owner approved shadow evidence"},
        datetime(2026, 11, 29, 10, 2, 30, tzinfo=IST),
    )

    assert status == 200
    assert response["transition"] == {
        "strategy_id": "alpha", "from_state": "Shadow", "to_state": "Active", "version": 1,
        "effective_from_bar": "2026-11-29T10:03", "actor": "owner",
        "reason": "owner approved shadow evidence",
    }
    assert lab.strats[0]["state"] == "Shadow"
    assert not lab.reload_strategies_for_bar("2026-11-29T10:00")
    assert lab.strats[0]["state"] == "Shadow"
    assert lab.reload_strategies_for_bar("2026-11-29T10:05")
    assert lab.strats[0]["state"] == "Active"
    saved = json.loads((home / "state.json").read_text(encoding="utf-8"))
    assert saved["strategies"]["alpha"]["transitions"][-1] == response["transition"]


def _firing_lab(strategy: dict, tmp_path: Path) -> Lab:
    labels = pd.date_range("2026-11-29 09:15", periods=31, freq="5min")
    frame = pd.DataFrame({
        "open": np.full(31, 100.0), "high": np.full(31, 102.0), "low": np.full(31, 99.0),
        "close": np.full(31, 101.0), "volume": np.full(31, 1000.0),
        "session": ["2026-11-29"] * 31, "complete": [True] * 31,
        "label": labels.strftime("%Y-%m-%dT%H:%M"),
    })
    lab = Lab.__new__(Lab)
    lab.day = "2026-11-29"
    lab.strats = [strategy]
    lab.frame = lambda _symbol, _width: frame
    lab.strategy_context = lambda *_args, **_kwargs: SimpleNamespace()
    lab.evaluated_until = {("RELIANCE", "5m"): "already-running"}
    lab.pending_strategy_effective = {}
    lab.signals, lab.bear = defaultdict(dict), defaultdict(dict)
    lab.alerts, lab.bear_events, lab.notes = [], [], []
    lab.strategy_errors, lab.setups, lab.behaviour = {}, {}, {}
    lab.evidence, lab.last_eval = None, {}
    lab.events_path = tmp_path / f"{strategy['state']}.jsonl"
    lab.log = lambda *_args, **_kwargs: None
    return lab


def _evaluation() -> SimpleNamespace:
    signals = np.zeros(31, dtype=bool)
    signals[-1] = True
    trade = {
        "signal_t": 30, "exit_reason": "OPEN_END", "entry_price": 101.0, "reference_entry": 101.0,
        "stop": 99.0, "target": 105.0, "exit_price": 101.0, "gross_return": 0.0,
        "net_return": 0.0, "mfe": 0.0, "mae": 0.0, "exit_index": 30,
    }
    return SimpleNamespace(signals=signals, trades=[trade])


def test_shadow_signal_is_recorded_but_cannot_notify_and_active_still_notifies(
        tmp_path: Path, monkeypatch) -> None:
    root, home = tmp_path / "library", tmp_path / "strategy-home"
    _write_strategy(root)
    library = StrategyLibrary([root], home)
    _promote_shadow(library)
    definition = library.load(record=False).strategies["alpha"]
    monkeypatch.setattr(live_lab, "evaluate_strategy_frame", lambda *_args, **_kwargs: _evaluation())
    monkeypatch.setattr(live_lab, "build_trace", lambda *_args, **_kwargs: {"trace": True})
    monkeypatch.setattr(live_lab.NT, "setup", lambda *_args, **_kwargs: (
        {"key": "setup", "symbol": "RELIANCE", "tf": "5m", "state": "OPEN"},
        {"kind": "SETUP", "symbol": "RELIANCE", "title": "setup", "body": "body", "action": "act",
         "key": "setup", "data": {}},
    ))

    shadow = _firing_lab(live_strategy(definition), tmp_path)
    shadow.evaluate("RELIANCE", catch_up=False)
    assert len(shadow.alerts) == 1
    assert shadow.alerts[0]["strategy_state"] == "Shadow"
    assert shadow.alerts[0]["trace"] == {"trace": True}
    assert shadow.notes == []

    definition.state = "Active"
    active = _firing_lab(live_strategy(definition), tmp_path)
    active.evaluate("RELIANCE", catch_up=False)
    assert len(active.alerts) == 1
    assert active.alerts[0]["strategy_state"] == "Active"
    assert len(active.notes) == 1


def test_illegal_transition_handler_returns_400(tmp_path: Path) -> None:
    root, home = tmp_path / "library", tmp_path / "strategy-home"
    _write_strategy(root)
    lab = SimpleNamespace(
        strategy_library=StrategyLibrary([root], home),
        pending_strategy_effective={},
    )

    status, response = strategy_transition_response(
        lab, "alpha", {"to_state": "Active", "reason": "skip required states"},
        datetime(2026, 11, 29, 10, 2, tzinfo=IST),
    )

    assert status == 400
    assert response == {"ok": False, "error": "illegal strategy transition Draft -> Active"}
    assert not (home / "state.json").exists()


from stock_gplm.app.live_lab import _bar_key

def test_effective_bar_compares_across_label_formats() -> None:
    effective = "2026-12-01T10:01"
    assert _bar_key("2026-12-01 10:00") < _bar_key(effective) <= _bar_key("2026-12-01 10:01")
    assert _bar_key("2026-12-01 10:15") >= _bar_key(effective)
    assert _bar_key("2026-12-01") >= _bar_key(effective)  # the day's daily candle closes after the change
    assert _bar_key("2026-11-30") < _bar_key(effective)

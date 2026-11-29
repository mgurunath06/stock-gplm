from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from stock_gplm.app import live_lab, strategy_dsl as dsl
from stock_gplm.app.live_lab import Lab
from stock_gplm.app.settings import live_settings
from tests.fixtures.gen_long import generate_with_manifest


IST = ZoneInfo("Asia/Kolkata")


def test_sixty_session_seed_makes_60m_ema200_finite_on_first_live_bar(tmp_path: Path) -> None:
    minute, manifest = generate_with_manifest(seed=1414, sessions=61, symbols=("RELIANCE",))
    minute = minute.copy()
    minute["session"] = minute["timestamp"].dt.strftime("%Y-%m-%d")
    minute["ts"] = minute["timestamp"]
    day = str(minute["session"].iloc[-1])
    today = minute[minute["session"] == day].iloc[:60]

    lab = Lab.__new__(Lab)
    lab.day = day
    lab.live = live_settings()
    lab.signal_symbols = ["RELIANCE"]
    lab.strategy_history = {"state": "WAITING", "required_sessions": 60, "ready": 0,
                            "total": 1, "minimum_sessions": 0, "updated": None}
    lab.local = {"RELIANCE": (pd.DataFrame(), minute[
        ["session", "ts", "open", "high", "low", "close", "volume"]])}
    lab.min1 = defaultdict(list, {"RELIANCE": [
        {"s": "RELIANCE", "t": row.ts.strftime("%Y-%m-%dT%H:%M"),
         "o": float(row.open), "h": float(row.high), "l": float(row.low),
         "c": float(row.close), "v": float(row.volume)}
        for row in today.itertuples(index=False)
    ]})
    lab.prev_close = {}
    lab.evaluated_until = {}
    lab.lock = __import__("threading").RLock()
    lab.evaluate = lambda *_args, **_kwargs: None
    lab.publish = lambda *_args, **_kwargs: None

    lab.seed_strategy_history()

    frame = lab.frame("RELIANCE", 60)
    first_live = frame.index[frame["session"] == day][0]
    ema200 = dsl.ema(frame["close"].to_numpy(float), 200)
    assert lab.strategy_history["minimum_sessions"] == 60
    assert np.isfinite(ema200[first_live])
    assert manifest["first_60m_ema200_session"] <= 61


def _evaluation() -> SimpleNamespace:
    signals = np.zeros(31, dtype=bool)
    signals[-1] = True
    return SimpleNamespace(signals=signals, trades=[{
        "signal_t": 30, "exit_reason": "OPEN_END", "entry_price": 100.0,
        "reference_entry": 100.0, "stop": 103.0, "target": 97.0,
        "exit_price": 100.0, "gross_return": 0.0, "net_return": 0.0,
        "mfe": 0.0, "mae": 0.0, "exit_index": 30,
    }])


def _firing_lab(tmp_path: Path, last: str, *, direction: str = "long",
                state: str = "Active", exit_doc: dict | None = None) -> Lab:
    labels = pd.date_range(end=last, periods=31, freq="5min")
    frame = pd.DataFrame({
        "open": np.full(31, 101.0), "high": np.full(31, 104.0),
        "low": np.full(31, 96.0), "close": np.full(31, 100.0),
        "volume": np.full(31, 1000.0), "session": [last[:10]] * 31,
        "complete": [True] * 31, "label": labels.strftime("%Y-%m-%d %H:%M"),
    })
    strategy = {
        "id": f"test-{direction}-{state}", "name": "Test", "state": state,
        "dir": direction, "tfs": {"5m"}, "apply": lambda *_args: True,
        "max_hold": 12, "exit": exit_doc or {}, "definition": SimpleNamespace(),
    }
    lab = Lab.__new__(Lab)
    lab.day = last[:10]
    lab.live = live_settings()
    lab.strats = [strategy]
    lab.frame = lambda *_args: frame
    lab.strategy_context = lambda *_args, **_kwargs: SimpleNamespace()
    lab.evaluated_until = {("RELIANCE", "5m"): "baseline"}
    lab.pending_strategy_effective = {}
    lab.signals, lab.bear = defaultdict(dict), defaultdict(dict)
    lab.alerts, lab.bear_events, lab.notes = [], [], []
    lab.strategy_errors, lab.setups, lab.behaviour = {}, {}, {}
    lab.evidence, lab.last_eval = None, {}
    lab.events_path = tmp_path / "events.jsonl"
    lab.notified_path = tmp_path / "notified.json"
    lab.notified_signal_keys = lab._load_notified_signal_keys()
    lab.log = lambda *_args, **_kwargs: None
    return lab


def _patch_signal(monkeypatch) -> None:
    monkeypatch.setattr(live_lab, "evaluate_strategy_frame", lambda *_args, **_kwargs: _evaluation())
    monkeypatch.setattr(live_lab, "build_trace", lambda *_args, **_kwargs: {"trace": True})
    monkeypatch.setattr(live_lab.NT, "setup", lambda *args, **_kwargs: (
        {"key": "setup", "symbol": "RELIANCE", "tf": "5m", "state": "OPEN"},
        {"kind": "SETUP", "symbol": "RELIANCE", "title": "setup", "body": "body",
         "action": "act", "key": "setup", "data": {"catch_up": args[8]}},
    ))


def test_recent_restart_notifies_once_but_older_replay_stays_catch_up(
        tmp_path: Path, monkeypatch) -> None:
    _patch_signal(monkeypatch)
    clock = datetime(2026, 11, 29, 10, 22, tzinfo=IST)
    monkeypatch.setattr(live_lab, "now_ist", lambda: clock)

    first = _firing_lab(tmp_path, "2026-11-29 10:15")
    first.evaluate("RELIANCE", catch_up=True)
    assert len(first.notes) == 1
    assert first.notes[0]["data"]["catch_up"] is False

    restarted = _firing_lab(tmp_path, "2026-11-29 10:15")
    restarted.evaluate("RELIANCE", catch_up=True)
    assert restarted.notes == []

    older_dir = tmp_path / "older"
    older_dir.mkdir()
    older = _firing_lab(older_dir, "2026-11-29 10:10")
    older.evaluate("RELIANCE", catch_up=True)
    assert len(older.notes) == 1
    assert older.notes[0]["data"]["catch_up"] is True
    assert not older.notified_path.exists()


def test_active_short_alerts_with_inverse_levels_cutoff_and_shadow_guard(
        tmp_path: Path, monkeypatch) -> None:
    _patch_signal(monkeypatch)
    monkeypatch.setattr(live_lab, "now_ist",
                        lambda: datetime(2026, 11, 29, 14, 49, tzinfo=IST))

    active = _firing_lab(tmp_path / "active", "2026-11-29 14:40", direction="short")
    active.notified_path.parent.mkdir()
    active.evaluate("RELIANCE", catch_up=False)
    assert len(active.alerts) == 1
    assert active.alerts[0]["stop"] > active.alerts[0]["entry"] > active.alerts[0]["target"]
    assert active.alerts[0]["direction"] == "short"
    assert active.alerts[0]["entry_cutoff"] == "14:45"
    assert active.alerts[0]["square_off"] == "15:15"
    assert len(active.notes) == 1

    late = _firing_lab(tmp_path / "late", "2026-11-29 14:50", direction="short")
    late.notified_path.parent.mkdir()
    late.evaluate("RELIANCE", catch_up=False)
    assert late.alerts == []
    assert late.notes == []

    shadow = _firing_lab(tmp_path / "shadow", "2026-11-29 14:40",
                         direction="short", state="Shadow")
    shadow.notified_path.parent.mkdir()
    shadow.evaluate("RELIANCE", catch_up=False)
    assert len(shadow.alerts) == 1
    assert shadow.notes == []


def test_live_defaults_and_strategy_exit_values_win(monkeypatch) -> None:
    assert live_settings() == {
        "minute_history_sessions": 60,
        "short_entry_cutoff": "14:45",
        "square_off": "15:15",
    }
    captured = {}
    monkeypatch.setattr(live_lab, "exit_for", lambda doc, *_args: captured.update(doc) or object())
    monkeypatch.setattr(live_lab, "evaluate_entry_exit",
                        lambda *_args, **_kwargs: SimpleNamespace(signals=np.zeros(2, bool), trades=[]))
    frame = pd.DataFrame({
        "session": ["2026-11-29"] * 2, "open": [100.0] * 2, "high": [101.0] * 2,
        "low": [99.0] * 2, "close": [100.0] * 2, "volume": [1000.0] * 2,
    })
    frame["end_ns"] = pd.date_range("2026-11-29 09:20", periods=2, freq="5min", tz=IST).astype("int64")
    definition = SimpleNamespace(id="owned", direction="short", doc={
        "exit": {"max_hold_bars": 4, "entry_cutoff": "14:50", "square_off": "15:10"}
    }, defaults=lambda: {})
    strategy = {"definition": definition, "params": {}}
    live_lab.evaluate_strategy_frame(
        strategy, frame, dsl.Context.from_frame(frame, "5m", True), "RELIANCE", "5m",
        {"entry_cutoff": "14:45", "square_off": "15:15"},
    )
    assert captured["entry_cutoff"] == "14:50"
    assert captured["square_off"] == "15:10"

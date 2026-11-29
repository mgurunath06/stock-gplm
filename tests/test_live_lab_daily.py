from __future__ import annotations

from pathlib import Path
import threading
import time

import numpy as np
import pandas as pd

from stock_gplm.app import strategy_dsl as dsl
from stock_gplm.app import live_lab
from stock_gplm.app.live_lab import Lab, completed_month_frame, completed_week_frame, daily_frame, intraday_frame


def _daily(n: int = 80) -> pd.DataFrame:
    dates = pd.bdate_range("2026-01-01", periods=n)
    close = np.full(n, 100.0)
    close[-1] = 105.0
    return pd.DataFrame({
        "date": dates.strftime("%Y-%m-%d"),
        "open": close,
        "high": close + 2.0,
        "low": close - 2.0,
        "close": close,
        "volume": np.full(n, 2_000_000.0),
    })


def test_completed_month_context_excludes_partial_latest_month() -> None:
    daily = daily_frame(_daily())
    monthly = completed_month_frame(daily)
    assert not monthly.empty
    assert pd.Period(monthly["session"].iloc[-1], freq="M") < pd.Period(daily["session"].iloc[-1], freq="M")


def test_daily_signal_is_labelled_as_next_open_reference(tmp_path: Path) -> None:
    candles = _daily()
    lab = Lab(str(candles["date"].iloc[-1]), tmp_path / "out", 150, [tmp_path / "empty"], ["TEST"])
    lab.strats = [{
        "id": "TEST-DAILY",
        "name": "Test daily edge",
        "tfs": {"1d"},
        "node": dsl.parse("close > close[1] * 1.03"),
        "apply": lambda symbol, timeframe: symbol == "TEST" and timeframe == "1d",
        "dir": "long",
        "exit": {"max_hold_bars": 10, "swing_stop": {"buffer": 0.002, "lookback": 20, "rr": 2.0}},
        "source": "ORIGINAL",
        "evidence": {},
    }]
    lab.local = {"TEST": (candles, pd.DataFrame())}

    lab.compute_daily_signals()

    assert len(lab.daily_signals) == 1
    row = lab.daily_signals[0]
    assert row["current"] is True
    assert row["actionable"] is True
    assert row["status"] == "NEXT_OPEN"
    assert row["entry_basis"] == "SIGNAL_CLOSE_REFERENCE"
    assert row["stop"] < row["entry"] < row["target"]


def test_weekly_signal_uses_session_label_without_intraday_label_column(tmp_path: Path) -> None:
    candles = _daily(180)
    weekly = completed_week_frame(daily_frame(candles))
    signal_date = str(weekly["session"].iloc[-1])
    candles.loc[candles["date"] == signal_date, ["open", "close"]] = 105.0
    candles.loc[candles["date"] == signal_date, "high"] = 107.0
    lab = Lab(str(candles["date"].iloc[-1]), tmp_path / "out", 150, [tmp_path / "empty"], ["TEST"])
    lab.strats = [{
        "id": "TEST-WEEKLY", "name": "Test weekly edge", "tfs": {"1w"},
        "node": dsl.parse("close > close[1] * 1.03"),
        "apply": lambda _symbol, tf: tf == "1w", "dir": "long",
        "exit": {"max_hold_bars": 10}, "stop_atr": 1.0, "target_atr": 2.0,
        "max_hold": 10, "source": "ORIGINAL", "evidence": {},
    }]
    lab.local = {"TEST": (candles, pd.DataFrame())}

    lab.compute_daily_signals()

    assert len(lab.daily_signals) == 1
    assert lab.daily_signals[0]["tf"] == "1w"
    assert lab.daily_signals[0]["bar"] == signal_date


def test_intraday_signal_is_scanned_from_completed_local_candles(tmp_path: Path) -> None:
    times = pd.date_range("2026-11-23 09:15", periods=375, freq="min", tz="Asia/Kolkata")
    close = np.full(len(times), 100.0)
    close[-1] = 105.0
    minute = pd.DataFrame({
        "session": "2026-11-23", "ts": times, "open": close,
        "high": close + 1, "low": close - 1, "close": close, "volume": 1000.0,
    })
    frame = intraday_frame(minute, 5)
    assert len(frame) == 75
    lab = Lab("2026-11-24", tmp_path / "out", 150, [tmp_path / "empty"], ["TEST"])
    lab.strats = [{
        "id": "TEST-5M", "name": "Test 5m edge", "tfs": {"5m"},
        "node": dsl.parse("close > close[1] * 1.03"), "apply": lambda _symbol, tf: tf == "5m",
        "dir": "long", "exit": {"max_hold_bars": 10}, "stop_atr": 1.0, "target_atr": 2.0,
        "max_hold": 10, "source": "ORIGINAL", "evidence": {},
    }]
    lab.local = {"TEST": (pd.DataFrame(), minute)}
    lab.compute_daily_signals()
    assert len(lab.daily_signals) == 1
    assert lab.daily_signals[0]["tf"] == "5m"
    assert lab.daily_signals[0]["status"] == "LATEST_STORED"


def test_named_watchlist_union_drives_signal_symbols(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(live_lab, "WATCHLISTS_FILE", tmp_path / "watchlists.json")
    lab = Lab("2026-11-24", tmp_path / "out", 150, [tmp_path / "empty"], ["AAA"])
    lab.update_watchlists("create", "Momentum")
    lab.update_watchlists("add", "Momentum", "BBB")
    assert lab.watchlists == {"Default": ["AAA"], "Momentum": ["BBB"]}
    assert lab.signal_symbols == ["AAA", "BBB"]
    assert live_lab.load_watchlists([]) == lab.watchlists


def test_snapshot_returns_progress_instead_of_blocking_on_long_calculation(tmp_path: Path) -> None:
    lab = Lab("2026-11-25", tmp_path / "out", 150, [tmp_path / "empty"], ["TEST"])
    locked = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        with lab.lock:
            locked.set()
            release.wait(5)

    worker = threading.Thread(target=hold_lock)
    worker.start()
    assert locked.wait(1)
    started = time.monotonic()
    state = lab.snapshot()
    elapsed = time.monotonic() - started
    release.set()
    worker.join(1)
    assert elapsed < 1
    assert state["busy"] is True
    assert state["data_load"]["phase"] == "STARTING"


def test_snapshot_bounds_algorithm_rows_sent_to_browser(tmp_path: Path) -> None:
    lab = Lab("2026-11-25", tmp_path / "out", 150, [tmp_path / "empty"], ["TEST"])
    lab.daily_signals = [{"actionable": False, "side": "BUY", "symbol": f"S{i}", "bar": str(i)}
                         for i in range(350)]
    state = lab.snapshot()
    assert len(state["daily_signals"]) == 300


def test_live_strategy_baseline_is_seeded_from_stored_minute_history(tmp_path: Path) -> None:
    sessions = pd.bdate_range("2026-08-24", periods=60)  # S14: live needs 60 stored sessions
    rows = []
    for session in sessions:
        for ts in pd.date_range(f"{session:%Y-%m-%d} 09:15", periods=40, freq="min", tz="Asia/Kolkata"):
            rows.append({"session": session.strftime("%Y-%m-%d"), "ts": ts, "open": 100.0,
                         "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1_000.0})
    minute = pd.DataFrame(rows)
    lab = Lab("2026-11-25", tmp_path / "out", 150, [tmp_path / "empty"], ["TEST"])
    lab.strats = [{
        "id": "TEST-BASELINE", "name": "Requires daily volume baseline", "tfs": {"5m"},
        "node": dsl.parse("avg_day_volume(20) > 0 and close > 0"),
        "apply": lambda _symbol, tf: tf == "5m", "dir": "long", "stop_atr": 1.0,
        "target_atr": 2.0, "max_hold": 10, "source": "ORIGINAL", "evidence": {},
    }]
    lab.local = {"TEST": (pd.DataFrame(), minute)}
    lab.min1["TEST"] = [
        {"s": "TEST", "t": f"2026-11-25T09:{15 + i:02d}", "o": 100.0, "h": 101.0,
         "l": 99.0, "c": 100.0, "v": 1_000.0} for i in range(35)
    ]

    lab.seed_strategy_history()

    assert lab.strategy_history["state"] == "READY"
    assert lab.strategy_history["minimum_sessions"] == 60
    assert lab.signals["TEST"]["5m"] == 1

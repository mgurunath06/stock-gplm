from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from stock_gplm.app.engine import Engine
from stock_gplm.app.eventlog import EventLog
from stock_gplm.app.live_lab import Lab, live_strategy
from stock_gplm.app.strategy_library import StrategyLibrary


IST = ZoneInfo("Asia/Kolkata")


def _fixture(tmp_path: Path) -> tuple[pd.DataFrame, list[dict], list[str]]:
    sessions = pd.bdate_range("2026-01-05", periods=160)
    close = [100.0 + (i % 6) * 2.0 - (4.0 if i % 6 == 0 else 0.0) for i in range(len(sessions))]
    daily = pd.DataFrame({
        "date": sessions.strftime("%Y-%m-%d"),
        "open": [value - 0.5 for value in close],
        "high": [value + 1.0 for value in close],
        "low": [value - 1.0 for value in close],
        "close": close,
        "volume": [100_000 + i for i in range(len(sessions))],
    })
    root = tmp_path / "library"
    root.mkdir()
    definitions = []
    for strategy_id, timeframe in (("fixture-daily", "1d"), ("fixture-weekly", "1w"),
                                   ("fixture-monthly", "1mo")):
        definitions.append({
            "contract": "stock-gplm.strategy-def.v1", "id": strategy_id,
            "name": strategy_id, "origin": "USER_DEFINED", "direction": "long",
            "entry": "month() == 3" if timeframe == "1mo" else "close > close[1]",
            "exit": {"max_hold_bars": 2},
            "applicability": {"symbols": ["RELIANCE"], "timeframes": [timeframe]},
        })
    (root / "fixture.json").write_text(json.dumps({"strategies": definitions}), encoding="utf-8")
    inventory = StrategyLibrary([root], tmp_path / "home").load(record=False)
    strategies = []
    for definition in inventory.strategies.values():
        strategy = live_strategy(definition)
        strategy["state"] = "Active" if definition.id == "fixture-daily" else "Shadow"
        strategies.append(strategy)
    return daily, strategies, daily["date"].tolist()


class _OldLab:
    compute_daily_signals = Lab.compute_daily_signals
    strategy_context = Lab.strategy_context
    _stored_frame = Lab._stored_frame
    _local_symbol = staticmethod(Lab._local_symbol)

    def __init__(self, daily: pd.DataFrame, strategies: list[dict]) -> None:
        self.local = {"RELIANCE": (daily, pd.DataFrame())}
        self.screen_local = {}
        self.local_benchmarks = {}
        self.min1 = {}
        self.strats = strategies
        self.day = str(daily["date"].iloc[-1])
        self.data_load = {}
        self.daily_signals = []
        self.strategy_errors = {}
        self.state_loaded = False

    def publish(self, _message: dict) -> None:
        pass

    def reload_strategies_for_bar(self, _bar: str) -> None:
        pass

    def record_strategy_error(self, strategy: dict, symbol: str, timeframe: str, exc: Exception) -> None:
        raise AssertionError((strategy["id"], symbol, timeframe, exc))


def test_old_lab_and_engine_daily_weekly_signal_parity(tmp_path: Path) -> None:
    daily, strategies, calendar = _fixture(tmp_path)
    old = _OldLab(daily, strategies)
    old.compute_daily_signals(recent_sessions=999)
    expected = {
        (row["strategy"], row["tf"], row["bar"])
        for row in old.daily_signals if row["tf"] in {"1d", "1w"}
    }

    with EventLog(tmp_path / "events.sqlite3") as log:
        for end in range(2, len(daily) + 1):
            stamp = datetime.fromisoformat(f"{daily['date'].iloc[end - 1]}T15:35:00").replace(tzinfo=IST)
            Engine(
                log, tmp_path / f"cursor-{end}.json", strategies,
                daily_history={"RELIANCE": daily.iloc[:end]}, calendar=calendar, clock=lambda s=stamp: s,
            ).process_once()
        actual = {
            (event.payload["strategy"], event.payload["timeframe"], event.payload["bar_time"])
            for event in log.tail(0) if event.kind == "signal"
        }

    # The old lab intentionally omits its still-current final week. Compare the
    # exact decisions over the same completed-candle range for each timeframe.
    for timeframe in ("1d", "1w"):
        expected_tf = {item for item in expected if item[1] == timeframe}
        start = min(item[2] for item in expected_tf)
        cutoff = max(item[2] for item in expected_tf)
        actual_tf = {item for item in actual if item[1] == timeframe and start <= item[2] <= cutoff}
        assert actual_tf == expected_tf


def test_higher_timeframes_wait_for_settle_and_are_idempotent(tmp_path: Path) -> None:
    daily, strategies, calendar = _fixture(tmp_path)
    strategies = [item for item in strategies if "1mo" not in item["tfs"]]
    current = [datetime.fromisoformat(f"{daily['date'].iloc[-1]}T15:34:59").replace(tzinfo=IST)]
    with EventLog(tmp_path / "events.sqlite3") as log:
        engine = Engine(log, tmp_path / "cursor.json", strategies,
                        daily_history={"RELIANCE": daily}, calendar=calendar, clock=lambda: current[0])
        engine.process_once()
        assert not [event for event in log.tail(0) if event.kind == "signal"]
        current[0] = current[0].replace(hour=15, minute=35, second=0)
        engine.process_once()
        first = [event for event in log.tail(0) if event.kind == "signal"]
        engine.process_once()
        assert [event for event in log.tail(0) if event.kind == "signal"] == first


def test_monthly_strategy_uses_last_calendar_session_only_after_settle(tmp_path: Path) -> None:
    daily, strategies, calendar = _fixture(tmp_path)
    month_end = daily.index[daily["date"] == "2026-03-31"][0]
    history = daily.iloc[:month_end + 1]
    current = [datetime(2026, 3, 31, 15, 34, 59, tzinfo=IST)]
    monthly = [item for item in strategies if "1mo" in item["tfs"]]
    with EventLog(tmp_path / "events.sqlite3") as log:
        engine = Engine(log, tmp_path / "cursor.json", monthly,
                        daily_history={"RELIANCE": history}, calendar=calendar, clock=lambda: current[0])
        engine.process_once()
        assert not [event for event in log.tail(0) if event.kind == "signal"]
        current[0] = current[0].replace(hour=15, minute=35, second=0)
        engine.process_once()
        signals = [event.payload for event in log.tail(0) if event.kind == "signal"]
        assert [(row["timeframe"], row["bar_time"]) for row in signals] == [("1mo", "2026-03-31")]

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from stock_gplm.app import strategy_dsl as dsl
from stock_gplm.app.engine import Engine
from stock_gplm.app.eventlog import EventLog
from stock_gplm.app.live_lab import evaluate_strategy_frame, live_strategy
from stock_gplm.app.receiver import append_reconciled_line, auth_refused
from stock_gplm.app.research_process import ResearchProcess
from stock_gplm.app.strategy_library import StrategyLibrary
from tests.fixtures.gen_long import generate_with_manifest


ROOT = Path(__file__).resolve().parents[2]
IST = ZoneInfo("Asia/Kolkata")


def _strategy() -> dict:
    inventory = StrategyLibrary(
        [ROOT / "config" / "strategies" / "library"], ROOT / ".tmp" / "s25" / "unused-library",
    ).load(record=False)
    strategy = live_strategy(inventory.strategies["owner-ema13x20-long"])
    strategy["tfs"] = {"15m"}
    strategy["apply"] = lambda *_args: True
    strategy["state"] = "Active"
    return strategy


def _fixture_bars() -> pd.DataFrame:
    minute, _manifest = generate_with_manifest(seed=1010, symbols=("RELIANCE",))
    minute = minute.copy()
    minute["volume"] *= 100
    minute["bucket"] = minute["minute"] // 15
    bars = minute.groupby(["session", "bucket"], sort=True).agg(
        timestamp=("timestamp", "last"), open=("open", "first"), high=("high", "max"),
        low=("low", "min"), close=("close", "last"), volume=("volume", "sum"),
    ).reset_index()
    bars["session"] = bars["timestamp"].dt.strftime("%Y-%m-%d")
    bars["end_ns"] = (
        pd.to_datetime(bars["session"]) + pd.to_timedelta(9 * 60 + 15 + (bars["bucket"] + 1) * 15, unit="m")
    ).dt.tz_localize(IST).astype("int64")
    return bars


def _feed(log: EventLog, bars: pd.DataFrame) -> None:
    for row in bars.itertuples(index=False):
        log.append_bar(
            symbol="RELIANCE", minute_start=row.timestamp.strftime("%Y-%m-%dT%H:%M"),
            open=row.open, high=row.high, low=row.low, close=row.close, volume=row.volume,
            source="stream", retrieved_at=row.timestamp.isoformat(),
        )


def test_s10_parity_through_event_log_engine_and_restart(tmp_path: Path) -> None:
    bars = _fixture_bars()
    strategy = _strategy()
    path = tmp_path / "events.sqlite3"
    cursor = tmp_path / "engine-cursor.json"
    with EventLog(path) as log:
        _feed(log, bars)
        engine = Engine(log, cursor, [strategy], day=str(bars["session"].iloc[-1]),
                        clock=lambda: datetime(2026, 11, 29, 16, 0, tzinfo=IST))
        assert engine.process_once() > 0
        written = [event.payload for event in log.tail(0) if event.kind == "signal"]

        context = dsl.Context.from_frame(bars, "15m", True)
        batch = evaluate_strategy_frame(strategy, bars, context, "RELIANCE", "15m")
        expected = [i for i in range(1, len(batch.signals)) if batch.signals[i] and not batch.signals[i - 1]]
        assert [row["payload"]["signal_index"] for row in written] == expected
        assert len([event for event in log.tail(0) if event.kind == "trace"]) == len(expected)
        assert len([event for event in log.tail(0) if event.kind == "alert"]) == len(expected)

        before = len(written)
        restarted = Engine(log, cursor, [strategy], day=str(bars["session"].iloc[-1]))
        restarted.process_once()
        assert len([event for event in log.tail(0) if event.kind == "signal"]) == before


def test_receiver_preserves_s16_provenance_and_correction(tmp_path: Path) -> None:
    path = tmp_path / "events.sqlite3"
    first = {"s": "RELIANCE", "t": "2026-11-29T09:15", "o": 100, "h": 102, "l": 99,
             "c": 101, "v": 10, "source": "stream", "retrieved_at": "first", "patch_reason": None}
    correction = {**first, "c": 101.5, "source": "rest", "retrieved_at": "second",
                  "patch_reason": "suspicious", "record_type": "correction"}
    legacy = {"s": "HDFCBANK", "t": "2026-11-29T09:15", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}
    with EventLog(path) as log:
        append_reconciled_line(log, json.dumps(first))
        append_reconciled_line(log, json.dumps(correction))
        append_reconciled_line(log, json.dumps(legacy), now=lambda: datetime(2026, 11, 29, tzinfo=IST))
    with sqlite3.connect(path) as connection:
        rows = connection.execute(
            "SELECT source, retrieved_at, patch_reason FROM bars ORDER BY id"
        ).fetchall()
    assert rows == [("stream", "first", None), ("rest", "second", "suspicious"),
                    ("legacy", "2026-11-29T00:00:00+05:30", None)]
    assert auth_refused(SimpleNamespace(returncode=255, stderr=b"Permission denied (publickey)."))


def test_research_process_refuses_market_hours_and_runs_once_after(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    current = [datetime(2026, 11, 27, 10, 0, tzinfo=IST)]
    with EventLog(tmp_path / "events.sqlite3") as log:
        process = ResearchProcess(
            log, tmp_path / "daily.json", runner=lambda argv: calls.append(argv) or 0,
            clock=lambda: current[0], calendar_dir=ROOT / "config" / "calendar",
        )
        assert process.run_once() is False
        assert calls == []
        current[0] = datetime(2026, 11, 27, 16, 0, tzinfo=IST)
        assert process.run_once() is True
        assert process.run_once() is False
    assert calls == [["daily", "--workers", "20"]]

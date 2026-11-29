from __future__ import annotations

from datetime import datetime, timedelta
import sqlite3

from stock_gplm.app.eventlog import Bar, EventLog, Signal


def _bar(day: datetime, *, close: float = 101.0, patch_reason: str | None = None) -> Bar:
    return Bar(
        symbol="RELIANCE",
        minute_start=day.replace(hour=9, minute=15).isoformat(),
        open=100.0,
        high=102.0,
        low=99.0,
        close=close,
        volume=1_000.0,
        source="shoonya-reconciled",
        retrieved_at=day.replace(hour=9, minute=16).isoformat(),
        patch_reason=patch_reason,
    )


def test_duplicate_conflict_and_correction(tmp_path):
    path = tmp_path / "events.sqlite3"
    day = datetime(2026, 11, 27)
    with EventLog(path) as log:
        first_seq = log.append_bar(_bar(day))
        assert log.append_bar(_bar(day)) is None

        conflict_seq = log.append_bar(_bar(day, close=103.0))
        correction_seq = log.append_bar(_bar(day, close=104.0, patch_reason="correction"))

        events = log.tail(0)
        assert [event.seq for event in events] == [first_seq, conflict_seq, correction_seq]
        assert [event.kind for event in events] == ["bar", "bar_conflict", "bar_correction"]
        assert events[1].payload["first"]["close"] == 101.0
        assert events[1].payload["conflicting"]["close"] == 103.0

    with sqlite3.connect(path) as connection:
        current = connection.execute(
            "SELECT close, version, patch_reason FROM bars WHERE is_current = 1"
        ).fetchone()
        assert current == (104.0, 2, "correction")


def test_tail_across_writer_and_reader_connections(tmp_path):
    path = tmp_path / "events.sqlite3"
    day = datetime(2026, 11, 27)
    with EventLog(path) as writer, EventLog(path) as reader:
        first = writer.append_bar(_bar(day))
        assert first is not None
        assert [event.seq for event in reader.tail(0)] == [first]

        second = writer.append_signal(
            Signal("owner-ema13x20", "1", "RELIANCE", "1m", _bar(day).minute_start, {"side": "long"})
        )
        assert second is not None
        assert [(event.seq, event.kind) for event in reader.tail(first)] == [(second, "signal")]


def test_compaction_only_removes_bars_older_than_30_trading_days(tmp_path):
    path = tmp_path / "events.sqlite3"
    start = datetime(2026, 9, 1)
    trading_days: list[datetime] = []
    cursor = start
    while len(trading_days) < 31:
        if cursor.weekday() < 5:
            trading_days.append(cursor)
        cursor += timedelta(days=1)

    with EventLog(path) as log:
        for day in trading_days:
            assert log.append_bar(_bar(day)) is not None
        assert log.append_signal(
            Signal("owner-ema13x20", "1", "RELIANCE", "1m", _bar(start).minute_start, {"side": "long"})
        ) is not None
        assert log.append_trace("trace-1", {"passed": True}) is not None
        assert log.append_alert("alert-1", {"state": "OPEN"}) is not None

        assert log.compact(datetime(2026, 11, 29, 15, 34)) == 0
        assert log.compact(datetime(2026, 11, 29, 15, 35)) == 1

    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM bars").fetchone()[0] == 30
        assert connection.execute("SELECT count(*) FROM signals").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM traces").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM alerts").fetchone()[0] == 1
        kinds = {row[0] for row in connection.execute("SELECT kind FROM events")}
        assert {"signal", "trace", "alert", "compaction"} <= kinds


def test_compaction_trims_old_bar_events_but_keeps_corrections(tmp_path) -> None:
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from stock_gplm.app.eventlog import EventLog

    ist = ZoneInfo("Asia/Kolkata")
    log = EventLog(tmp_path / "events.sqlite")
    start = datetime(2026, 9, 1, 9, 15, tzinfo=ist)
    for day in range(35):
        when = (start + timedelta(days=day)).strftime("%Y-%m-%dT%H:%M")
        log.append_bar(symbol="RELIANCE", timeframe="1m", minute_start=when, open=1.0, high=1.0, low=1.0,
                       close=1.0, volume=1.0, source="stream", retrieved_at=when, patch_reason=None)
    old = start.strftime("%Y-%m-%dT%H:%M")
    log.append_bar(symbol="RELIANCE", timeframe="1m", minute_start=old, open=2.0, high=2.0, low=2.0,
                   close=2.0, volume=1.0, source="stream", retrieved_at=old, patch_reason="correction")
    log.compact(datetime(2026, 10, 10, 16, 0, tzinfo=ist))
    kinds = [event.kind for event in log.tail(0)]
    assert kinds.count("bar") == 30
    assert "bar_correction" in kinds and "compaction" in kinds

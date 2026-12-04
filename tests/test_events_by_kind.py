from __future__ import annotations

import json

import pytest

from stock_gplm.app.eventlog import EventLog


def _insert(log: EventLog, kind: str, created_at: str, value: int) -> int:
    cursor = log._connection.execute(
        "INSERT INTO events(kind, created_at, payload) VALUES (?, ?, ?)",
        (kind, created_at, json.dumps({"value": value})),
    )
    return int(cursor.lastrowid)


def test_by_kind_filters_orders_and_limits(tmp_path) -> None:
    with EventLog(tmp_path / "events.sqlite3") as log:
        first_signal = _insert(log, "signal", "2026-12-03T15:29:00.000000+05:30", 1)
        _insert(log, "bar", "2026-12-04T09:15:00.000000+05:30", 2)
        alert = _insert(log, "alert", "2026-12-04T09:16:00.000000+05:30", 3)
        second_signal = _insert(log, "signal", "2026-12-04T09:17:00.000000+05:30", 4)

        signals = log.by_kind(("signal",))
        assert [event.seq for event in signals] == [first_signal, second_signal]
        assert [event.kind for event in signals] == ["signal", "signal"]
        assert [event.payload for event in signals] == [{"value": 1}, {"value": 4}]

        selected = log.by_kind(("signal", "alert"))
        assert [event.seq for event in selected] == [first_signal, alert, second_signal]
        assert [event.kind for event in selected] == ["signal", "alert", "signal"]

        bounded = log.by_kind(("signal", "alert"), created_at_min="2026-12-04")
        assert [event.seq for event in bounded] == [alert, second_signal]
        assert [event.seq for event in log.by_kind(("signal", "alert"), limit=2)] == [first_signal, alert]
        with pytest.raises(ValueError, match="limit must not be negative"):
            log.by_kind(("signal",), limit=-1)
        assert log.by_kind(()) == []
        assert log.max_seq() == second_signal


def test_max_seq_and_kind_index_exist_on_fresh_log(tmp_path) -> None:
    with EventLog(tmp_path / "events.sqlite3") as log:
        assert log.max_seq() == 0
        row = log._connection.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_events_kind_created_at'"
        ).fetchone()
        assert row is not None
        assert row["name"] == "idx_events_kind_created_at"

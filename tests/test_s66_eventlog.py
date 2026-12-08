from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from stock_gplm.app.eventlog import EventLog


IST = ZoneInfo("Asia/Kolkata")


def _bar(log: EventLog, *, close: float, retrieved: datetime, patch_reason: str | None = None):
    return log.append_bar(
        symbol="ABC", timeframe="1m", minute_start="2026-12-08T09:15:00+05:30",
        open=100.0, high=102.0, low=99.0, close=close, volume=10.0,
        source="rest", retrieved_at=retrieved, patch_reason=patch_reason,
    )


def test_s66_bar_identity_partial_final_and_presence(tmp_path) -> None:
    with EventLog(tmp_path / "events.sqlite3") as log:
        assert _bar(log, close=100.0, retrieved=datetime(2026, 12, 8, 9, 15, 20, tzinfo=IST))
        assert _bar(log, close=100.0, retrieved=datetime(2026, 12, 8, 9, 17, tzinfo=IST)) is None
        assert _bar(log, close=101.0, retrieved=datetime(2026, 12, 8, 9, 16, 20, tzinfo=IST))
        assert [event.kind for event in log.by_kind(("bar", "bar_correction", "bar_conflict"))] == [
            "bar", "bar_correction",
        ]
        assert log.has_bar("ABC", "1m", "2026-12-08T09:15:00+05:30")
        assert log.present_minutes("ABC", "2026-12-08") == {"09:15"}


def test_s66_status_throttle_and_bounded_kind_reads(tmp_path) -> None:
    start = datetime(2026, 12, 8, 10, 0, tzinfo=IST)
    with EventLog(tmp_path / "events.sqlite3") as log:
        first = log.set_process_status("receiver", {"state": "running", "lines": 1}, now=start)
        assert first
        assert log.set_process_status("receiver", {"state": "running", "lines": 2}, now=start + timedelta(seconds=30)) is None
        second = log.set_process_status("receiver", {"state": "running", "lines": 3}, now=start + timedelta(seconds=60))
        third = log.set_process_status("receiver", {"state": "error", "lines": 3}, now=start + timedelta(seconds=61))
        assert second and third
        rows = log.by_kind(("process_status",), seq_min=second, seq_max=third, newest_first=True)
        assert [row.seq for row in rows] == [third, second]
        assert log.latest_of_kind("process_status").seq == third


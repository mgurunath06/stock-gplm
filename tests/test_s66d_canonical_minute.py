from __future__ import annotations

from datetime import date, datetime
import json
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from stock_gplm.app.api.worker import _completed_ema20
from stock_gplm.app.eventlog import EventLog, canonical_minute
from stock_gplm.app.kite_live import KiteLiveFeed
from stock_gplm.app.receiver import ReceiverFeedManager, append_reconciled_line


IST = ZoneInfo("Asia/Kolkata")


class _RestFeed:
    def tick(self, _cloud_last_line_at: datetime | None = None) -> dict[str, Any]:
        return {"kite": "ok", "gaps_open": 0}


class _WsFeed:
    ws_status = "connected"
    last_tick_iso = None

    def healthy(self, _now: datetime | None = None) -> bool:
        return True


def _line(minute: str, *, close: float = 101.0) -> str:
    return json.dumps({
        "s": "ABC", "t": minute, "o": 100, "h": 102, "l": 99, "c": close, "v": 10,
        "source": "stream",
    })


def _assert_canonical_rows(log: EventLog) -> None:
    lengths = log._connection.execute("SELECT DISTINCT length(minute_start) FROM bars").fetchall()
    assert {int(row[0]) for row in lengths} <= {16}


def test_s66d_cloud_then_aware_kite_is_one_canonical_bar(tmp_path: Path) -> None:
    now = datetime(2026, 12, 8, 9, 17, tzinfo=IST)
    with EventLog(tmp_path / "events.sqlite3") as log:
        assert append_reconciled_line(log, _line("2026-12-08T09:15"), now=lambda: now)
        manager = ReceiverFeedManager(
            log, tmp_path / "watchlist", clock=lambda: now,
            kite_feed=_WsFeed(), rest_feed=_RestFeed(),
        )
        assert manager.on_kite_candle(json.loads(_line("2026-12-08T09:15:00+05:30"))) is None
        assert log.has_bar("ABC", "1m", "2026-12-08T03:45:00Z")
        assert [row["minute_start"] for row in log.current_bars()] == ["2026-12-08T09:15"]
        _assert_canonical_rows(log)


def test_s66d_eod_equal_cross_source_is_noop_and_difference_is_one_correction(tmp_path: Path) -> None:
    watchlist = tmp_path / "watchlist.txt"
    watchlist.write_text("ABC\n", encoding="utf-8")
    now = datetime(2026, 12, 8, 15, 46, tzinfo=IST)

    class FakeKite:
        close = 101.0

        def minute_range(self, _token: int, _start: datetime, _end: datetime) -> list[list[Any]]:
            return [["2026-12-08T09:15:00+05:30", 100, 102, 99, self.close, 10]]

    with EventLog(tmp_path / "events.sqlite3") as log:
        assert append_reconciled_line(log, _line("2026-12-08T09:15"), now=lambda: now)
        feed = KiteLiveFeed(log, watchlist, clock=lambda: now)
        kite = FakeKite()
        feed.kite, feed.tokens, feed.kite_status = kite, {"ABC": 7}, "ok"

        feed._reconcile_day(date(2026, 12, 8), now)
        assert len(log.by_kind(("bar",))) == 1
        assert log.by_kind(("bar_correction",)) == []
        assert log.current_bars()[0]["source"] == "stream"

        # Use another isolated ledger because reconciliation is deliberately one-shot.
    with EventLog(tmp_path / "different.sqlite3") as log:
        assert append_reconciled_line(log, _line("2026-12-08T09:15"), now=lambda: now)
        feed = KiteLiveFeed(log, watchlist, clock=lambda: now)
        kite = FakeKite()
        kite.close = 101.5
        feed.kite, feed.tokens, feed.kite_status = kite, {"ABC": 7}, "ok"
        feed._reconcile_day(date(2026, 12, 8), now)

        corrections = log.by_kind(("bar_correction",))
        assert len(corrections) == 1
        assert corrections[0].payload["after"]["patch_reason"] == "kite_eod"
        rows = log._connection.execute(
            "SELECT source, is_current, minute_start FROM bars ORDER BY id"
        ).fetchall()
        assert [(row["source"], row["is_current"]) for row in rows] == [("stream", 0), ("rest", 1)]
        _assert_canonical_rows(log)


def test_s66d_cloud_replay_is_idempotent(tmp_path: Path) -> None:
    lines = [_line("2026-12-08T09:15"), _line("2026-12-08T09:16:00+05:30")]
    now = datetime(2026, 12, 8, 9, 18, tzinfo=IST)
    with EventLog(tmp_path / "events.sqlite3") as log:
        assert all(append_reconciled_line(log, line, now=lambda: now) for line in lines)
        assert [append_reconciled_line(log, line, now=lambda: now) for line in lines] == [None, None]
        assert len(log.current_bars()) == 2
        _assert_canonical_rows(log)


def test_s66d_canonical_minute_and_mixed_ema_inputs() -> None:
    assert canonical_minute(datetime(2026, 12, 8, 9, 15)) == "2026-12-08T09:15"
    assert canonical_minute("2026-12-08T03:45:59Z") == "2026-12-08T09:15"
    rows = [
        {"minute_start": "2026-12-08T09:15", "close": 100},
        {"minute_start": "2026-12-08T09:16:00+05:30", "close": 101},
    ]
    assert set(_completed_ema20(rows, "1m")) == {row["minute_start"] for row in rows}

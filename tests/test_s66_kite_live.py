from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from stock_gplm.app.eventlog import EventLog
from stock_gplm.app.kite_download import Kite
from stock_gplm.app.kite_live import KiteLiveFeed, expected_completed_minutes


IST = ZoneInfo("Asia/Kolkata")


def test_s66_minute_range_uses_exact_timestamp_parameters() -> None:
    seen: dict[str, Any] = {}

    def transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None):
        seen.update(method=method, url=url, headers=headers, body=body)
        return 200, b'{"status":"success","data":{"candles":[]}}'

    kite = Kite("key", "token", transport=transport, min_interval_s=0)
    kite.minute_range(
        123, datetime(2026, 12, 8, 9, 15, tzinfo=IST), datetime(2026, 12, 8, 9, 17, 59, tzinfo=IST),
    )
    query = parse_qs(urlsplit(seen["url"]).query)
    assert query["from"] == ["2026-12-08 09:15:00"]
    assert query["to"] == ["2026-12-08 09:17:59"]


def test_s66_gap_fill_ignores_cloud_health_and_never_appends_forming_minute(tmp_path: Path) -> None:
    watchlist = tmp_path / "watchlist.txt"
    watchlist.write_text("ABC\n", encoding="utf-8")
    now = [datetime(2026, 12, 8, 9, 18, 30, tzinfo=IST)]

    class FakeKite:
        def __init__(self) -> None:
            self.calls = 0

        def minute_range(self, _token: int, _start: datetime, _end: datetime):
            self.calls += 1
            return [
                ["2026-12-08T09:15:00+05:30", 1, 1, 1, 1, 1],
                ["2026-12-08T09:16:00+05:30", 2, 2, 2, 2, 2],
                ["2026-12-08T09:18:00+05:30", 9, 9, 9, 9, 9],
            ]

    with EventLog(tmp_path / "events.sqlite3") as log:
        feed = KiteLiveFeed(log, watchlist, clock=lambda: now[0])
        fake = FakeKite()
        feed.kite = fake  # credentials are deliberately not consulted by this unit test
        feed.tokens = {"ABC": 1}
        feed.kite_status = "ok"
        log.mark_reconciliation_done("2026-12-07", now[0])
        feed.tick(now[0])
        assert fake.calls == 1  # S66b: REST fills proven gaps even while cloud is healthy
        assert log.present_minutes("ABC", "2026-12-08") == {"09:15", "09:16"}
        feed.tick(None)
        assert fake.calls == 1
        now[0] = datetime(2026, 12, 8, 9, 20, 2, tzinfo=IST)
        feed.tick(None)
        assert fake.calls == 2
        assert log.present_minutes("ABC", "2026-12-08") == {"09:15", "09:16"}
        assert "09:18" not in log.present_minutes("ABC", "2026-12-08")
    assert [minute.strftime("%H:%M") for minute in expected_completed_minutes(
        datetime(2026, 12, 8, 9, 16, 19, tzinfo=IST)
    )] == []


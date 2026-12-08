from __future__ import annotations

from datetime import date, datetime
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from stock_gplm.app.eventlog import EventLog
from stock_gplm.app.kite_download import incremental_download, last_stored_date, window_path, write_window
from stock_gplm.app.research_process import ResearchProcess


IST = ZoneInfo("Asia/Kolkata")


def test_s66_incremental_starts_after_last_verified_window(tmp_path: Path) -> None:
    root = tmp_path / "kite"
    old = window_path(root, "ABC", date(2026, 12, 1), date(2026, 12, 5))
    write_window(old, "ABC", 7, date(2026, 12, 1), date(2026, 12, 5), [])

    class FakeKite:
        def __init__(self) -> None:
            self.ranges: list[tuple[date, date]] = []

        def instruments(self, _exchange: str):
            return [{"exchange": "NSE", "segment": "NSE", "instrument_type": "EQ",
                     "tradingsymbol": "ABC", "instrument_token": "7"}]

        def minute_candles(self, _token: int, start: date, end: date):
            self.ranges.append((start, end))
            return []

    cfg = {"data_root": str(root), "start": "2026-01-01", "window_days": 60,
           "universe_file": str(tmp_path / "unused.csv"), "extra_symbols": []}
    kite = FakeKite()
    incremental_download(cfg, kite, ["ABC"], end=date(2026, 12, 8), log=lambda _message: None)  # type: ignore[arg-type]
    assert last_stored_date(root, "ABC") == date(2026, 12, 8)
    assert kite.ranges == [(date(2026, 12, 6), date(2026, 12, 8))]


def test_s66_research_runs_incremental_then_daily_for_processed_trading_day(tmp_path: Path) -> None:
    order: list[str] = []
    current = [datetime(2026, 12, 8, 8, 30, tzinfo=IST)]
    with EventLog(tmp_path / "events.sqlite3") as log:
        process = ResearchProcess(
            log, tmp_path / "marker.json", clock=lambda: current[0],
            runner=lambda _argv: order.append("learn") or 0,
            incremental_runner=lambda day: order.append(f"kite:{day}") or "ok",
        )
        assert process.run_once() is False
        current[0] = datetime(2026, 12, 8, 15, 46, tzinfo=IST)
        assert process.run_once() is True
        assert order == ["kite:2026-12-08", "learn"]
        assert json.loads((tmp_path / "marker.json").read_text())["day"] == "2026-12-08"


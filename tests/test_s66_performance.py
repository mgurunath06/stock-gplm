from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

from stock_gplm.app.api.handlers import ApiContext, health, today
from stock_gplm.app.engine import Engine
from stock_gplm.app.eventlog import EventLog


class _Tokens:
    def devices(self):
        return []


class _Library:
    def __init__(self, path: Path) -> None:
        self.writable = path

    def load(self, *, record: bool = False):
        return SimpleNamespace(strategies={})


def test_s66_two_million_fillers_do_not_block_hot_handlers_or_engine(tmp_path: Path) -> None:
    path = tmp_path / "large.sqlite3"
    EventLog(path).close()
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(
            "WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<2000000) "
            "INSERT INTO events(kind, created_at, payload) "
            "SELECT CASE WHEN x%2=0 THEN 'process_status' ELSE 'bar_conflict' END, "
            "'2026-12-08T09:00:00+05:30', '{}' FROM n"
        )
    with EventLog(path) as log:
        context = ApiContext(
            log, _Library(tmp_path / "library"), _Tokens(), today=date(2026, 12, 8),
            clock=lambda: datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc),
            recommendation_provider=lambda: (),
        )
        started = time.perf_counter()
        assert health(context)[0] == 200
        assert time.perf_counter() - started < 2.0
        started = time.perf_counter()
        assert today(context, {})[0] == 200
        assert time.perf_counter() - started < 2.0
        started = time.perf_counter()
        engine = Engine(log, tmp_path / "cursor.json", [], day="2026-12-08", calendar=[])
        engine.process_once()
        assert time.perf_counter() - started < 60.0


"""Owner-run S67 scale acceptance.

Run explicitly with GPLM_S67_RUN_2M=1; routine agent runs stay bounded by the
project working agreement.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import time

import pytest

from stock_gplm.app.api.handlers import ApiContext, events, today
from stock_gplm.app.eventlog import EventLog


pytestmark = pytest.mark.skipif(
    os.environ.get("GPLM_S67_RUN_2M") != "1",
    reason="owner scale test; set GPLM_S67_RUN_2M=1",
)


class _Library:
    pass


class _Tokens:
    pass


def test_two_million_bar_events_do_not_slow_today_or_leak_into_events(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "two-million.sqlite3")
    log._connection.execute("""
        WITH RECURSIVE counter(value) AS (
          VALUES(1) UNION ALL SELECT value + 1 FROM counter WHERE value < 2000000
        )
        INSERT INTO events(kind, created_at, payload)
        SELECT 'bar', '2025-01-01T09:15:00+05:30',
               '{"bar":{"symbol":"FILLER","minute_start":"2025-01-01T09:15+05:30"}}'
        FROM counter
    """)
    context = ApiContext(
        log, _Library(), _Tokens(), today=date(2026, 12, 9),
        clock=lambda: datetime(2026, 12, 9, 10, tzinfo=timezone.utc),
        readiness_probe=lambda _log, _now: {
            "status": "green", "state": "ready", "message": "ok", "reasons": [],
        },
    )  # type: ignore[arg-type]
    started = time.perf_counter()
    status, _, body = today(context, {})
    elapsed = time.perf_counter() - started
    assert status == 200
    assert json.loads(body)["date"] == "2026-12-09"
    assert elapsed < 1.0
    status, _, stream = events(context, {"since": "0", "wait": "0"})
    assert status == 200
    body = b"".join(stream)
    # S69: a cold cursor gets only a tiny caught-up marker, never history or bar payloads
    assert len(body) < 1024 and b"bar" not in body.replace(b"caught-up", b"")
    log.close()

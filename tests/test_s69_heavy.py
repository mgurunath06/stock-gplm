from __future__ import annotations

from datetime import date
import json
import os
from pathlib import Path
from threading import Thread
import time
from types import SimpleNamespace
from urllib.request import Request, urlopen

import pytest

from stock_gplm.app.api.__main__ import ApiServer
from stock_gplm.app.api.handlers import ApiContext
from stock_gplm.app.eventlog import EventLog


pytestmark = pytest.mark.skipif(
    os.environ.get("GPLM_RUN_S69_HEAVY") != "1",
    reason="owner-run 2M-row HTTP acceptance; set GPLM_RUN_S69_HEAVY=1",
)


class Tokens:
    def verify_identity(self, token: str):
        return "owner" if token == "ok" else None


class Library:
    def load(self, *, record: bool = False):
        return SimpleNamespace(strategies={})

    def state(self):
        return {"strategies": {}}


def test_new_client_http_sequence_under_two_seconds_with_2m_log(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "temp-home" / "events.sqlite3")
    payload = json.dumps({"bar": {"symbol": "FILL", "minute_start": "2020-01-01T09:15:00+05:30"}})
    with log._write_transaction():
        log._connection.executemany(
            "INSERT INTO events(kind, created_at, payload) VALUES ('bar', '2020-01-01', ?)",
            ((payload,) for _ in range(2_000_000)),
        )
    context = ApiContext(log, Library(), Tokens(), today=date(2026, 12, 9),
                         readiness_probe=lambda _log, _now: {
                             "status": "green", "state": "ready", "message": "Ready", "reasons": [], "facts": {},
                         })  # type: ignore[arg-type]
    server = ApiServer(("127.0.0.1", 0), context)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        started = time.perf_counter()
        request = Request(base + "/api/v1/today", headers={"Authorization": "Bearer ok"})
        today = json.loads(urlopen(request, timeout=2).read())
        request = Request(base + f"/api/v1/events?since={today['last_event_seq']}&wait=0",
                          headers={"Authorization": "Bearer ok"})
        events = urlopen(request, timeout=2).read()
        assert time.perf_counter() - started < 2.0
        assert len(events) <= 1024
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)
        log.close()

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from stock_gplm.app.api.__main__ import run_worker_loop
from stock_gplm.app.api.handlers import ApiContext, handle
from stock_gplm.app.api.reliability import SingleFlightCache, live_readiness
from stock_gplm.app.eventlog import Bar, EventLog, Signal, ThreadLocalEventLog
from stock_gplm.app.supervisor import SupervisorInstance


class _Tokens:
    def verify_identity(self, token: str) -> str | None:
        return "device" if token == "token" else None

    def devices(self) -> list[dict[str, str]]:
        return []


class _Library:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    def load(self, record: bool = False):
        if self.fail:
            raise RuntimeError("strategy inventory exploded")
        return SimpleNamespace(strategies={})

    def state(self):
        return {"strategies": {}}


def _call(context: ApiContext, path: str, *, token: bool = True):
    status, headers, body = handle({
        "method": "GET", "path": path,
        "headers": {"Authorization": "Bearer token"} if token else {},
    }, context)
    raw = body if isinstance(body, bytes) else b"".join(body)
    return status, headers, raw


def test_ping_is_unauthenticated_and_handler_failure_is_json(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.sqlite3")
    context = ApiContext(log, _Library(fail=True), _Tokens())  # type: ignore[arg-type]
    status, _, raw = _call(context, "/api/v1/ping", token=False)
    assert status == 200 and json.loads(raw)["ok"] is True
    status, headers, raw = _call(context, "/api/v1/strategies")
    assert status == 500
    assert headers["Content-Type"].startswith("application/json")
    assert json.loads(raw) == {"error": "strategy inventory exploded", "where": "/api/v1/strategies"}
    log.close()


def test_events_are_compact_relevant_and_never_include_bar_payloads(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.sqlite3")
    log.append_bar(Bar("RELIANCE", "2026-12-09T10:00+05:30", 1, 2, 1, 2, 10,
                       "test", "2026-12-09T10:01+05:30"))
    log.append_signal(Signal("ema", "1", "RELIANCE", "1m", "2026-12-09T10:00+05:30", {}))
    context = ApiContext(log, _Library(), _Tokens())  # type: ignore[arg-type]
    status, _, raw = _call(context, "/api/v1/events?since=0&wait=0")
    wire = raw.decode()
    assert status == 200
    assert '"kind":"signal"' in wire
    assert '"symbol":"RELIANCE"' in wire
    assert '"bar"' not in wire and "bar_correction" not in wire
    log.close()


def test_singleflight_computes_one_value_for_concurrent_callers() -> None:
    cache = SingleFlightCache()
    calls = 0
    barrier = threading.Barrier(4)

    def compute() -> int:
        nonlocal calls
        calls += 1
        time.sleep(0.03)
        return 7

    results: list[int] = []
    threads = [threading.Thread(target=lambda: (barrier.wait(), results.append(
        cache.get("same", time.monotonic, compute)))) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [7, 7, 7, 7]
    assert calls == 1


def test_read_only_request_connection_answers_during_writer_transaction(tmp_path: Path) -> None:
    writer = EventLog(tmp_path / "events.sqlite3")
    writer.append_note("seed", {"record_type": "owner_journal_note"})
    proxy = ThreadLocalEventLog(writer)
    writer._connection.execute("BEGIN IMMEDIATE")  # deliberate slow/uncommitted writer fixture
    try:
        started = time.monotonic()
        assert proxy.max_seq() == 1
        assert time.monotonic() - started < 0.5
    finally:
        writer._connection.execute("ROLLBACK")
        proxy.close_thread()
        writer.close()


@pytest.mark.parametrize(
    ("receiver", "engine", "api", "disk", "colour"),
    [
        ({"state": "running", "kite": "valid", "kite_ws": "connected",
          "kite_last_tick_at": "2026-12-09T10:00:30+05:30", "gaps_open": 0},
         {"state": "running", "cursor": 3}, {"state": "running"}, 50.0, "green"),
        ({"state": "running", "kite": "valid", "kite_ws": "connected",
          "kite_last_tick_at": "2026-12-09T10:00:30+05:30", "gaps_open": 2},
         {"state": "running", "cursor": 3}, {"state": "running"}, 50.0, "amber"),
        ({"state": "running", "kite": "needs_login", "kite_ws": "off", "gaps_open": 0},
         {"state": "stopped", "cursor": 0}, {"state": "running"}, 10.0, "red"),
    ],
)
def test_live_readiness_colours(tmp_path: Path, receiver, engine, api, disk, colour) -> None:
    log = EventLog(tmp_path / f"{colour}.sqlite3")
    log.append_bar(Bar("RELIANCE", "2026-12-09T10:00+05:30", 1, 2, 1, 2, 10,
                       "test", "2026-12-09T10:01+05:30"))
    log.set_process_status("receiver", receiver)
    log.set_process_status("engine", engine)
    log.set_process_status("api", api)
    result = live_readiness(log, datetime(2026, 12, 9, 10, 1, tzinfo=ZoneInfo("Asia/Kolkata")),
                            disk_free_gb=disk)
    assert result["status"] == colour
    assert result["reasons"]
    log.close()


def test_worker_cycle_exception_is_contained_and_next_cycle_runs(tmp_path: Path) -> None:
    class Worker:
        calls = 0

        def process_once(self):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("paper tracker failed")
            return {}

    log = EventLog(tmp_path / "events.sqlite3")
    stop = threading.Event()
    worker = Worker()
    thread = threading.Thread(target=run_worker_loop, args=(worker, log, stop),
                              kwargs={"uptime_dir": tmp_path / "uptime", "interval": 0.01})
    thread.start()
    deadline = time.monotonic() + 1
    while worker.calls < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    stop.set()
    thread.join(1)
    assert worker.calls >= 2 and not thread.is_alive()
    status = next(row for row in log.process_status_events() if row.payload["process"] == "api")
    assert status.payload["payload"]["worker_last_error"] is None
    log.close()


def test_supervisor_lease_kills_recorded_orphans(monkeypatch, tmp_path: Path) -> None:
    killed: list[int] = []
    (tmp_path / "supervisor-pids.json").write_text(
        json.dumps({"children": {"api": 8766, "engine": 4321}}), encoding="utf-8"
    )
    monkeypatch.setattr("stock_gplm.app.supervisor._pid_alive", lambda _pid: True)
    lease = SupervisorInstance(tmp_path, terminate=lambda pid, _sig: killed.append(pid))
    lease.acquire()
    try:
        assert killed == [4321, 8766] or killed == [8766, 4321]
    finally:
        lease.release()


def test_static_pages_reference_no_missing_api_paths(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.sqlite3")
    context = ApiContext(log, _Library(), _Tokens(), readiness_probe=lambda _log, _now: {
        "status": "green", "state": "ready", "message": "ok", "reasons": []
    })  # type: ignore[arg-type]
    for page in ("today", "strategies", "stock", "health"):
        assert _call(context, f"/app/{page}", token=False)[0] == 200
    assert _call(context, "/api/v1/processes/")[0] == 200
    assert _call(context, "/app/reliability.js", token=False)[0] == 200
    log.close()

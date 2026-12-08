from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

from stock_gplm.app.api.auth import TokenStore
from stock_gplm.app.api.handlers import ApiContext, health, processes
from stock_gplm.app.eventlog import EventLog
from stock_gplm.app.supervisor import Supervisor


class FakeProcess:
    def __init__(self, pid: int) -> None:
        self.pid = pid

    def poll(self) -> None:
        return None

    def terminate(self) -> None:
        return None

    def kill(self) -> None:
        return None

    def wait(self, timeout: float | None = None) -> int:
        return 0


def _payload(response: tuple[int, dict[str, str], bytes | object]) -> dict[str, object]:
    status, _headers, body = response
    assert status == 200
    assert isinstance(body, bytes)
    return json.loads(body)


def _context(log: EventLog, tmp_path: Path, now: datetime) -> ApiContext:
    return ApiContext(
        log,
        SimpleNamespace(),  # health/process status handlers do not read the strategy library
        TokenStore(tmp_path / "tokens.json"),
        clock=lambda: now,
    )  # type: ignore[arg-type]


def test_supervisor_and_child_status_are_both_visible_in_health(tmp_path: Path) -> None:
    now = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
    with EventLog(tmp_path / "events.sqlite3") as log:
        log.set_process_status("receiver", {
            "state": "running",
            "source_active": "kite",
            "kite_ws": "connected",
            "gaps_open": 2,
            "last_bar_at": "2026-12-08T15:29:00+05:30",
        }, now=now)
        supervisor = Supervisor(
            log,
            clock=lambda: now,
            launcher=lambda _command: FakeProcess(4321),
            status_interval=0,
        )
        supervisor.start(["receiver"])
        supervisor.tick()

        rows = {event.payload["process"]: event for event in log.process_status_events()}
        assert "receiver" in rows
        assert "supervisor:receiver" in rows

        payload = _payload(health(_context(log, tmp_path, now)))
        receiver = next(row for row in payload["processes"] if row["name"] == "receiver")
        assert receiver["lifecycle"]["pid"] == 4321
        assert receiver["lifecycle"]["state"] == "running"
        assert receiver["detail"]["source_active"] == "kite"
        assert receiver["source_active"] == "kite"
        assert receiver["kite_ws"] == "connected"
        assert receiver["gaps_open"] == 2

        process_payload = _payload(processes(_context(log, tmp_path, now)))
        receiver_process = next(row for row in process_payload["processes"] if row["process"] == "receiver")
        assert receiver_process["lifecycle"]["pid"] == 4321
        assert receiver_process["detail"]["source_active"] == "kite"


def test_child_heartbeat_throttle_is_independent_of_supervisor_writes(tmp_path: Path) -> None:
    start = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
    current = [start]
    with EventLog(tmp_path / "events.sqlite3") as log:
        supervisor = Supervisor(
            log,
            clock=lambda: current[0],
            launcher=lambda _command: FakeProcess(4321),
            status_interval=0,
        )
        supervisor.start(["receiver"])

        first = log.set_process_status("receiver", {"state": "running", "bars": 1}, now=start)
        assert first is not None
        for seconds in (5, 10, 20, 30, 40, 50):
            current[0] = start + timedelta(seconds=seconds)
            supervisor.tick()
        assert log.set_process_status(
            "receiver", {"state": "running", "bars": 2}, now=start + timedelta(seconds=30)
        ) is None

        heartbeat = log.set_process_status(
            "receiver", {"state": "running", "bars": 3}, now=start + timedelta(seconds=60)
        )
        changed = log.set_process_status(
            "receiver", {"state": "error", "bars": 3}, now=start + timedelta(seconds=61)
        )
        assert heartbeat is not None
        assert changed is not None

        child_events = [
            event for event in log.by_kind(("process_status",))
            if event.payload.get("process") == "receiver"
        ]
        assert [event.seq for event in child_events] == [first, heartbeat, changed]
        assert [event.payload["payload"]["state"] for event in child_events] == [
            "running", "running", "error",
        ]
        assert any(
            event.payload.get("process") == "supervisor:receiver"
            for event in log.by_kind(("process_status",))
        )

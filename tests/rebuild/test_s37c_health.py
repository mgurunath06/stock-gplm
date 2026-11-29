from __future__ import annotations

from datetime import date, datetime, timezone
import json

from stock_gplm.app.api.handlers import ApiContext, handle
from stock_gplm.app.eventlog import EventLog


class _Tokens:
    def verify_identity(self, token: str) -> str | None:
        return "test-device" if token == "token" else None

    def devices(self) -> list[dict[str, str]]:  # S39 lists paired devices on the health page
        return []


class _Supervisor:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def status(self) -> dict[str, dict[str, object]]:
        return {
            name: {"state": "running", "pid": index + 100, "started_at": "2026-11-27T03:30:00+00:00"}
            for index, name in enumerate(("receiver", "engine", "api", "research"))
        }

    def start(self, name: str) -> dict[str, object]:
        self.calls.append(("start", name))
        return {"state": "running"}

    def stop(self, name: str) -> dict[str, object]:
        self.calls.append(("stop", name))
        return {"state": "stopped"}

    def restart(self, name: str) -> dict[str, object]:
        self.calls.append(("restart", name))
        return {"state": "running"}


def _context(tmp_path) -> tuple[ApiContext, _Supervisor]:
    supervisor = _Supervisor()
    context = ApiContext(
        EventLog(tmp_path / "events.sqlite3"),
        object(),
        _Tokens(),
        today=date(2026, 11, 27),
        clock=lambda: datetime(2026, 11, 27, 10, tzinfo=timezone.utc),
        supervisor_client=supervisor,
    )
    return context, supervisor


def _request(context: ApiContext, path: str, method: str = "GET", body: object = None):
    request = {
        "method": method,
        "path": path,
        "headers": {"Authorization": "Bearer token"},
    }
    if body is not None:
        request["body"] = json.dumps(body).encode("utf-8")
    status, headers, raw = handle(request, context)
    parsed = json.loads(raw.decode("utf-8")) if isinstance(raw, bytes) and headers.get("Content-Type", "").startswith("application/json") else raw
    return status, parsed


def test_health_page_route_serves_every_section(tmp_path) -> None:
    context, _ = _context(tmp_path)
    status, body = _request(context, "/app/health")
    text = body.decode("utf-8")
    assert status == 200
    for section in ("morning-readiness", "storage", "pc-processes", "oracle-collector", "event-log"):
        assert f'id="{section}"' in text
    status, contract = _request(context, "/openapi.json")
    assert status == 200
    assert "/app/health" in contract["paths"]


def test_health_route_returns_ten_days_and_marks_missing_days(tmp_path) -> None:
    context, _ = _context(tmp_path)
    context.event_log.append_note("readiness-2026-11-27", {
        "record_type": "readiness",
        "date": "2026-11-27",
        "state": "ready",
        "updated_at": "2026-11-27T09:16:05+05:30",
        "states": {
            name: {"status": "green", "message": "passed"}
            for name in ("SERVICE_UP", "AUTHENTICATED", "SUBSCRIBED", "FIRST_DATA_RECEIVED")
        },
    })
    status, body = _request(context, "/api/v1/health")
    days = body["readiness"]["days"]
    assert status == 200
    assert len(days) == 10
    assert days[0]["date"] == "2026-11-27"
    assert days[0]["steps"]["SERVICE_UP"]["status"] == "green"
    assert days[1]["missing"] is True
    assert days[1]["steps"]["SERVICE_UP"]["status"] == "missing"


def test_restart_waits_for_confirmation_then_calls_supervisor_once_and_audits(tmp_path) -> None:
    context, supervisor = _context(tmp_path)
    status, pending = _request(context, "/api/v1/processes/engine/restart", "POST", {})
    assert status == 202
    assert supervisor.calls == []
    status, result = _request(
        context, f"/api/v1/confirmations/{pending['confirmation_id']}/confirm", "POST", {}
    )
    assert status == 200
    assert result["ok"] is True
    assert supervisor.calls == [("restart", "engine")]
    audits = [event for event in context.event_log.tail(0) if event.kind == "audit"]
    assert any(event.payload.get("action") == "process_control" and event.payload.get("result") == "confirmed" for event in audits)


def test_unknown_process_is_refused_without_confirmation(tmp_path) -> None:
    context, supervisor = _context(tmp_path)
    status, body = _request(context, "/api/v1/processes/not-a-process/restart", "POST", {})
    assert status == 400
    assert "unknown process" in body["error"]
    assert supervisor.calls == []


def test_api_restart_is_deferred_until_after_response(tmp_path) -> None:
    context, supervisor = _context(tmp_path)
    _, pending = _request(context, "/api/v1/processes/api/restart", "POST", {})
    status, body = _request(context, f"/api/v1/confirmations/{pending['confirmation_id']}/confirm", "POST", {})
    assert status == 200
    assert body["status"] == "restart_scheduled"
    assert supervisor.calls == []
    assert len(context.after_response) == 1
    context.after_response.pop()()
    assert supervisor.calls == [("restart", "api")]


def test_event_log_is_newest_first_paged_and_kind_filtered(tmp_path) -> None:
    context, _ = _context(tmp_path)
    context.event_log.append_note("one", {"value": 1})
    context.event_log.append_alert("two", {"side": "Long"})
    context.event_log.append_note("three", {"value": 3})
    status, body = _request(context, "/api/v1/events?page=1&page_size=2&kind=note")
    assert status == 200
    assert body["total"] == 2
    assert [row["kind"] for row in body["events"]] == ["note", "note"]
    assert body["events"][0]["seq"] > body["events"][1]["seq"]
    assert body["has_more"] is False


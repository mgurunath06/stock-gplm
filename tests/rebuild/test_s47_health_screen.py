from __future__ import annotations

from datetime import date, datetime, timezone
import json

from stock_gplm.app.api.auth import TokenStore
from stock_gplm.app.api.handlers import ApiContext, handle
from stock_gplm.app.eventlog import EventLog


class _Supervisor:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def status(self) -> dict[str, dict[str, object]]:
        return {
            name: {
                "state": "running",
                "pid": 200 + index,
                "started_at": "2026-11-30T02:30:00+00:00",
                "updated_at": "2026-11-30T05:59:00+00:00",
            }
            for index, name in enumerate(("receiver", "engine", "api", "research"))
        }

    def start(self, name: str):
        self.calls.append(("start", name))
        return {"state": "running"}

    def stop(self, name: str):
        self.calls.append(("stop", name))
        return {"state": "stopped"}

    def restart(self, name: str):
        self.calls.append(("restart", name))
        return {"state": "running"}


def _context(tmp_path):
    log = EventLog(tmp_path / "events.sqlite3")
    tokens = TokenStore(tmp_path / "tokens.json")
    token, device = tokens.create("Pixel")
    supervisor = _Supervisor()
    context = ApiContext(
        event_log=log,
        strategy_library=object(),
        token_store=tokens,
        today=date(2026, 11, 30),
        clock=lambda: datetime(2026, 11, 30, 6, 0, tzinfo=timezone.utc),
        supervisor_client=supervisor,
    )
    return context, supervisor, token, device


def _request(context, token: str, path: str, method: str = "GET", body=None, key: str | None = None):
    headers = {"Authorization": f"Bearer {token}"}
    if key:
        headers["Idempotency-Key"] = key
    status, response_headers, raw = handle(
        {
            "method": method,
            "path": path,
            "headers": headers,
            "body": json.dumps(body or {}).encode("utf-8"),
        },
        context,
    )
    return status, json.loads(raw.decode("utf-8")) if isinstance(raw, bytes) else raw


def test_health_route_has_every_phone_field_and_missing_trading_days(tmp_path) -> None:
    context, _, token, device = _context(tmp_path)
    context.event_log.append_note("ready", {
        "record_type": "readiness",
        "date": "2026-11-30",
        "state": "red",
        "updated_at": "2026-11-30T09:16:10+05:30",
        "states": {
            "SERVICE_UP": {"status": "green", "green_at": "2026-11-30T08:31:00+05:30", "message": "up"},
            "AUTHENTICATED": {"status": "red", "needs_owner": True, "message": "Shoonya sign-in needed"},
            "SUBSCRIBED": {"status": "amber", "message": "waiting"},
            "FIRST_DATA_RECEIVED": {"status": "green", "green_at": "2026-11-30T09:16:01+05:30", "message": "data"},
        },
    })
    for process in ("receiver", "engine", "api", "research"):
        context.event_log.append_note(f"heartbeat-{process}", {
            "record_type": "process_heartbeat", "process": process,
            "at": "2026-11-30T05:59:00+00:00",
        })
    context.event_log.append_note("collector", {
        "record_type": "collector_status", "state": "needs_owner",
        "updated_at": "2026-11-30T05:58:00+00:00", "last_exit_code": 78,
        "last_bar_time": "2026-11-30T11:28:00+05:30",
    })
    context.event_log.append_note("storage", {
        "record_type": "storage_status",
        "pc": {"used_percent": 81}, "oracle": {"used_percent": 91},
        "minute_files": {"missing": ["SBIN"]},
        "last_backup_time": "2026-11-27T06:00:00+00:00",
    })

    status, body = _request(context, token, "/api/v1/health")

    assert status == 200
    assert body["current_device_id"] == device["id"]
    assert len(body["readiness"]["days"]) == 10
    assert body["readiness"]["days"][0]["steps"]["AUTHENTICATED"]["needs_owner"] is True
    assert body["readiness"]["days"][1]["missing"] is True
    assert {row["name"] for row in body["processes"]} == {"receiver", "engine", "api", "research"}
    assert all("last_heartbeat_age_seconds" in row for row in body["processes"])
    assert body["collector"]["auth_error"] is True
    assert body["collector"]["last_bar_time"]
    assert body["storage"]["minute_files"]["missing"] == ["SBIN"]
    assert {warning["level"] for warning in body["storage"]["warnings"]} == {"amber", "red"}
    assert body["paired_devices"][0]["last_seen"] is not None


def test_restart_requires_confirmation_is_audited_and_unknown_process_is_refused(tmp_path) -> None:
    context, supervisor, token, _ = _context(tmp_path)
    status, pending = _request(context, token, "/api/v1/processes/engine/restart", "POST", key="restart-request")
    assert status == 202
    assert supervisor.calls == []

    status, result = _request(
        context, token,
        f"/api/v1/confirmations/{pending['confirmation_id']}/confirm",
        "POST", key="restart-confirm",
    )
    assert status == 200 and result["ok"] is True
    assert supervisor.calls == [("restart", "engine")]
    audits = [event.payload for event in context.event_log.tail(0) if event.kind == "audit"]
    assert any(row.get("action") == "process_control" and row.get("result") == "confirmed" for row in audits)

    status, refused = _request(context, token, "/api/v1/processes/not-real/restart", "POST")
    assert status == 400 and "unknown process" in refused["error"]
    assert supervisor.calls == [("restart", "engine")]


def test_api_restart_responds_before_restart_and_revoke_still_requires_confirmation(tmp_path) -> None:
    context, supervisor, token, device = _context(tmp_path)
    _, pending = _request(context, token, "/api/v1/processes/api/restart", "POST", key="api-request")
    status, result = _request(
        context, token,
        f"/api/v1/confirmations/{pending['confirmation_id']}/confirm",
        "POST", key="api-confirm",
    )
    assert status == 200 and result["status"] == "restart_scheduled"
    assert supervisor.calls == []
    context.after_response.pop()()
    assert supervisor.calls == [("restart", "api")]

    status, revoke = _request(
        context, token, f"/api/v1/devices/{device['id']}/revoke", "POST", key="revoke-request"
    )
    assert status == 202
    assert context.token_store.verify_identity(token) == device["id"]
    status, revoked = _request(
        context, token,
        f"/api/v1/confirmations/{revoke['confirmation_id']}/confirm",
        "POST", key="revoke-confirm",
    )
    assert status == 200 and revoked["revoked"] is True
    assert context.token_store.verify_identity(token) is None

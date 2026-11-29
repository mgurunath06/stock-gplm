from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from stock_gplm.app.api.handlers import ApiContext, handle
from stock_gplm.app.api.worker import _phone_note
from stock_gplm.app.notify_ntfy import build_payload


class MemoryLog:
    def __init__(self) -> None:
        self.events = []

    def tail(self, since=0, *, limit=None):
        rows = [event for event in self.events if event.seq > since]
        return rows if limit is None else rows[:limit]

    def _append_event(self, kind, payload):
        event = SimpleNamespace(
            seq=len(self.events) + 1,
            kind=kind,
            created_at=datetime.now(timezone.utc).isoformat(),
            payload=dict(payload),
        )
        self.events.append(event)
        return event.seq

    def append_note(self, key, payload):
        if any(event.kind == "note" and event.payload.get("key") == key for event in self.events):
            return None
        return self._append_event("note", {"key": key, "payload": dict(payload)})


class Tokens:
    def verify_identity(self, token):
        return "phone" if token == "device-token" else None


def context(now):
    return ApiContext(
        event_log=MemoryLog(),
        strategy_library=SimpleNamespace(),
        token_store=Tokens(),
        clock=lambda: now[0],
    )


def post(ctx, path, *, body=None, key=None):
    headers = {"Authorization": "Bearer device-token"}
    if key:
        headers["Idempotency-Key"] = key
    status, _, raw = handle({"method": "POST", "path": path, "headers": headers, "body": body or {}}, ctx)
    return status, json.loads(raw)


def test_worker_signal_note_has_phone_fields_without_token():
    note = _phone_note(
        {"kind": "SETUP", "key": "signal-7", "symbol": "SBIN", "strategy": "owner-ema",
         "version": 3, "device_token": "must-not-leak"},
        {},
        7,
    )
    payload = build_payload(note)
    assert payload["extras"] == {
        "kind": "setup", "signal_id": "signal-7", "symbol": "SBIN",
        "strategy_id": "owner-ema", "strategy_version": "3",
    }
    assert "token" not in json.dumps(payload).lower()


def test_taken_waits_for_confirmation_and_same_key_replays_once():
    now = [datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)]
    ctx = context(now)
    status, pending = post(ctx, "/api/v1/signals/signal-7/taken", key="request-1")
    assert status == 202
    assert not [event for event in ctx.event_log.events if event.kind == "note"]

    path = f"/api/v1/confirmations/{pending['confirmation_id']}/confirm"
    first = post(ctx, path, key="confirm-1")
    second = post(ctx, path, key="confirm-1")
    assert first == second
    journals = [event for event in ctx.event_log.events if event.kind == "note"
                and event.payload.get("key") == "owner-journal|signal-7|took"]
    assert len(journals) == 1


def test_expired_confirmation_is_refused():
    now = [datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)]
    ctx = context(now)
    _, pending = post(ctx, "/api/v1/signals/signal-8/taken")
    now[0] += timedelta(minutes=2)
    status, body = post(ctx, f"/api/v1/confirmations/{pending['confirmation_id']}/confirm")
    assert status == 410
    assert body["error"] == "confirmation_expired"


@pytest.mark.parametrize("decision", ["keep-paused", "resume"])
def test_drift_decisions_are_confirmed_and_audited(monkeypatch, decision):
    now = [datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)]
    ctx = context(now)
    monkeypatch.setattr("stock_gplm.app.api.handlers.approve_recovery", lambda *args, **kwargs: True)
    status, pending = post(
        ctx,
        f"/api/v1/drift/drift-4/{decision}",
        body={"strategy_id": "owner-ema", "version": "3"},
    )
    assert status == 202
    assert not [event for event in ctx.event_log.events if event.kind == "note"]
    status, _ = post(ctx, f"/api/v1/confirmations/{pending['confirmation_id']}/confirm")
    assert status == 200
    assert any(event.kind == "audit" and event.payload.get("result") == "confirmed"
               for event in ctx.event_log.events)

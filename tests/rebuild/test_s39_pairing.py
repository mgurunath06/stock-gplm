from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

from stock_gplm.app.api.auth import TokenStore
from stock_gplm.app.api.handlers import ApiContext, handle


class _EventLog:
    def __init__(self) -> None:
        self.events = []

    def tail(self, since: int):
        return [event for event in self.events if event.seq > since]

    def _append_event(self, kind: str, payload: dict):
        event = SimpleNamespace(
            seq=len(self.events) + 1,
            kind=kind,
            payload=payload,
            created_at="2026-11-30T08:00:00+00:00",
        )
        self.events.append(event)
        return event

    def append_note(self, key: str, payload: dict):
        if any(event.kind == "note" and event.payload.get("key") == key for event in self.events):
            return None
        return self._append_event("note", {"key": key, "payload": payload})


def _json(response):
    return response[0], json.loads(response[2].decode("utf-8"))


def _request(method: str, path: str, token: str | None = None, body: dict | None = None, **extra):
    headers = {"Host": "pc.tailnet.ts.net:8766"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return {
        "method": method,
        "path": path,
        "headers": headers,
        "body": json.dumps(body or {}).encode("utf-8"),
        **extra,
    }


def test_pairing_is_single_use_hashed_and_expires(tmp_path):
    store = TokenStore(tmp_path / "tokens.json")
    now = datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc)
    pairing = store.create_pairing_code(now=now)
    exchanged = store.exchange_pairing_code(pairing["code"], "Pixel", now=now + timedelta(minutes=1))
    assert exchanged is not None
    token, device = exchanged
    document = json.loads((tmp_path / "tokens.json").read_text(encoding="utf-8"))
    assert token not in (tmp_path / "tokens.json").read_text(encoding="utf-8")
    assert document["tokens"][0]["hash"] and document["tokens"][0]["salt"]
    assert device["name"] == "Pixel"
    assert store.exchange_pairing_code(pairing["code"], "Again", now=now + timedelta(minutes=2)) is None

    expired = store.create_pairing_code(now=now)
    assert store.exchange_pairing_code(expired["code"], "Late", now=now + timedelta(minutes=10)) is None
    assert store.exchange_pairing_code("WRONG234", "Wrong", now=now) is None


def test_pair_route_rate_limit_qr_and_confirmed_revoke(tmp_path):
    store = TokenStore(tmp_path / "tokens.json")
    owner_token, _ = store.create("Browser")
    clock = [datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc)]
    log = _EventLog()
    context = ApiContext(
        event_log=log,
        strategy_library=object(),
        token_store=store,
        clock=lambda: clock[0],
        public_base_url="http://127.0.0.1:8766",
    )

    status, created = _json(handle(_request("POST", "/api/v1/pairing-code", owner_token), context))
    assert status == 201
    assert created["payload"] == {
        "v": 1,
        "api": "http://pc.tailnet.ts.net:8766",
        "code": created["code"],
        "name": "Stock GPLM",
    }
    assert json.loads(created["qr_payload"]) == created["payload"]

    status, paired = _json(handle(_request(
        "POST", "/api/v1/pair", body={"code": created["code"], "device_name": "Pixel"},
        remote_addr="100.64.0.2",
    ), context))
    assert status == 201
    phone_token = paired["token"]
    phone_id = paired["device"]["id"]
    assert phone_token not in (tmp_path / "tokens.json").read_text(encoding="utf-8")
    assert _json(handle(_request("POST", "/api/v1/pair", body={
        "code": created["code"], "device_name": "Replay"
    }, remote_addr="100.64.0.3"), context))[0] == 401

    for attempt in range(5):
        assert _json(handle(_request("POST", "/api/v1/pair", body={
            "code": f"WRONG{attempt}", "device_name": "Guess"
        }, remote_addr="100.64.0.9"), context))[0] == 401
    assert _json(handle(_request("POST", "/api/v1/pair", body={
        "code": "WRONG6", "device_name": "Guess"
    }, remote_addr="100.64.0.9"), context))[0] == 429

    status, pending = _json(handle(_request(
        "POST", f"/api/v1/devices/{phone_id}/revoke", phone_token
    ), context))
    assert status == 202
    status, result = _json(handle(_request(
        "POST", f"/api/v1/confirmations/{pending['confirmation_id']}/confirm", phone_token
    ), context))
    assert status == 200 and result["revoked"] is True

    assert _json(handle(_request("GET", "/api/v1/signals", phone_token), context))[0] == 401
    assert _json(handle(_request("POST", "/api/v1/processes/api/start", phone_token), context))[0] == 401
    assert _json(handle(_request("GET", "/api/v1/events", phone_token), context))[0] == 401
    audits = [event.payload for event in log.events if event.kind == "audit"]
    assert any(row.get("action") == "device_pair" and row.get("result") == "paired" for row in audits)
    assert any(row.get("action") == "device_revoke" and row.get("result") == "confirmed" for row in audits)

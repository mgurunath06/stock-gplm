from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from stock_gplm.app.api.auth import TokenStore
from stock_gplm.app.api.handlers import ApiContext, handle
from stock_gplm.app.api.worker import ApiWorker, _completed_ema20
from stock_gplm.app.eventlog import Bar, EventLog, Signal


TODAY = date(2026, 11, 29)


class FakeLibrary:
    def __init__(self) -> None:
        self.item = SimpleNamespace(version=3, state="Active", doc={"name": "owner-ema"}, direction="long",
                                    timeframes=["15m"], sha256="0" * 64)  # S37 list fields

    def load(self, record: bool = False):
        assert record is False
        return SimpleNamespace(strategies={"owner-ema": self.item})

    def state(self):
        return {"strategies": {"owner-ema": {"transitions": [{"to_state": "Active", "effective_from_bar": "2026-11-29T09:15"}]}}}


@pytest.fixture
def api(tmp_path: Path):
    log = EventLog(tmp_path / "events.sqlite3")
    log.append_bar(Bar("RELIANCE", "2026-11-29T09:15:00+05:30", 100, 102, 99, 101, 50,
                       "stream", "2026-11-29T09:16:00+05:30"))
    log.append_signal(Signal("owner-ema", "3", "RELIANCE", "15m", "2026-11-29T09:15:00+05:30", {
        "direction": "long", "strategy_state": "Active", "state": "OPEN",
    }))
    key = "owner-ema|3|RELIANCE|15m|2026-11-29T09:15:00+05:30"
    log.append_trace(key, {"conditions": [], "first_failing_condition": None})
    log.append_alert(key, {"key": key, "strategy": "owner-ema", "version": "3", "symbol": "RELIANCE",
                           "timeframe": "15m", "bar_time": "2026-11-29T09:15:00+05:30",
                           "direction": "long", "strategy_state": "Active", "state": "OPEN"})
    log.append_outcome(key, {"strategy_id": "owner-ema", "strategy_version": "3", "symbol": "RELIANCE",
                             "net_return_pct": 1.25, "r_multiple": 0.5})
    log.set_process_status("engine", {"state": "running", "pid": 123})
    log.append_note("ready", {"record_type": "readiness", "kind": "READINESS", "status": "SUBSCRIBED"})
    store = TokenStore(tmp_path / "tokens.json")
    token, _record = store.create("test phone")
    context = ApiContext(log, FakeLibrary(), store, TODAY)  # type: ignore[arg-type]
    yield context, token, tmp_path
    log.close()


def call(context: ApiContext, token: str, path: str):
    status, headers, body = handle({"method": "GET", "path": path,
                                    "headers": {"Authorization": f"Bearer {token}"}}, context)
    payload = b"".join(body) if not isinstance(body, bytes) else body
    return status, headers, json.loads(payload) if headers["Content-Type"].startswith("application/json") else payload


@pytest.mark.parametrize(
    ("path", "top_key"),
    [
        ("/api/v1/health", "status"),
        ("/api/v1/signals?tf=15m&side=long&strategy=owner-ema&state=Active", "signals"),
        ("/api/v1/stocks/reliance", "symbol"),
        ("/api/v1/strategies", "strategies"),
        ("/api/v1/processes", "processes"),
        ("/api/v1/why?symbol=RELIANCE&tf=15m&strategy=owner-ema&bar=2026-11-29T09:15:00%2B05:30", "trace"),
    ],
)
def test_read_contracts(api, path: str, top_key: str):
    context, token, _tmp_path = api
    status, headers, payload = call(context, token, path)
    assert status == 200
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    assert top_key in payload
    if top_key == "signals":
        assert payload["signals"][0]["strategy"] == "owner-ema"
    elif top_key == "symbol":
        assert payload["latest_candles"] and payload["fires"] and payload["paper_trades"]
    elif top_key == "strategies":
        assert payload["strategies"][0]["paper"]["closed"] == 1
        assert payload["strategies"][0]["last_transition"]["to_state"] == "Active"
    elif top_key == "processes":
        assert payload["processes"][0]["process"] == "engine"
        assert payload["oracle_readiness"]["status"] == "SUBSCRIBED"


def test_sse_yields_only_events_after_since(api):
    context, token, _tmp_path = api
    since = context.event_log.tail(0)[-2].seq
    status, headers, body = handle({"method": "GET", "path": f"/api/v1/events?since={since}",
                                    "headers": {"Authorization": f"Bearer {token}"}}, context)
    wire = b"".join(body).decode("utf-8")  # type: ignore[arg-type]
    assert status == 200
    assert headers["Content-Type"].startswith("text/event-stream")
    assert f"id: {since + 1}" in wire
    assert f"id: {since}" not in wire


def test_api_is_read_only(api):
    context, token, _tmp_path = api
    status, headers, body = handle({"method": "POST", "path": "/api/v1/health",
                                    "headers": {"Authorization": f"Bearer {token}"}}, context)
    assert status == 405
    assert headers["Allow"] == "GET"
    assert json.loads(body)["error"] == "method_not_allowed"


def test_unknown_revoked_and_valid_tokens(api):
    context, token, _tmp_path = api
    assert call(context, "missing.token", "/api/v1/health")[0] == 401
    assert call(context, token, "/api/v1/health")[0] == 200
    token_id = token.split(".", 1)[0]
    assert context.token_store.revoke(token_id)
    assert call(context, token, "/api/v1/health")[0] == 401


def test_tokens_are_never_stored_in_clear(api):
    context, token, tmp_path = api
    raw = (tmp_path / "tokens.json").read_text(encoding="utf-8")
    assert token not in raw
    assert token.split(".", 1)[1] not in raw
    record = json.loads(raw)["tokens"][0]
    assert {"id", "name", "created", "last_used", "revoked", "salt", "hash"} <= record.keys()


class CaptureNotifier:
    def __init__(self) -> None:
        self.notes: list[dict] = []

    def publish(self, note):
        self.notes.append(dict(note))
        return True


def test_notifier_guards_and_persisted_cursor(tmp_path: Path):
    log = EventLog(tmp_path / "events.sqlite3")
    log.append_note("shadow", {"kind": "SETUP", "strategy": "shadow", "version": "1",
                               "strategy_states": ["Shadow"], "catch_up": False})
    log.append_note("drift", {"record_type": "drift_status", "action": "muted", "strategy_id": "muted",
                              "strategy_version": "2", "muted": True, "outcome_seq": 1})
    log.append_note("muted", {"kind": "SETUP", "strategy": "muted", "version": "2",
                              "strategy_states": ["Active"], "catch_up": False})
    log.append_note("catchup", {"kind": "SETUP", "strategy": "catch", "version": "1",
                                "strategy_states": ["Active"], "catch_up": True})
    log.append_note("active", {"kind": "SETUP", "strategy": "live", "version": "1",
                               "strategy_states": ["Active"], "catch_up": False})
    cursor = tmp_path / "cursor.json"
    first = CaptureNotifier()
    assert ApiWorker(log, cursor, first).process_once()["published"] == 1  # type: ignore[arg-type]
    assert [note["strategy"] for note in first.notes] == ["live"]
    second = CaptureNotifier()
    assert ApiWorker(log, cursor, second).process_once()["published"] == 0  # type: ignore[arg-type]
    assert second.notes == []
    log.close()


def test_alert_timeframe_ema20_uses_completed_candles():
    start = datetime(2026, 11, 29, 9, 15, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    rows = [{"minute_start": (start + timedelta(minutes=index)).isoformat(), "close": 100 + index}
            for index in range(30)]
    ema = _completed_ema20(rows, "15m")
    assert ema[rows[13]["minute_start"]] is None
    assert ema[rows[14]["minute_start"]] == 114.0
    assert ema[rows[28]["minute_start"]] == 114.0
    assert ema[rows[29]["minute_start"]] == pytest.approx((2 / 21) * 129 + (19 / 21) * 114)


def test_openapi_parses_and_lists_every_route():
    path = Path(__file__).parents[2] / "src" / "stock_gplm" / "app" / "api" / "openapi.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["openapi"] == "3.1.0"
    assert set(document["paths"]) >= {  # S29 adds the write routes
        "/docs", "/openapi.json", "/api/v1/health", "/api/v1/signals",
        "/api/v1/stocks/{symbol}", "/api/v1/strategies", "/api/v1/processes",
        "/api/v1/why", "/api/v1/events",
    }

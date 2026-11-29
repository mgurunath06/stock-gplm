from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from stock_gplm.app.api.handlers import ApiContext, handle
from stock_gplm.app.eventlog import Event


class FakeTokenStore:
    def verify_identity(self, token: str) -> str | None:
        return "phone" if token == "token" else None

    def devices(self) -> list[dict[str, Any]]:
        return []


class FakeEventLog:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.events: list[Event] = []

    def tail(self, since: int = 0, *, limit: int | None = None) -> list[Event]:
        rows = [event for event in self.events if event.seq > since]
        return rows if limit is None else rows[:limit]

    def _append_event(self, kind: str, payload: dict[str, Any]) -> int:
        seq = len(self.events) + 1
        self.events.append(Event(seq, kind, datetime.now(timezone.utc).isoformat(), payload))
        return seq

    def append_note(self, key: str, payload: dict[str, Any]) -> int | None:
        if any(event.kind == "note" and event.payload.get("key") == key for event in self.events):
            return None
        return self._append_event("note", {"key": key, "payload": payload})


@dataclass
class FakeStrategy:
    id: str
    state: str
    version: int = 1
    sha256: str = "a" * 64
    direction: str = "Long"
    timeframes: list[str] | None = None
    doc: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        self.timeframes = self.timeframes or ["15m"]
        self.doc = self.doc or {"id": self.id, "name": self.id, "entry": "close > ema(close, 20)"}


class FakeTransition:
    def __init__(self, state: str, effective: str, reason: str) -> None:
        self.state = state
        self.effective = effective
        self.reason = reason

    def as_dict(self) -> dict[str, Any]:
        return {"to_state": self.state, "effective_from_bar": self.effective, "reason": self.reason}


class FakeLibrary:
    def __init__(self) -> None:
        self.strategies = {
            "promote": FakeStrategy("promote", "Backtested"),
            "shadow": FakeStrategy("shadow", "Shadow"),
        }
        self.transitions: list[dict[str, Any]] = []

    def load(self, *, record: bool = False) -> SimpleNamespace:
        return SimpleNamespace(strategies=self.strategies)

    def state(self) -> dict[str, Any]:
        return {"strategies": {key: {"transitions": []} for key in self.strategies}}

    def transition(
        self,
        strategy_id: str,
        target_state: str,
        *,
        effective_from_bar: str,
        actor: str,
        reason: str,
        version: int,
    ) -> FakeTransition:
        row = {
            "strategy_id": strategy_id,
            "to_state": target_state,
            "effective_from_bar": effective_from_bar,
            "actor": actor,
            "reason": reason,
            "version": version,
        }
        self.transitions.append(row)
        self.strategies[strategy_id].state = target_state
        return FakeTransition(target_state, effective_from_bar, reason)


class FakeUniverse:
    def effective_universe(self, day: str) -> list[str]:
        assert day == "2026-11-30"
        return ["RELIANCE", "HDFCBANK", "TCS"]


def request(context: ApiContext, method: str, path: str, body: dict[str, Any] | None = None):
    status, _headers, raw = handle(
        {
            "method": method,
            "path": path,
            "headers": {"Authorization": "Bearer token", "Idempotency-Key": f"{method}-{path}-{len(context.event_log.tail(0))}"},
            "body": body or {},
        },
        context,
    )
    return status, json.loads(raw.decode("utf-8"))


def context(tmp_path: Path) -> ApiContext:
    evidence = {
        "strategy_id": "promote",
        "version": 1,
        "state": "Backtested",
        "gate_complete": True,
        "bh_verdict": True,
        "economic_verdict": True,
        "trades": 42,
        "average_net_r": 0.18,
        "profit_factor": 1.43,
        "null_test_result": True,
    }
    return ApiContext(
        event_log=FakeEventLog(tmp_path),  # type: ignore[arg-type]
        strategy_library=FakeLibrary(),  # type: ignore[arg-type]
        token_store=FakeTokenStore(),  # type: ignore[arg-type]
        today=date(2026, 11, 30),
        clock=lambda: datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc),
        recommendation_provider=lambda: [evidence],
        universe=FakeUniverse(),
    )


def test_promote_waits_for_confirmation_then_audits_reason_and_next_candle(tmp_path: Path) -> None:
    ctx = context(tmp_path)
    library: FakeLibrary = ctx.strategy_library  # type: ignore[assignment]

    status, pending = request(
        ctx,
        "POST",
        "/api/v1/recommendations/promote/apply",
        {"reason": "Owner accepts the evidence"},
    )
    assert status == 202
    assert library.strategies["promote"].state == "Backtested"
    assert library.transitions == []

    status, result = request(
        ctx,
        "POST",
        f"/api/v1/confirmations/{pending['confirmation_id']}/confirm",
    )
    assert status == 200
    assert result["transition"]["to_state"] == "Shadow"
    assert result["transition"]["effective_from_bar"] == "2026-11-30T15:31+05:30"
    assert library.strategies["promote"].state == "Shadow"
    assert "Owner reason: Owner accepts the evidence" in library.transitions[0]["reason"]
    confirmed = [event for event in ctx.event_log.tail(0) if event.kind == "audit" and event.payload.get("result") == "confirmed"]
    assert confirmed[-1].payload["args"]["owner_reason"] == "Owner accepts the evidence"


def test_shadow_alert_enable_is_refused_and_short_reasons_create_no_confirmation(tmp_path: Path) -> None:
    ctx = context(tmp_path)
    status, body = request(
        ctx,
        "POST",
        "/api/v1/strategies/shadow/alerts",
        {"enabled": True, "reason": "Enable phone alerts"},
    )
    assert status == 400
    assert "only Active" in body["error"]

    status, body = request(
        ctx,
        "POST",
        "/api/v1/strategies/promote/state",
        {"to_state": "Paused", "reason": "x"},
    )
    assert status == 400
    assert body["error"] == "reason must be at least 3 characters"


def test_universe_route_returns_configured_local_symbols(tmp_path: Path) -> None:
    status, body = request(context(tmp_path), "GET", "/api/v1/universe")
    assert status == 200
    assert body == {"date": "2026-11-30", "symbols": ["RELIANCE", "HDFCBANK", "TCS"]}

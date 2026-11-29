from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from urllib.parse import urlsplit

from stock_gplm.app import cli
from stock_gplm.app.api.handlers import ApiContext, handle
from stock_gplm.app.eventlog import EventLog


class Tokens:
    def verify_identity(self, token: str) -> str | None:
        return "phone-1" if token == "good" else None


@dataclass
class Record:
    strategy_id: str
    to_state: str
    effective: str
    actor: str
    reason: str

    def as_dict(self) -> dict[str, str]:
        return {
            "strategy_id": self.strategy_id,
            "to_state": self.to_state,
            "effective": self.effective,
            "actor": self.actor,
            "reason": self.reason,
        }


class Library:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, str, str]] = []

    def transition(self, strategy_id: str, to_state: str, *, effective_from_bar: str,
                   actor: str, reason: str) -> Record:
        if to_state == "Draft":
            raise ValueError("illegal transition Active -> Draft")
        self.calls.append((strategy_id, to_state, effective_from_bar, actor, reason))
        return Record(strategy_id, to_state, effective_from_bar, actor, reason)


class Supervisor:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def restart(self, name: str) -> dict[str, dict[str, str]]:
        self.calls.append(("restart", name))
        return {name: {"state": "running"}}

    def stop(self, name: str) -> dict[str, dict[str, str]]:
        self.calls.append(("stop", name))
        return {name: {"state": "stopped"}}

    def start(self, name: str) -> dict[str, dict[str, str]]:
        self.calls.append(("start", name))
        return {name: {"state": "running"}}


class Notifier:
    def __init__(self) -> None:
        self.notes: list[dict[str, str]] = []

    def publish(self, note: dict[str, str]) -> bool:
        self.notes.append(note)
        return True


def request(context: ApiContext, method: str, path: str, body: dict | None = None,
            headers: dict[str, str] | None = None) -> tuple[int, dict]:
    all_headers = {"Authorization": "Bearer good"}
    all_headers.update(headers or {})
    status, _response_headers, raw = handle({
        "method": method,
        "path": path,
        "headers": all_headers,
        "body": body or {},
    }, context)
    return status, json.loads(raw.decode("utf-8"))


def make_context(tmp_path: Path) -> tuple[ApiContext, list[datetime], Library, Supervisor, Notifier]:
    now = [datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)]
    library = Library()
    supervisor = Supervisor()
    notifier = Notifier()
    context = ApiContext(
        EventLog(tmp_path / "events.sqlite3"),
        library,  # type: ignore[arg-type]
        Tokens(),  # type: ignore[arg-type]
        clock=lambda: now[0],
        supervisor_client=supervisor,
        notifier=notifier,
        public_base_url="https://pc.tail.test",
        allowed_origins=("https://pc.tail.test",),
    )
    return context, now, library, supervisor, notifier


def test_confirmation_executes_once_and_ntfy_url_confirms(tmp_path: Path) -> None:
    context, _now, library, _supervisor, notifier = make_context(tmp_path)
    status, pending = request(context, "POST", "/api/v1/strategies/ema/state", {
        "to_state": "Active", "reason": "owner approved",
    })
    assert status == 202 and not library.calls
    assert notifier.notes and "method=POST" in notifier.notes[0]["actions"]

    parsed = urlsplit(notifier.notes[0]["confirm_url"])
    status, result = request(context, "POST", parsed.path + "?" + parsed.query,
                             headers={"Authorization": ""})
    assert status == 200 and result["ok"] is True
    assert len(library.calls) == 1 and library.calls[0][3] == "owner"
    assert library.calls[0][2] == "2026-11-29T15:31"
    assert request(context, "POST", parsed.path + "?" + parsed.query,
                   headers={"Authorization": ""})[0] == 410
    assert len(library.calls) == 1


def test_confirmation_expires_after_two_minutes_and_cli_approves(tmp_path: Path, capsys) -> None:
    context, now, library, _supervisor, _notifier = make_context(tmp_path)
    _status, pending = request(context, "POST", "/api/v1/strategies/ema/state", {
        "to_state": "Active", "reason": "owner approved",
    })
    confirmation_id = pending["confirmation_id"]
    now[0] += timedelta(minutes=2)
    assert request(context, "POST", f"/api/v1/confirmations/{confirmation_id}/confirm")[0] == 410
    assert not library.calls

    _status, pending = request(context, "POST", "/api/v1/strategies/ema/state", {
        "to_state": "Active", "reason": "owner approved",
    })
    assert cli.main(["pending", "--json"], api_context=context) == 0
    assert pending["confirmation_id"] in capsys.readouterr().out
    assert cli.main(["approve", pending["confirmation_id"]], api_context=context) == 0
    assert "confirmed" in capsys.readouterr().out
    assert len(library.calls) == 1


def test_took_is_once_idempotency_replays_and_every_write_is_audited(tmp_path: Path) -> None:
    context, _now, _library, _supervisor, _notifier = make_context(tmp_path)
    first = request(context, "POST", "/api/v1/signals/signal-1/took", {"note": "yes"})
    second = request(context, "POST", "/api/v1/signals/signal-1/took", {"note": "changed"})
    assert first[1]["result"] == "recorded"
    assert second[1]["result"] == "already_recorded"
    journal = [event for event in context.event_log.tail(0)
               if event.kind == "note" and event.payload.get("payload", {}).get("record_type") == "owner_signal_journal"]
    assert len(journal) == 1

    headers = {"Idempotency-Key": "same-write"}
    first = request(context, "POST", "/api/v1/processes/api/restart", headers=headers)
    second = request(context, "POST", "/api/v1/processes/engine/stop", headers=headers)
    assert first == second
    confirm_path = f"/api/v1/confirmations/{first[1]['confirmation_id']}/confirm"
    confirmed = request(context, "POST", confirm_path, headers={"Idempotency-Key": "same-confirm"})
    assert confirmed[0] == 200
    assert request(context, "POST", confirm_path, headers={"Idempotency-Key": "same-confirm"}) == confirmed
    requested = [event for event in context.event_log.tail(0)
                 if event.kind == "audit" and event.payload.get("result") == "requested"]
    assert len(requested) == 1
    audits = [event for event in context.event_log.tail(0) if event.kind == "audit"]
    assert len(audits) >= 5


def test_browser_writes_require_matching_csrf_and_foreign_origin_is_forbidden(tmp_path: Path) -> None:
    context, _now, _library, _supervisor, _notifier = make_context(tmp_path)
    origin = {"Origin": "https://pc.tail.test", "Host": "pc.tail.test"}
    assert request(context, "POST", "/api/v1/signals/a/skip", headers=origin)[0] == 403
    status, csrf = request(context, "GET", "/api/v1/csrf", headers=origin)
    assert status == 200
    assert request(context, "POST", "/api/v1/signals/a/skip",
                   headers={**origin, "X-CSRF-Token": "wrong"})[0] == 403
    assert request(context, "POST", "/api/v1/signals/a/skip",
                   headers={**origin, "X-CSRF-Token": csrf["csrf_token"]})[0] == 200
    assert request(context, "GET", "/api/v1/csrf",
                   headers={"Origin": "https://foreign.test", "Host": "pc.tail.test"})[0] == 403


def test_illegal_transition_reason_and_process_confirmation(tmp_path: Path) -> None:
    context, _now, _library, supervisor, _notifier = make_context(tmp_path)
    _status, pending = request(context, "POST", "/api/v1/strategies/ema/state", {
        "to_state": "Draft", "reason": "bad",
    })
    status, result = request(context, "POST", f"/api/v1/confirmations/{pending['confirmation_id']}/confirm")
    assert status == 400 and "illegal transition" in result["error"]

    _status, pending = request(context, "POST", "/api/v1/processes/api/restart")
    assert not supervisor.calls
    assert request(context, "POST", f"/api/v1/confirmations/{pending['confirmation_id']}/confirm")[0] == 200
    # S37c: restarting the api answers first; the server runs the restart after the response.
    assert not supervisor.calls
    while context.after_response:
        context.after_response.pop(0)()
    assert supervisor.calls == [("restart", "api")]

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

from stock_gplm.app.api.auth import TokenStore
from stock_gplm.app.api.handlers import ApiContext, handle
from stock_gplm.app.eventlog import EventLog, Signal


def _context(tmp_path: Path) -> tuple[ApiContext, str, EventLog]:
    log = EventLog(tmp_path / "events.sqlite3")
    token_store = TokenStore(tmp_path / "tokens.json")
    token, _ = token_store.create("phone")
    context = ApiContext(
        event_log=log,
        strategy_library=SimpleNamespace(),
        token_store=token_store,
        clock=lambda: datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc),
    )
    return context, token, log


def _request(
    context: ApiContext,
    token: str,
    method: str,
    path: str,
    body: dict[str, object] | None = None,
    key: str | None = None,
) -> tuple[int, dict[str, object]]:
    headers = {"Authorization": f"Bearer {token}"}
    if key:
        headers["Idempotency-Key"] = key
    status, _headers, raw = handle(
        {"method": method, "path": path, "headers": headers, "body": body or {}}, context
    )
    assert isinstance(raw, bytes)
    return status, json.loads(raw)


def _alert(key: str, *, state: str, symbol: str, day: str) -> dict[str, object]:
    return {
        "key": key,
        "strategy": "owner-ema",
        "version": "1",
        "strategy_state": state,
        "symbol": symbol,
        "timeframe": "15m",
        "bar_time": f"{day}T09:15:00+05:30",
        "direction": "long",
        "entry": 100.0,
        "stop": 98.0,
        "target": 104.0,
    }


def test_alerts_lists_pushed_and_shadow_with_filters_and_cursor(tmp_path: Path) -> None:
    context, token, log = _context(tmp_path)
    try:
        active_key = "owner-ema|1|RELIANCE|15m|2026-11-30T09:15:00+05:30"
        shadow_key = "owner-ema|1|TCS|15m|2026-11-29T09:15:00+05:30"
        log.append_alert(active_key, _alert(active_key, state="Active", symbol="RELIANCE", day="2026-11-30"))
        log.append_note(active_key, {
            "kind": "SETUP", "key": active_key, "strategy": "owner-ema", "version": "1",
            "strategy_states": ["Active"], "catch_up": False,
        })
        log.append_outcome(active_key, {
            "signal_key": active_key, "exit_reason": "TARGET", "r_multiple": 1.5,
        })
        log.append_alert(shadow_key, _alert(shadow_key, state="Shadow", symbol="TCS", day="2026-11-29"))

        status, first = _request(context, token, "GET", "/api/v1/alerts?kind=signal&limit=1")
        assert status == 200
        assert len(first["alerts"]) == 1
        assert first["has_more"] is True
        cursor = first["next_cursor"]
        status, second = _request(context, token, "GET", f"/api/v1/alerts?kind=signal&limit=1&cursor={cursor}")
        assert status == 200
        combined = first["alerts"] + second["alerts"]
        assert {row["symbol"] for row in combined} == {"RELIANCE", "TCS"}
        active = next(row for row in combined if row["symbol"] == "RELIANCE")
        shadow = next(row for row in combined if row["symbol"] == "TCS")
        assert (active["pushed"], active["shadow"], active["outcome"], active["net_r"]) == (
            True, False, "target", 1.5,
        )
        assert (shadow["pushed"], shadow["shadow"]) == (False, True)

        _, filtered = _request(
            context,
            token,
            "GET",
            "/api/v1/alerts?strategy=owner-ema&symbol=RELIANCE&from=2026-11-30&to=2026-11-30",
        )
        assert [row["symbol"] for row in filtered["alerts"]] == ["RELIANCE"]
    finally:
        log.close()


def test_journal_only_taken_has_outcome_summary_and_confirmed_audited_note(tmp_path: Path) -> None:
    context, token, log = _context(tmp_path)
    try:
        taken_key = "owner-ema|1|SBIN|15m|2026-11-30T09:15:00+05:30"
        skipped_key = "owner-ema|1|TCS|15m|2026-11-30T09:30:00+05:30"
        for key, symbol, minute in ((taken_key, "SBIN", "09:15"), (skipped_key, "TCS", "09:30")):
            log.append_signal(Signal("owner-ema", "1", symbol, "15m", f"2026-11-30T{minute}:00+05:30", {
                "direction": "long", "entry": 100.0,
            }))
        log.append_note(f"owner-journal|{taken_key}|took", {
            "record_type": "owner_signal_journal", "signal_key": taken_key, "action": "took", "note": "",
        })
        log.append_note(f"owner-journal|{skipped_key}|skip", {
            "record_type": "owner_signal_journal", "signal_key": skipped_key, "action": "skip", "note": "no",
        })
        log.append_outcome(taken_key, {
            "signal_key": taken_key, "strategy_id": "owner-ema", "strategy_version": "1",
            "symbol": "SBIN", "direction": "long", "entry_time": "2026-11-30T09:30:00+05:30",
            "entry_price": 100.0, "exit_time": "2026-11-30T10:30:00+05:30", "exit_price": 104.0,
            "exit_reason": "TARGET", "r_multiple": 2.0,
        })

        status, listing = _request(context, token, "GET", "/api/v1/journal")
        assert status == 200
        assert [row["signal_id"] for row in listing["journal"]] == [taken_key]
        assert listing["journal"][0]["net_r"] == 2.0
        assert listing["journal"][0]["holding_seconds"] == 3600
        assert listing["weekly_summary"] == {
            "week_start": "2026-11-30", "trades": 1, "wins": 1, "win_rate": 1.0,
            "average_net_r": 2.0, "best_net_r": 2.0, "worst_net_r": 2.0,
        }

        path = f"/api/v1/journal/{quote(taken_key, safe='')}/note"
        status, pending = _request(context, token, "POST", path, {"note": "Followed the plan"}, "note-request")
        assert status == 202
        assert not any(event.payload.get("payload", {}).get("record_type") == "owner_journal_note"
                       for event in log.tail(0))
        status, _ = _request(
            context, token, "POST", f"/api/v1/confirmations/{pending['confirmation_id']}/confirm", key="note-confirm"
        )
        assert status == 200
        _, updated = _request(context, token, "GET", "/api/v1/journal")
        assert updated["journal"][0]["note"] == "Followed the plan"
        assert any(event.kind == "audit" and event.payload.get("action") == "journal_note"
                   and event.payload.get("result") == "confirmed" for event in log.tail(0))
    finally:
        log.close()

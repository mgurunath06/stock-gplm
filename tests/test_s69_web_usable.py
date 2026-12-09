from __future__ import annotations

from datetime import date, datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace

from stock_gplm.app import s68_information as info
from stock_gplm.app.api.handlers import ApiContext, handle
from stock_gplm.app.api.__main__ import warm_response_cache
from stock_gplm.app.eventlog import Bar, EventLog, Signal
from stock_gplm.app.paper import run_paper_tracker


class Tokens:
    def verify_identity(self, token: str):
        return "owner" if token == "ok" else None

    def devices(self):
        return []


class Library:
    def load(self, *, record: bool = False):
        return SimpleNamespace(strategies={})

    def state(self):
        return {"strategies": {}}


def call(context: ApiContext, path: str):
    status, headers, body = handle({
        "method": "GET", "path": path, "headers": {"Authorization": "Bearer ok"},
    }, context)
    raw = body if isinstance(body, bytes) else b"".join(body)
    return status, headers, raw


def test_fresh_and_stale_event_cursors_catch_up_without_history(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.sqlite3")
    for index in range(700):
        log.append_note(f"n-{index}", {"record_type": "owner_journal_note", "index": index})
    context = ApiContext(log, Library(), Tokens())  # type: ignore[arg-type]
    for since in (0, 1):
        status, _, raw = call(context, f"/api/v1/events?since={since}&wait=0")
        assert status == 200 and len(raw) <= 1024
        assert raw == f"id: {log.max_seq()}\n: caught-up\n\n".encode()
    log.close()


def test_startup_warms_today_and_strategies_singleflight_caches(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.sqlite3")
    context = ApiContext(log, Library(), Tokens(), today=date(2026, 12, 9),
                         readiness_probe=lambda _log, _now: {
                             "status": "green", "state": "ready", "message": "Ready",
                             "reasons": [], "facts": {},
                         })  # type: ignore[arg-type]
    warm_response_cache(context)
    assert {"today?watchlist=nifty200&view=focus", "strategies?"} <= set(
        context.response_cache._values
    )
    log.close()


def test_today_hands_off_sequence_and_uses_trade_open_for_live_numbers(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.sqlite3")
    key = "owner-ema|1|AAA|1m|2026-12-09T09:15:00+05:30"
    log.append_signal(Signal("owner-ema", "1", "AAA", "1m", "2026-12-09T09:15:00+05:30", {
        "direction": "long", "stop": 98, "target": 104,
    }))
    log.append_alert(key, {"key": key, "strategy": "owner-ema", "version": "1", "symbol": "AAA",
                           "timeframe": "1m", "bar_time": "2026-12-09T09:15:00+05:30",
                           "direction": "long", "stop": 98, "target": 104})
    log.append_trade_open(key, {"signal_key": key, "strategy_id": "owner-ema", "symbol": "AAA",
                                "direction": "long", "entry_price": 100,
                                "entry_time": "2026-12-09T09:16:00+05:30", "state": "OPEN"})
    log.append_bar(Bar("AAA", "2026-12-09T09:17:00+05:30", 100, 102, 99, 101, 1,
                       "test", "2026-12-09T09:17:30+05:30"))
    context = ApiContext(log, Library(), Tokens(), today=date(2026, 12, 9),
                         readiness_probe=lambda _log, _now: {
                             "status": "green", "state": "ready", "message": "Ready", "reasons": [],
                             "facts": {"market_hours": True, "bar_age_seconds": 30, "source_active": "kite"},
                         })  # type: ignore[arg-type]
    status, _, raw = call(context, "/api/v1/today?view=all")
    payload = json.loads(raw)
    assert status == 200 and payload["last_event_seq"] == log.max_seq()
    assert payload["signals"][0]["lifecycle"].startswith("Triggered @100.00")
    assert payload["numbers"]["all"]["open"] == 1
    assert payload["numbers"]["all"]["open_live_r"] == 0.5
    log.close()


def test_paper_tracker_records_entry_before_exit_and_result_labels(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.sqlite3")
    key = "owner|1|AAA|1m|2026-12-09T09:15:00+05:30"
    log.append_alert(key, {"key": key, "strategy": "owner", "version": "1", "strategy_state": "Active",
                           "symbol": "AAA", "timeframe": "1m", "bar_time": "2026-12-09T09:15:00+05:30",
                           "direction": "long", "stop": 98, "target": 110})
    log.append_bar(Bar("AAA", "2026-12-09T09:16:00+05:30", 100, 101, 99, 100, 1, "test", "now"))
    assert run_paper_tracker(log, costs={"slippage_bps": 0}) == 0
    opened = log.by_kind(("trade_open",))
    assert len(opened) == 1 and opened[0].payload["payload"]["entry_price"] == 100
    loss_at_target = info.lifecycle_for_row(
        {"entry": 100, "stop": 98, "target": 110, "direction": "long"},
        {"entry_price": 100, "exit_reason": "TARGET", "r_multiple": -0.15}, None,
        datetime.now(timezone.utc),
    )
    assert loss_at_target["lifecycle"] == "Loss -0.15R · Target"
    log.close()


def test_health_is_live_computable_and_pages_encode_s69_rules(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events.sqlite3")
    readiness = {"status": "amber", "state": "degraded", "message": "Cloud fallback",
                 "reasons": [{"status": "amber", "message": "Using cloud"}],
                 "updated_at": "2026-12-09T10:00:00+05:30",
                 "facts": {"bar_age_seconds": 45, "kite_tick_age_seconds": 70,
                           "engine_cursor_lag": 2, "gaps_open": 1}}
    context = ApiContext(log, Library(), Tokens(), today=date(2026, 12, 9),
                         readiness_probe=lambda _log, _now: readiness,
                         storage_probe=lambda: {"h_free_gb": 123.4, "event_log_mb": 9.5,
                                                "stock_gplm_folder_gb": 4.2})  # type: ignore[arg-type]
    status, _, raw = call(context, "/api/v1/health")
    payload = json.loads(raw)
    assert status == 200 and payload["readiness"]["live"] == readiness
    assert payload["storage"]["h_free_gb"] == 123.4 and payload["kite_login"]["url"]

    static = Path(__file__).parents[1] / "src" / "stock_gplm" / "app" / "static"
    today = (static / "today.html").read_text(encoding="utf-8")
    strategies = (static / "strategies.html").read_text(encoding="utf-8")
    health = (static / "health.html").read_text(encoding="utf-8")
    stock = (static / "stock.html").read_text(encoding="utf-8")
    assert "cached.data.date!==istDay()" in today and "Loading today" in today
    assert "Live · Kite" in today and "$('vixCard').hidden=!data.vix?.available" in today
    assert "Focus closed · win" in today and "All open · live" in today
    assert "sourceFilter" in strategies and "state=STATES.reduce" in strategies
    assert "20d net R" in strategies and "row.scoreboard?.last20" in strategies
    assert "Morning readiness" not in health and "Live readiness" in health and "Kite login" in health
    assert "c.words" in stock and "c.expression" not in stock
    for page in (today, strategies, health, stock):
        assert "if(/^data:/m.test(block))relevant=true" in page
    log.close()


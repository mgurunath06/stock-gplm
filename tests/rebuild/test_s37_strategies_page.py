from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

import pytest

from stock_gplm.app.api.handlers import ApiContext, handle
from stock_gplm.app.eventlog import EventLog
from stock_gplm.app.strategy_library import StrategyLibrary


class _Tokens:
    def verify_identity(self, token: str) -> str | None:
        return "fixture-device" if token == "test-token" else None


def _definition(strategy_id: str) -> dict[str, Any]:
    return {
        "contract": "stock-gplm.strategy-def.v1",
        "id": strategy_id,
        "name": f"Fixture {strategy_id}",
        "origin": "USER_DEFINED",
        "direction": "short" if "short" in strategy_id else "long",
        "entry": "close > ema(close, 20)",
        "exit": {"max_hold_bars": 10, "stop_atr": 2.0, "target_atr": 3.0, "trail_atr": None, "when": None},
        "params": {},
        "applicability": {"symbols": ["RELIANCE"], "timeframes": ["15m"], "regimes": ["ALL"]},
        "enabled": True,
    }


@pytest.fixture()
def api(tmp_path: Path) -> tuple[ApiContext, EventLog, StrategyLibrary]:
    shipped = tmp_path / "library"
    shipped.mkdir()
    (shipped / "fixtures.json").write_text(
        json.dumps({"strategies": [_definition("fixture-promote"), _definition("fixture-shadow-short")]}),
        encoding="utf-8",
    )
    writable = tmp_path / "home" / "strategy-library"
    library = StrategyLibrary([shipped], writable)
    library.load()
    library.transition("fixture-promote", "Backtested", effective_from_bar="2026-11-29T10:00+05:30",
                       actor="owner", reason="fixture gate passed")
    library.transition("fixture-shadow-short", "Backtested", effective_from_bar="2026-11-29T10:00+05:30",
                       actor="owner", reason="fixture backtest")
    library.transition("fixture-shadow-short", "Shadow", effective_from_bar="2026-11-29T10:01+05:30",
                       actor="owner", reason="fixture shadow")
    event_log = EventLog(tmp_path / "events.sqlite")
    context = ApiContext(
        event_log,
        library,
        _Tokens(),  # type: ignore[arg-type]
        clock=lambda: datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc),
        allowed_origins=("http://127.0.0.1:8766",),
        recommendation_provider=lambda: [{
            "strategy_id": "fixture-promote", "version": 1, "state": "Backtested",
            "gate_complete": True, "bh_verdict": True, "economic_verdict": True,
            "trade_count": 42, "average_net_r": 0.31, "profit_factor": 1.52,
        }, {
            "strategy_id": "fixture-shadow-short", "version": 1, "state": "Shadow",
            "paper_trades": 3, "paper_sessions": 2, "daily_replay_equal": True,
            "paper_inside_expected_range": True,
        }],
    )
    yield context, event_log, library
    event_log.close()


def _request(context: ApiContext, method: str, path: str, body: dict[str, Any] | None = None,
             *, csrf: str = "", idem: str = "") -> tuple[int, dict[str, Any]]:
    headers = {"Authorization": "Bearer test-token", "Origin": "http://127.0.0.1:8766"}
    if csrf:
        headers["X-CSRF-Token"] = csrf
    if idem:
        headers["Idempotency-Key"] = idem
    status, _response_headers, raw = handle({
        "method": method, "path": path, "headers": headers,
        "body": json.dumps(body or {}).encode("utf-8"),
    }, context)
    assert isinstance(raw, bytes)
    return status, json.loads(raw)


def test_static_route_serves_fixed_page_and_refuses_other_names(api: tuple[ApiContext, EventLog, StrategyLibrary]) -> None:
    context, _log, _library = api
    status, _headers, body = handle({"method": "GET", "path": "/app/strategies",
                                     "headers": {"Authorization": "Bearer test-token"}}, context)
    assert status == 200
    assert isinstance(body, bytes) and b"Strategy control" in body
    for path in ("/app/../strategies", "/app/live", "/app/strategies.html"):
        status, payload = _request(context, "GET", path)
        assert status == 404
        assert payload["error"] == "not_found"


def test_page_has_required_controls_and_confirmation_hooks() -> None:
    page = (Path(__file__).parents[2] / "src/stock_gplm/app/static/strategies.html").read_text(encoding="utf-8")
    for state in ("Draft", "Backtested", "Shadow", "Active", "Paused", "Retired"):
        assert f'data-state="{state}"' in page
    for hook in ("timeframeFilter", "strategy-table", "Recommendation", "requestPending", "finishPending",
                 "confirmation_id", "gplm gate --batch"):
        assert hook in page


def test_list_and_detail_return_fixture_data(api: tuple[ApiContext, EventLog, StrategyLibrary]) -> None:
    context, _log, _library = api
    status, listing = _request(context, "GET", "/api/v1/strategies")
    assert status == 200
    row = next(item for item in listing["strategies"] if item["id"] == "fixture-promote")
    assert row["name"] == "Fixture fixture-promote"
    assert row["timeframes"] == ["15m"]
    assert row["recommendation"]["evidence"]["trades"] == 42
    status, detail = _request(context, "GET", "/api/v1/strategies/fixture-promote")
    assert status == 200
    assert detail["definition"]["entry"] == "close > ema(close, 20)"
    assert detail["history"][0]["to_state"] == "Backtested"
    assert detail["recommendation"]["badge"] == "Promote"


def test_promote_requires_confirmation_then_writes_history_and_audit(api: tuple[ApiContext, EventLog, StrategyLibrary]) -> None:
    context, event_log, library = api
    status, csrf_body = _request(context, "GET", "/api/v1/csrf")
    assert status == 200
    csrf = csrf_body["csrf_token"]
    status, pending = _request(context, "POST", "/api/v1/recommendations/fixture-promote/apply",
                               {"reason": "owner accepts evidence"}, csrf=csrf, idem="promote-request")
    assert status == 202
    assert library.load(record=False).strategies["fixture-promote"].state == "Backtested"
    status, confirmed = _request(
        context, "POST", f'/api/v1/confirmations/{pending["confirmation_id"]}/confirm',
        csrf=csrf, idem="promote-confirm",
    )
    assert status == 200 and confirmed["transition"]["to_state"] == "Shadow"
    assert library.load(record=False).strategies["fixture-promote"].state == "Shadow"
    history = library.state()["strategies"]["fixture-promote"]["transitions"]
    assert history[-1]["actor"] == "recommender"
    audits = [event for event in event_log.tail(0) if event.kind == "audit"]
    assert any(event.payload.get("result") == "confirmed" for event in audits)


def test_shadow_alert_switch_cannot_enable_pushes(api: tuple[ApiContext, EventLog, StrategyLibrary]) -> None:
    context, event_log, _library = api
    _status, csrf_body = _request(context, "GET", "/api/v1/csrf")
    status, body = _request(context, "POST", "/api/v1/strategies/fixture-shadow-short/alerts",
                            {"enabled": True, "reason": "try push"}, csrf=csrf_body["csrf_token"], idem="shadow-alert")
    assert status == 400
    assert body["error"] == "only Active strategies can enable pushes"
    assert not any(event.kind == "note" and (event.payload.get("payload") or {}).get("record_type") == "strategy_alert_setting"
                   for event in event_log.tail(0))

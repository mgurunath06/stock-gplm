from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from stock_gplm.app import strategy_dsl
from stock_gplm.app.api.handlers import ApiContext, handle


class _Tokens:
    def verify_identity(self, token: str) -> str | None:
        return "fixture-device" if token == "fixture-token" else None


class _Log:
    def __init__(self, events: list[SimpleNamespace]) -> None:
        self.events = events

    def tail(self, since: int = 0, *, limit: int | None = None) -> list[SimpleNamespace]:
        rows = [event for event in self.events if event.seq > since]
        return rows if limit is None else rows[:limit]


class _Library:
    def load(self, *, record: bool = False) -> SimpleNamespace:
        return SimpleNamespace(strategies={
            "active-ema": SimpleNamespace(state="Active"),
            "shadow-pullback": SimpleNamespace(state="Shadow"),
        })


def _event(seq: int, kind: str, payload: dict[str, object]) -> SimpleNamespace:
    return SimpleNamespace(seq=seq, kind=kind, created_at="2026-11-29T10:00:00+05:30", payload=payload)


def _context(tmp_path: Path) -> ApiContext:
    fixture = tmp_path / "bars.json"
    start = datetime.fromisoformat("2026-11-01T09:15:00+05:30")
    fixture.write_text(json.dumps([
        {"symbol": "RELIANCE", "timeframe": "15m", "minute_start": (start + timedelta(minutes=15 * i)).isoformat(),
         "open": 100 + i * 0.2, "high": 101 + i * 0.2, "low": 99 + i * 0.2,
         "close": 100.3 + i * 0.2, "volume": 1000 + i}
        for i in range(220)
    ]), encoding="utf-8")
    rows = json.loads(fixture.read_text(encoding="utf-8"))
    events = [_event(i + 1, "bar", {"bar": row}) for i, row in enumerate(rows)]
    events.extend([
        _event(221, "readiness", {"payload": {"record_type": "readiness", "state": "ready", "message": "Ready"}}),
        _event(222, "parity", {"payload": {"record_type": "parity", "ok": True}}),
        _event(223, "alert", {"key": "active-fire", "payload": {"symbol": "RELIANCE", "timeframe": "15m",
               "strategy": "active-ema", "strategy_state": "Active", "direction": "long",
               "bar_time": rows[-2]["minute_start"], "entry": 143.8, "stop": 141.8, "target": 147.8}}),
        _event(224, "alert", {"key": "shadow-fire", "payload": {"symbol": "RELIANCE", "timeframe": "15m",
               "strategy": "shadow-pullback", "strategy_state": "Shadow", "direction": "short",
               "bar_time": rows[-1]["minute_start"], "entry": 144.1, "stop": 146.1, "target": 140.1}}),
        _event(225, "outcome", {"key": "active-fire", "payload": {"symbol": "RELIANCE",
               "strategy": "active-ema", "r_multiple": 1.72, "reason": "TARGET"}}),
    ])
    return ApiContext(_Log(events), _Library(), _Tokens())


def _get(context: ApiContext, path: str) -> tuple[int, dict[str, str], bytes]:
    status, headers, body = handle({"method": "GET", "path": path,
                                    "headers": {"Authorization": "Bearer fixture-token"}}, context)
    assert isinstance(body, bytes)
    return status, headers, body


def test_stock_page_route_and_sections(tmp_path: Path) -> None:
    status, headers, body = _get(_context(tmp_path), "/app/stock?symbol=RELIANCE")
    page = body.decode("utf-8")
    assert status == 200 and headers["Content-Type"] == "text/html; charset=utf-8"
    for text in ("Live candles", "Trade plan", "Why it fired", "Trust checks",
                 "All fires on this stock", "Signal timeline", "Prefilled order"):
        assert text in page
    assert all(name in page for name in ("EMA13", "EMA20", "EMA200"))
    assert "↑ LONG" in page and "↓ SHORT" in page
    _, _, contract = _get(_context(tmp_path), "/openapi.json")
    paths = json.loads(contract)["paths"]
    assert "/app/stock" in paths and "/api/v1/stocks/{symbol}/bars" in paths


def test_bars_use_strategy_dsl_emas(tmp_path: Path) -> None:
    context = _context(tmp_path)
    status, _, body = _get(context, "/api/v1/stocks/RELIANCE/bars?tf=15m")
    data = json.loads(body)
    assert status == 200 and len(data["candles"]) == 220
    closes = np.asarray([row["close"] for row in data["candles"]])
    for period in (13, 20, 200):
        expected = strategy_dsl.ema(closes, period)
        actual = [row[f"ema{period}"] for row in data["candles"]]
        for got, want in zip(actual, expected, strict=True):
            assert got is None if not np.isfinite(want) else got == round(float(want), 8)


def test_fires_include_active_shadow_and_net_r(tmp_path: Path) -> None:
    status, _, body = _get(_context(tmp_path), "/api/v1/stocks/RELIANCE/fires")
    data = json.loads(body)
    assert status == 200
    assert [(row["strategy"], row["state"]) for row in data["fires"]] == [
        ("active-ema", "Active"), ("shadow-pullback", "Shadow")]
    assert data["fires"][0]["net_r"] == 1.72
    assert data["open_plan"]["source"] == "entry_levels"
    assert data["open_plan"]["side"] == "Short"


def test_unknown_symbol_is_404(tmp_path: Path) -> None:
    for suffix in ("bars?tf=15m", "fires"):
        status, _, body = _get(_context(tmp_path), f"/api/v1/stocks/UNKNOWN/{suffix}")
        assert status == 404 and json.loads(body)["error"] == "unknown_symbol"


def test_order_button_only_builds_copyable_ticket() -> None:
    page = (Path(__file__).parents[2] / "src/stock_gplm/app/static/stock.html").read_text(encoding="utf-8")
    assert "function buildOrderTicket" in page
    assert "navigator.clipboard.writeText" in page
    assert page.count("method:'POST'") == 1
    assert "fetch('/api/v1/login',{method:'POST'" in page
    assert "It never places an order" in page

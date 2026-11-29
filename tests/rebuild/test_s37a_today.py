from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path
from types import SimpleNamespace

from stock_gplm.app.api.handlers import ApiContext, filter_today_signals, handle


class _Tokens:
    def verify_identity(self, token: str) -> str | None:
        return "fixture-device" if token == "fixture-token" else None


class _Library:
    def __init__(self, writable: Path) -> None:
        self.writable = writable

    def load(self, *, record: bool = False) -> SimpleNamespace:
        return SimpleNamespace(strategies={})


class _Log:
    def __init__(self, events: list[SimpleNamespace]) -> None:
        self.events = events

    def tail(self, since: int = 0, *, limit: int | None = None) -> list[SimpleNamespace]:
        rows = [event for event in self.events if event.seq > since]
        return rows if limit is None else rows[:limit]


class _Universe:
    def __init__(self, fixture: Path) -> None:
        self.data = json.loads(fixture.read_text(encoding="utf-8"))

    def effective_universe(self, _day: str) -> list[str]:
        return self.data["nifty200"]

    def _base(self) -> tuple[list[str], dict[str, list[str]], set[str], object]:
        return self.data["nifty200"], self.data["groups"], set(self.data["nifty200"]), object()


def _event(seq: int, kind: str, payload: dict[str, object]) -> SimpleNamespace:
    return SimpleNamespace(seq=seq, kind=kind, created_at="2026-11-29T10:00:00+05:30", payload=payload)


def _context(tmp_path: Path) -> ApiContext:
    fixture = tmp_path / "today-fixture.json"
    fixture.write_text(json.dumps({
        "nifty200": ["RELIANCE", "HDFCBANK"],
        "groups": {"NIFTY50": ["RELIANCE", "HDFCBANK"], "FNO": ["RELIANCE"]},
    }), encoding="utf-8")
    events = [
        _event(1, "bar", {"bar": {"symbol": "NIFTY", "minute_start": "2026-11-29T09:15:00+05:30", "open": 26000, "close": 26000}}),
        _event(2, "bar", {"bar": {"symbol": "NIFTY", "minute_start": "2026-11-29T09:16:00+05:30", "open": 26000, "close": 26100}}),
        _event(3, "bar", {"bar": {"symbol": "BANKNIFTY", "minute_start": "2026-11-29T09:15:00+05:30", "open": 59000, "close": 59000}}),
        _event(4, "bar", {"bar": {"symbol": "BANKNIFTY", "minute_start": "2026-11-29T09:16:00+05:30", "open": 59000, "close": 58900}}),
        _event(5, "bar", {"bar": {"symbol": "RELIANCE", "minute_start": "2026-11-29T09:16:00+05:30", "open": 1500, "close": 1510, "sector": "Energy"}}),
        _event(6, "bar", {"bar": {"symbol": "HDFCBANK", "minute_start": "2026-11-29T09:16:00+05:30", "open": 1000, "close": 990, "sector": "Financials"}}),
        _event(7, "sector", {"payload": {"record_type": "sector_summary", "date": "2026-11-29", "sector": "Energy", "change_pct": 1.25, "signal_count": 1}}),
        _event(8, "sector", {"payload": {"record_type": "sector_summary", "date": "2026-11-29", "sector": "Financials", "change_pct": -0.5, "signal_count": 1}}),
        _event(9, "readiness", {"payload": {"record_type": "readiness", "state": "ready", "message": "All readiness checks are green", "states": {"SERVICE_UP": {"status": "green"}}}}),
        _event(10, "signal", {"key": "long", "payload": {"symbol": "RELIANCE", "timeframe": "5m", "direction": "long", "strategy": "ema", "bar_time": "2026-11-29T09:20:00+05:30"}}),
        _event(11, "signal", {"key": "short", "payload": {"symbol": "HDFCBANK", "timeframe": "15m", "direction": "short", "strategy": "break", "bar_time": "2026-11-29T09:30:00+05:30"}}),
    ]
    return ApiContext(
        _Log(events), _Library(tmp_path / "strategies"), _Tokens(), today=date(2026, 11, 29),
        recommendation_provider=lambda: (), universe=_Universe(fixture),
    )


def _get(context: ApiContext, path: str) -> tuple[int, dict[str, str], bytes]:
    status, headers, body = handle({
        "method": "GET", "path": path, "headers": {"Authorization": "Bearer fixture-token"}
    }, context)
    assert isinstance(body, bytes)
    return status, headers, body


def test_today_page_route_and_required_sections(tmp_path: Path) -> None:
    status, headers, body = _get(_context(tmp_path), "/app/today")
    page = body.decode("utf-8")
    assert status == 200
    assert headers["Content-Type"] == "text/html; charset=utf-8"
    for text in ("Nifty 200", "NIFTY 50", "BANK NIFTY", "Sector bars", "Live signals",
                 "Needs your decision", "Today’s numbers", "Edit watchlists"):
        assert text in page
    for timeframe in ("5m", "15m", "30m", "60m", "1d", "1w"):
        assert f"'{timeframe}'" in page
    assert "data-side" in page and "Reset filters" in page
    assert "Process list" not in page
    _, _, contract = _get(_context(tmp_path), "/openapi.json")
    assert "/app/today" in json.loads(contract)["paths"]
    assert "/api/v1/today" in json.loads(contract)["paths"]


def test_today_route_returns_fixture_market_data(tmp_path: Path) -> None:
    status, _, body = _get(_context(tmp_path), "/api/v1/today?watchlist=nifty200")
    data = json.loads(body)
    assert status == 200
    assert [row["name"] for row in data["indices"]] == ["NIFTY 50", "BANK NIFTY"]
    assert all(row["available"] for row in data["indices"])
    assert data["breadth"] == {"advancers": 1, "decliners": 1, "unchanged": 0, "covered": 2, "selected": 2}
    assert data["sectors"] == [
        {"name": "Energy", "change_pct": 1.25, "signal_count": 1},
        {"name": "Financials", "change_pct": -0.5, "signal_count": 1},
    ]
    assert data["readiness"]["status"] == "green"
    assert data["watchlists"]["nifty50"]["available"] is True
    assert data["watchlists"]["fno"]["available"] is True


def test_today_signal_filters_cover_matches_and_empty_result(tmp_path: Path) -> None:
    rows = [
        {"symbol": "A", "timeframe": "5m", "direction": "long"},
        {"symbol": "B", "timeframe": "15m", "direction": "short"},
    ]
    assert [row["symbol"] for row in filter_today_signals(rows, ["5m"], ["Long"])] == ["A"]
    assert filter_today_signals(rows, ["1w"], ["Short"]) == []

    status, _, body = _get(_context(tmp_path), "/api/v1/today?timeframes=15m&sides=Short")
    assert status == 200
    assert [row["symbol"] for row in json.loads(body)["signals"]] == ["HDFCBANK"]


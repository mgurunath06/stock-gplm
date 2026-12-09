from __future__ import annotations

from datetime import date, datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
import time

from stock_gplm.app import s68_information as info
from stock_gplm.app.api.handlers import ApiContext, handle


def event(seq: int, kind: str, payload: dict, created: str = "2026-12-09T10:00:00+05:30"):
    return SimpleNamespace(seq=seq, kind=kind, payload=payload, created_at=created)


def signal(seq: int, strategy: str, symbol: str, bar: str, **payload):
    return event(seq, "signal", {"strategy": strategy, "version": "1", "symbol": symbol,
                                  "timeframe": "5m", "bar_time": bar, "payload": payload})


def test_lifecycle_grouping_rr_age_late_and_live_r() -> None:
    bar = "2026-12-09T09:30:00+05:30"
    signals = [
        signal(1, "owner-wait", "AAA", bar, direction="long", state="PENDING_ENTRY",
               reference_entry=100, stop=98, target=104, catch_up=True),
        signal(2, "owner-open", "BBB", bar, direction="short", state="OPEN",
               entry=100, stop=102, target=96),
        signal(3, "owner-target", "CCC", bar, direction="long", state="OPEN",
               entry=100, stop=98, target=104),
        signal(4, "owner-second", "CCC", bar, direction="long", state="OPEN",
               entry=100, stop=98, target=104),
    ]
    outcomes = [event(5, "outcome", {"key": "owner-target|1|CCC|5m|" + bar,
                                      "payload": {"exit_reason": "TARGET", "r_multiple": 2.1,
                                                  "entry_price": 100}})]
    bars = {"BBB": [{"close": 98}], "CCC": [{"close": 104}]}
    rows = info.lifecycle_rows(signals, [], outcomes, bars,
                               datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc))
    assert rows[0]["lifecycle"] == "Waiting entry" and rows[0]["display_entry"] == 100
    assert rows[0]["rr"] == 2 and rows[0]["late"] is True and rows[0]["age_minutes"] >= 0
    assert rows[1]["lifecycle"].startswith("Triggered @100.00") and rows[1]["live_r"] == 1
    assert rows[2]["lifecycle"] == "Win +2.10R · Target"
    groups = info.group_rows(rows)
    ccc = next(row for row in groups if row["symbol"] == "CCC")
    assert ccc["strategy_count"] == 2 and ccc["strategy"] == "2 strategies agree"
    assert len(ccc["children"]) == 2


def test_scoreboard_focus_and_positive_evidence() -> None:
    rows = []
    outcomes = []
    alerts = []
    seq = 1
    trading_days = ["2026-11-25", "2026-11-26", "2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02",
                    "2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"]
    for index, day in enumerate(trading_days):
        bar = day + "T09:30:00+05:30"
        rows.append(signal(seq, "profitable", "AAA", bar, direction="long", state="OPEN", entry=100)); seq += 1
        key = "profitable|1|AAA|5m|" + bar
        alerts.append(event(seq, "alert", {"key": key, "payload": {"strategy": "profitable", "entry": 100}})); seq += 1
        outcomes.append(event(seq, "outcome", {"key": key, "payload": {"r_multiple": 1 if index < 11 else -1}})); seq += 1
    board = info.strategy_scoreboard(rows, alerts, outcomes, date(2026, 12, 10))
    assert board[0]["last20"] == {"signals": 12, "triggered": 12, "closed": 12,
                                  "win_pct": 91.67, "net_r": 10.0, "avg_r": 0.8333}
    evidence = info.positive_evidence([event(100, "note", {"payload": {
        "record_type": "backtest_gate", "strategy_id": "gate-pass", "verdict": "passed"
    }})])
    assert info.focus_strategies(board, evidence) == {"profitable", "gate-pass"}
    assert "owner-ema" in info.focus_strategies([{"strategy": "owner-ema", "last20": {}}], set())


def test_sector_membership_coverage_and_decisions(tmp_path: Path) -> None:
    csv_path = tmp_path / "ind_nifty200list.csv"
    csv_path.write_text("Company Name,Industry,Symbol,Series,ISIN Code\nA,Energy,AAA,EQ,X\nB,Energy,BBB,EQ,Y\n",
                        encoding="utf-8")
    sectors = info.sector_summaries(csv_path, {"AAA": [{"open": 100, "close": 102}]}, {"AAA": 2})
    assert sectors == [{"name": "Energy", "change_pct": 2.0, "advancers": 1, "decliners": 0,
                        "covered": 1, "total": 2, "signal_count": 2}]
    decisions = info.decision_rows(
        [{"kind": "drift", "title": "mute"}],
        [{"strategy": "loser", "last20": {"net_r": -10.5}}], 2,
        {"message": "Kite login required", "facts": {"kite": "needs_login"}},
        "https://kite.zerodha.com/connect/login?v=3&api_key={key}",
    )
    assert {row["kind"] for row in decisions} == {"drift", "performance", "data_gap", "kite"}
    assert all(row.get("action_url") for row in decisions)


class Tokens:
    def verify_identity(self, token: str):
        return "owner" if token == "ok" else None


class Library:
    def load(self, *, record: bool = False):
        return SimpleNamespace(strategies={})


class FastLog:
    def __init__(self, rows):
        self.rows = rows

    def by_kind(self, kinds, **bounds):
        wanted = set(kinds)
        result = [row for row in self.rows if row.kind in wanted]
        minimum = bounds.get("created_at_min")
        return [row for row in result if minimum is None or row.created_at >= minimum]

    def gap_rows(self, *, status=None):
        return []


def test_today_1000_signals_under_one_second_and_ui_contract(tmp_path: Path) -> None:
    rows = [signal(index + 1, "owner-ema", f"S{index:04d}", "2026-12-09T09:30:00+05:30",
                   direction="long", state="OPEN", entry=100, stop=98, target=104)
            for index in range(1000)]
    rows.append(event(2000, "readiness", {"payload": {"state": "ready", "message": "Ready"}}))
    constituents = tmp_path / "ind_nifty200list.csv"
    constituents.write_text("Company Name,Industry,Symbol,Series,ISIN Code\n", encoding="utf-8")
    context = ApiContext(FastLog(rows), Library(), Tokens(), today=date(2026, 12, 9),
                         constituents_path=constituents)
    started = time.perf_counter()
    status, _, body = handle({"method": "GET", "path": "/api/v1/today?view=all",
                              "headers": {"Authorization": "Bearer ok"}}, context)
    elapsed = time.perf_counter() - started
    payload = json.loads(body)
    assert status == 200 and len(payload["signals"]) == 1000 and elapsed < 1.0
    assert payload["signals"][0]["rr"] == 2 and payload["scoreboard"][0]["last20"]["signals"] == 1000

    today = (Path(__file__).parents[1] / "src/stock_gplm/app/static/today.html").read_text(encoding="utf-8")
    stock = (Path(__file__).parents[1] / "src/stock_gplm/app/static/stock.html").read_text(encoding="utf-8")
    strategies = (Path(__file__).parents[1] / "src/stock_gplm/app/static/strategies.html").read_text(encoding="utf-8")
    for text in ("strategyView", "localStorage", "Strategy scoreboard", "strategies agree", "covered",
                 "INDIA VIX", "R:R", "late", "@media(max-width:768px)"):
        assert text in today
    assert "Today on this stock" in stock and "lifecycle" in stock and "@media(max-width:768px)" in stock
    assert "#strategy-" in strategies and "openDetail(selected)" in strategies

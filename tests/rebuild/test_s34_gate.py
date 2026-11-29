from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path

import numpy as np

from stock_gplm.app import cli, gate
from stock_gplm.app.gate_stats import CampaignLedger
from stock_gplm.m54.backtest import LaneMarket


def _market() -> LaneMarket:
    n = 108
    start = datetime(2026, 8, 14, 10, tzinfo=timezone.utc)
    end_ns = np.asarray([int((start + timedelta(days=i)).timestamp() * 1_000_000_000) for i in range(n)])
    close = 100.0 + np.arange(n, dtype=float)
    session = np.arange(n, dtype=np.int64)
    return LaneMarket("1m", session, session, end_ns, close, close + 1.0, close - 1.0, close,
                      np.full(n, 1_000.0), np.full(n, 0.01), np.zeros(n, dtype=bool),
                      np.zeros(n, dtype=bool), True, 98_000.0)


def _batch(path: Path, *, timeframes: list[str] | None = None, count: int = 2) -> Path:
    strategies = []
    for index in range(count):
        strategies.append({
            "contract": "stock-gplm.strategy-def.v1",
            "id": f"S34-{index}",
            "version": 1,
            "name": f"S34 strategy {index}",
            "origin": "USER_DEFINED",
            "direction": "long",
            "entry": "close > 0",
            "exit": {"max_hold_bars": 1},
            "applicability": {"symbols": ["TEST-EQ"], "timeframes": timeframes or ["1m"]},
        })
    path.write_text(json.dumps({"strategies": strategies}), encoding="utf-8")
    return path


def test_resume_matches_clean_and_completed_rerun_adds_nothing(tmp_path: Path) -> None:
    batch = _batch(tmp_path / "batch.json")
    resumed_home, clean_home = tmp_path / "resumed", tmp_path / "clean"
    loader = lambda _symbol, _timeframe: _market()

    first = gate.run_gate(batch, resumed_home, loader, run_date=date(2026, 11, 29), limit=1, samples=3)
    assert first["units_done"] == 1
    second = gate.run_gate(batch, resumed_home, loader, run_date=date(2026, 11, 29), samples=3)
    assert second["units_done"] == 1
    gate.run_gate(batch, clean_home, loader, run_date=date(2026, 11, 29), samples=3)

    resumed = CampaignLedger(resumed_home).path.read_text(encoding="utf-8")
    assert resumed == CampaignLedger(clean_home).path.read_text(encoding="utf-8")
    before = resumed
    again = gate.run_gate(batch, resumed_home, loader, run_date=date(2026, 11, 29), samples=3)
    assert (again["units_done"], again["units_skipped"], again["units_failed"]) == (0, 0, 0)
    assert CampaignLedger(resumed_home).path.read_text(encoding="utf-8") == before


def test_windows_hypotheses_and_unsupported_timeframe_are_recorded(tmp_path: Path) -> None:
    batch = _batch(tmp_path / "batch.json", timeframes=["1m", "1d"], count=1)
    home = tmp_path / "home"
    summary = gate.run_gate(batch, home, lambda _symbol, _timeframe: _market(),
                            run_date="2026-11-29", samples=2)

    assert summary["units_done"] == 1
    assert summary["units_skipped"] == 1
    rows = CampaignLedger(home).rows()
    assert len(rows) == 1
    assert rows[0]["windows"] == {
        "development_end": "2026-08-13", "test_start": "2026-08-14", "test_end": "2026-11-29"
    }
    checkpoint = [json.loads(line) for line in Path(summary["checkpoint"]).read_text(encoding="utf-8").splitlines()]
    assert {row["status"] for row in checkpoint} == {"done", "skipped"}
    assert next(row for row in checkpoint if row["status"] == "skipped")["reason"]

    later = gate.run_gate(batch, home, lambda _symbol, _timeframe: _market(),
                          run_date="2026-11-30", samples=2)
    assert len(later["strategies"]["S34-0"]["units"]) == 1


def test_cli_registers_gate_and_passes_arguments(monkeypatch, tmp_path: Path) -> None:
    seen = {}

    def fake(args):
        seen.update(vars(args))
        return 0

    monkeypatch.setattr(gate, "cmd_gate", fake)
    assert cli.main(["gate", "--batch", str(tmp_path / "tiny.json"), "--run-date", "2026-11-29",
                     "--limit", "2", "--samples", "7"]) == 0
    assert (seen["batch"], seen["run_date"], seen["limit"], seen["samples"]) == (
        str(tmp_path / "tiny.json"), "2026-11-29", 2, 7
    )

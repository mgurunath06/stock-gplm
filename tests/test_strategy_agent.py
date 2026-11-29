"""No market data or model calls: test only orchestration and candidate accounting."""
from __future__ import annotations

import json

from stock_gplm.app.strategy_agent import build_tasks, collect_candidates, nifty100_symbols


def test_hybrid_plans_local_before_cloud_for_each_research_track():
    tasks = build_tasks(["1d", "15m"], ["tune", "discover_moves"], "hybrid")
    assert [x.key for x in tasks] == [
        "local:tune:1d", "local:discover-moves:1d", "local:tune:15m", "local:discover-moves:15m",
        "cloud:tune:1d", "cloud:discover-moves:1d", "cloud:tune:15m", "cloud:discover-moves:15m",
    ]


def test_candidate_collection_deduplicates_same_rule(tmp_path):
    candidate = {"id": "A", "entry": "close > ema(close, 20)", "exit": {"max_hold_bars": 5},
                 "direction": "long"}
    one, two = tmp_path / "one.json", tmp_path / "two.json"
    one.write_text(json.dumps({"strategies": [candidate]}), encoding="utf-8")
    two.write_text(json.dumps({"strategies": [{**candidate, "id": "B"}]}), encoding="utf-8")
    rows = collect_candidates({"first": {"candidates": str(one)}, "second": {"candidates": str(two)}})
    assert len(rows) == 1
    assert rows[0]["agent_task"] == "first"


def test_nifty100_snapshot_reader_uses_symbol_column(tmp_path):
    path = tmp_path / "nifty.csv"
    path.write_text("Company Name,Symbol\n" + "\n".join(f"Company {i},S{i}" for i in range(100)),
                    encoding="utf-8")
    symbols = nifty100_symbols(path)
    assert len(symbols) == 100 and symbols[:2] == ["S0", "S1"]

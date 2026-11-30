from __future__ import annotations

import json
from pathlib import Path

from stock_gplm.app.compare_old_new import run_comparison
from stock_gplm.app.eventlog import EventLog, Signal


DAY = "2026-11-27"


def _old(strategy: str, symbol: str, bar: str, **values: object) -> dict[str, object]:
    return {"kind": "ALERT", "strategy": strategy, "symbol": symbol, "tf": "5m", "bar": bar,
            "entry": 100.0, "stop": 98.0, "target": 104.0, "strategy_state": "Active", **values}


def _new(log: EventLog, strategy: str, symbol: str, bar: str, **values: object) -> None:
    payload = {"entry": 100.0, "stop": 98.0, "target": 104.0,
               "strategy_state": "Active", "catch_up": False, **values}
    log.append_signal(Signal(strategy, "1", symbol, "5m", bar, payload))


def test_fixture_logs_report_every_comparison_class(tmp_path: Path) -> None:
    old_root = tmp_path / "old"
    old_day = old_root / DAY
    old_day.mkdir(parents=True)
    bars = [
        _old("exact", "AAA", f"{DAY}T09:15"),
        _old("different", "BBB", f"{DAY}T09:20"),
        _old("old-only", "CCC", f"{DAY}T09:25"),
        _old("draft-old", "DDD", f"{DAY}T09:30", strategy_state="Draft"),
        _old("old-catchup", "EEE", f"{DAY}T09:35", catch_up=True),
    ]
    (old_day / "events.jsonl").write_text(
        "\n".join(json.dumps(row) for row in bars) + "\n", encoding="utf-8"
    )
    new_log = tmp_path / "events.sqlite3"
    with EventLog(new_log) as log:
        _new(log, "exact", "AAA", f"{DAY}T09:15")
        _new(log, "different", "BBB", f"{DAY}T09:20", stop=97.5)
        _new(log, "new-only", "FFF", f"{DAY}T09:40")
        _new(log, "new-catchup", "GGG", f"{DAY}T09:45", catch_up=True)

    report, json_path, text_path = run_comparison(
        old_root=old_root, new_log=new_log, output_dir=tmp_path / "reports", start=DAY, end=DAY,
    )

    assert report["summary"] == {
        "total": 7, "in_both": 2, "exact_matches": 1, "field_differences": 1,
        "only_old": 3, "only_new": 2, "explained": 3,
        "unexplained_mismatches": 3, "match_percent": 25.0,
    }
    rows = {row["strategy"]: row for row in report["rows"]}
    assert rows["exact"]["status"] == "in_both_equal"
    assert rows["different"]["differences"] == {"stop": {"old": 98.0, "new": 97.5}}
    assert rows["old-only"]["status"] == "only_old" and rows["old-only"]["explained"] is None
    assert rows["new-only"]["status"] == "only_new" and rows["new-only"]["explained"] is None
    assert "not Shadow/Active" in rows["draft-old"]["explained"]
    assert rows["old-catchup"]["explained"] == "old catch-up row"
    assert rows["new-catchup"]["explained"] == "new catch-up row"
    assert json.loads(json_path.read_text(encoding="utf-8")) == report
    assert "unexplained mismatches 3" in text_path.read_text(encoding="utf-8")

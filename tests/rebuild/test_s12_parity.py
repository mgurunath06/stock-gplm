from datetime import datetime
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from stock_gplm.app.parity import compare_parity, replay_allowed, require_replay_allowed, write_report


BASE = {
    "symbol": "RELIANCE", "tf": "5m", "strategy": "owner-ema13x20-long-near",
    "signal_bar": "2026-11-27 10:00", "side": "BUY", "entry": 1500.0,
    "stop": 1490.0, "target": 1520.0, "exit_state": "TARGET_HIT", "exit_price": 1520.0,
}


def test_identical_rows_have_ok_banner() -> None:
    report = compare_parity([BASE], [dict(BASE)])
    assert report["counts"] == {"matched": 1, "live_only": 0, "replay_only": 0, "field_mismatch": 0}
    assert report["mismatches"] == []
    assert report["banner"]["status"] == "ok"


def test_all_mismatch_kinds_are_counted() -> None:
    changed = dict(BASE, stop=1489.0)
    live_only = dict(BASE, strategy="live-only")
    replay_only = dict(BASE, strategy="replay-only")
    report = compare_parity([BASE, live_only], [changed, replay_only])
    assert report["counts"] == {"matched": 0, "live_only": 1, "replay_only": 1, "field_mismatch": 1}
    assert {row["type"] for row in report["mismatches"]} == {
        "field_mismatch", "live_only", "replay_only"
    }
    assert report["banner"]["status"] == "mismatch"


def test_report_written_under_expected_tmp_path(tmp_path: Path) -> None:
    target = write_report("2026-11-27", compare_parity([BASE], [BASE]), tmp_path)
    assert target == tmp_path / "var" / "reports" / "parity" / "2026-11-27.json"
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["date"] == "2026-11-27"
    assert payload["banner"]["status"] == "ok"


def test_today_refuses_before_1535_ist() -> None:
    ist = ZoneInfo("Asia/Kolkata")
    before = datetime(2026, 11, 27, 15, 34, tzinfo=ist)
    at_cutoff = datetime(2026, 11, 27, 15, 35, tzinfo=ist)
    assert not replay_allowed("2026-11-27", before, lambda _: True)
    with pytest.raises(RuntimeError, match="before 15:35 IST"):
        require_replay_allowed("2026-11-27", before, lambda _: True)
    assert replay_allowed("2026-11-27", at_cutoff, lambda _: True)
    assert replay_allowed("2026-11-26", before, lambda _: True)

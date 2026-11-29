from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from stock_gplm.app.cloud_link import Stream, read_reconciled_bars


IST = ZoneInfo("Asia/Kolkata")
MODULE_PATH = Path(__file__).parents[2] / "deploy" / "oracle" / "live" / "reconcile.py"
SPEC = importlib.util.spec_from_file_location("s16_reconcile", MODULE_PATH)
assert SPEC and SPEC.loader
reconcile = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = reconcile
SPEC.loader.exec_module(reconcile)


def at(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=IST)


def bar(symbol: str, minute: str, close: float, **changes: float) -> dict[str, object]:
    row: dict[str, object] = {
        "s": symbol,
        "t": minute,
        "o": close,
        "h": close + 1,
        "l": close - 1,
        "c": close,
        "v": 10,
        "source": "stream",
        "built_at": f"{minute}:05+05:30",
    }
    row.update(changes)
    return row


def write_jsonl(path: Path, rows: list[dict[str, object]]) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows).encode()
    path.write_bytes(payload)
    return payload


def read_jsonl(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class FakeRest:
    def __init__(self, rows: dict[tuple[str, str], dict[str, object]]) -> None:
        self.rows = rows
        self.tokens = {"1": "AAA", "2": "BBB", "3": "CCC"}
        self.calls: list[dict[str, object]] = []

    def get_time_price_series(self, **kwargs: object) -> list[dict[str, object]]:
        self.calls.append(kwargs)
        symbol = self.tokens[str(kwargs["token"])]
        minute = datetime.fromtimestamp(int(kwargs["starttime"]), tz=IST).strftime("%Y-%m-%dT%H:%M")
        row = self.rows.get((symbol, minute))
        return [row] if row else []


def rest_bar(symbol: str, minute: str, close: float) -> dict[str, object]:
    return bar(symbol, minute, close)


def test_gap_and_suspicious_bars_use_rest_without_touching_raw(tmp_path: Path) -> None:
    day = tmp_path / "2026-11-27"
    raw = day / "raw-bars.jsonl"
    original = write_jsonl(
        raw,
        [
            bar("AAA", "2026-11-27T09:15", 100),
            bar("BBB", "2026-11-27T09:15", 200),
            bar("AAA", "2026-11-27T09:16", 160, o=160, h=161, l=159),
        ],
    )
    fake = FakeRest(
        {
            ("AAA", "2026-11-27T09:16"): rest_bar("AAA", "2026-11-27T09:16", 101),
            ("BBB", "2026-11-27T09:16"): rest_bar("BBB", "2026-11-27T09:16", 201),
        }
    )
    worker = reconcile.Reconciler(
        day,
        {"AAA": "1", "BBB": "2"},
        rest_client=fake,
        budget=reconcile.RateBudget(10, 0),
        jump_limit=0.20,
        eod_sample_size=0,
    )

    worker.run_once(at("2026-11-27T09:17:21"))

    rows = read_jsonl(day / "bars.jsonl")
    patched = {(row["s"], row["t"]): row for row in rows}
    assert patched[("BBB", "2026-11-27T09:16")]["source"] == "rest"
    assert patched[("BBB", "2026-11-27T09:16")]["patch_reason"] == "gap"
    assert patched[("AAA", "2026-11-27T09:16")]["c"] == 101
    assert patched[("AAA", "2026-11-27T09:16")]["patch_reason"] == "suspicious"
    assert raw.read_bytes() == original
    assert sorted(path.name for path in day.iterdir()) == ["bars.jsonl", "raw-bars.jsonl"]


def test_stale_symbol_uses_rest(tmp_path: Path) -> None:
    day = tmp_path / "2026-11-27"
    write_jsonl(
        day / "raw-bars.jsonl",
        [
            bar("AAA", "2026-11-27T09:15", 100),
            bar("BBB", "2026-11-27T09:15", 200),
            bar("BBB", "2026-11-27T09:18", 201),
        ],
    )
    fake = FakeRest(
        {
            (symbol, minute): rest_bar(symbol, minute, close)
            for minute in ("2026-11-27T09:16", "2026-11-27T09:17", "2026-11-27T09:18")
            for symbol, close in (("AAA", 101), ("BBB", 201))
        }
    )
    worker = reconcile.Reconciler(
        day,
        {"AAA": "1", "BBB": "2"},
        rest_client=fake,
        budget=reconcile.RateBudget(20, 0),
        stale_minutes=3,
        eod_sample_size=0,
    )

    worker.run_once(at("2026-11-27T09:19:21"))

    rows = read_jsonl(day / "bars.jsonl")
    stale = next(row for row in rows if row["s"] == "AAA" and row["t"] == "2026-11-27T09:18")
    assert stale["source"] == "rest"
    assert stale["patch_reason"] == "stale"


def test_shared_rate_budget_defers_and_logs_excess_problems(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    day = tmp_path / "2026-11-27"
    write_jsonl(day / "raw-bars.jsonl", [bar("AAA", "2026-11-27T09:15", 100)])
    fake = FakeRest(
        {
            ("BBB", "2026-11-27T09:15"): rest_bar("BBB", "2026-11-27T09:15", 200),
            ("CCC", "2026-11-27T09:15"): rest_bar("CCC", "2026-11-27T09:15", 300),
        }
    )
    budget = reconcile.RateBudget(1, 0)
    worker = reconcile.Reconciler(
        day,
        {"AAA": "1", "BBB": "2", "CCC": "3"},
        rest_client=fake,
        budget=budget,
        eod_sample_size=0,
    )

    with caplog.at_level("WARNING"):
        worker.run_once(at("2026-11-27T09:16:21"))

    assert len(fake.calls) == 1
    assert "rate budget exhausted" in caplog.text
    assert len(worker._deferred) == 1


def test_pc_reader_applies_newest_correction_and_refuses_raw(tmp_path: Path) -> None:
    day = tmp_path / "2026-11-27"
    stream = bar("AAA", "2026-11-27T09:15", 100)
    stream.update(retrieved_at="first", patch_reason=None)
    correction = rest_bar("AAA", "2026-11-27T09:15", 101)
    correction.update(
        source="rest",
        retrieved_at="second",
        patch_reason="suspicious",
        record_type="correction",
    )
    legacy = bar("BBB", "2026-11-27T09:15", 200)
    legacy.pop("source")
    bars_path = day / "bars.jsonl"
    write_jsonl(bars_path, [stream, legacy, correction])
    raw_path = day / "raw-bars.jsonl"
    write_jsonl(raw_path, [bar("AAA", "2026-11-27T09:15", 999)])

    latest = read_reconciled_bars(bars_path)

    assert latest[("AAA", "2026-11-27T09:15")]["c"] == 101
    assert latest[("BBB", "2026-11-27T09:15")]["c"] == 200
    with pytest.raises(ValueError, match="never reads"):
        read_reconciled_bars(raw_path)
    with pytest.raises(ValueError, match="reconciled"):
        Stream(str(raw_path), lambda _line: None)

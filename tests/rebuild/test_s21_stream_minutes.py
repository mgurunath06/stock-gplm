import csv
import gzip
import hashlib
import json
from pathlib import Path

from stock_gplm.app.cloud_link import CloudSync
from stock_gplm.app.live_stream_archive import LiveStreamArchive
from stock_gplm.app.minute_adapter import adapt_file, regime_policy


FIXTURE = Path("tests/fixtures/golden-small/bars.csv.gz")
DAY = "2026-11-26"


def _golden_day():
    with gzip.open(FIXTURE, "rt", encoding="utf-8", newline="") as handle:
        return [row for row in csv.DictReader(handle) if row["timestamp"].startswith(DAY)]


def _reconciled(row, *, source="stream", patch_reason=None, correction=False):
    result = {
        "s": row["symbol"],
        "t": row["timestamp"][:16],
        "o": row["open"],
        "h": row["high"],
        "l": row["low"],
        "c": row["close"],
        "v": row["interval_volume"],
        "source": source,
        "retrieved_at": "2026-11-26T15:30:30+05:30",
        "patch_reason": patch_reason,
    }
    if correction:
        result["record_type"] = "correction"
    return result


def test_reconciled_golden_day_publishes_patches_and_provenance(tmp_path):
    golden = _golden_day()
    gap = next(row for row in golden if row["symbol"] == "HDFCBANK" and row["timestamp"][11:16] == "10:15")
    corrected = next(row for row in golden if row["symbol"] == "RELIANCE" and row["timestamp"][11:16] == "11:15")
    lines = []
    for row in golden:
        if row is gap:
            lines.append(_reconciled(row, source="rest", patch_reason="gap"))
        elif row is corrected:
            suspicious = _reconciled(row, patch_reason="suspicious")
            for field in ("o", "h", "l", "c"):
                suspicious[field] = str(float(suspicious[field]) * 1.10)
            lines.append(suspicious)
        else:
            lines.append(_reconciled(row))
    lines.append(_reconciled(corrected, source="rest", patch_reason="suspicious", correction=True))

    reconciled = tmp_path / "bars.jsonl"
    reconciled.write_text("".join(json.dumps(row) + "\n" for row in lines), encoding="utf-8")
    archive = LiveStreamArchive(tmp_path / "derived", tmp_path / "audit.jsonl", settle_seconds=0)
    assert archive.load_reconciled(reconciled) == [DAY]

    expected = {(row["symbol"], row["timestamp"][:16]): row for row in golden}
    for symbol in ("HDFCBANK", "RELIANCE"):
        payload = tmp_path / "derived" / f"{symbol}-EQ" / f"{DAY}.json.gz"
        published = json.loads(gzip.decompress(payload.read_bytes()))
        assert len(published) == 375
        for bar in published:
            stamp = f"{DAY}-{bar['time'][11:16]}"
            key = (symbol, f"{DAY}T{stamp[-5:]}")
            want = expected[key]
            assert tuple(float(bar[name]) for name in ("into", "inth", "intl", "intc")) == \
                tuple(float(want[name]) for name in ("open", "high", "low", "close"))
            assert int(bar["intv"]) == int(want["interval_volume"])
        result = adapt_file(payload, f"{symbol}-EQ", DAY, regime_policy())
        assert result.usable and result.regular_bars == 375

    def provenance(symbol):
        path = tmp_path / "derived" / f"{symbol}-EQ" / f"{DAY}.provenance.json.gz"
        return {row["time"]: row for row in json.loads(gzip.decompress(path.read_bytes()))}

    assert provenance("HDFCBANK")[f"{DAY}T10:15"]["patch_reason"] == "gap"
    correction = provenance("RELIANCE")[f"{DAY}T11:15"]
    assert correction == {
        "time": f"{DAY}T11:15",
        "source": "rest",
        "retrieved_at": "2026-11-26T15:30:30+05:30",
        "patch_reason": "suspicious",
        "record_type": "correction",
    }


def test_cloud_planner_skips_complete_live_coverage_but_plans_incomplete(tmp_path):
    derived = tmp_path / "derived"
    archive = LiveStreamArchive(derived, tmp_path / "audit.jsonl", settle_seconds=0)
    reconciled = tmp_path / "bars.jsonl"
    reconciled.write_text(
        "".join(json.dumps(_reconciled(row)) + "\n" for row in _golden_day()),
        encoding="utf-8",
    )
    archive.load_reconciled(reconciled)

    incomplete = derived / "RELIANCE-EQ" / "2026-11-25.json.gz"
    incomplete.write_bytes(b"not a complete published triplet")
    complete = [
        f"minute/shoonya/NSE/{symbol}-EQ/{DAY}.json.gz"
        for symbol in ("HDFCBANK", "RELIANCE")
    ]
    incomplete_rel = "minute/shoonya/NSE/RELIANCE-EQ/2026-11-25.json.gz"
    sync = CloudSync(
        ["HDFCBANK", "RELIANCE"],
        tmp_path / "daily",
        [tmp_path / "raw-minute"],
        tmp_path / "staging",
        minute_coverage_roots=[derived],
    )

    assert sync.plan([*complete, incomplete_rel]) == [incomplete_rel]
    assert sync.state["covered_by_live_stream"] == 2
    assert sync.state["covered_by_live_stream_files"] == complete
    for rel in complete:
        assert sync._derived_have(rel)
    assert not sync._derived_have(incomplete_rel)

    for rel in complete:
        payload = derived / rel.split("/")[3] / rel.split("/")[4]
        marker = json.loads(Path(f"{payload}.done").read_text(encoding="utf-8"))
        assert marker["sha256"] == hashlib.sha256(payload.read_bytes()).hexdigest()

import json
from datetime import datetime

from deploy.oracle.live.live_collector import (
    IST,
    RawStreamFiles,
    TickBarBuilder,
    load_written_minutes,
    record_stream_tick,
)


def _at(hour: int, minute: int, second: int) -> datetime:
    return datetime(2026, 11, 27, hour, minute, second, tzinfo=IST)


def _tick(second: datetime, price: str, volume: str) -> dict[str, str]:
    return {
        "t": "tf",
        "e": "NSE",
        "tk": "2885",
        "lp": price,
        "v": volume,
        "ft": str(int(second.timestamp())),
    }


def _read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_recorded_ticks_build_expected_immutable_raw_bars(tmp_path):
    day_dir = tmp_path / "2026-11-27"
    builder = TickBarBuilder({"2885": "RELIANCE"})
    recorded = [
        (_tick(_at(9, 15, 2), "100", "1000"), _at(9, 15, 2)),
        (_tick(_at(9, 15, 20), "102", "1005"), _at(9, 15, 20)),
        (_tick(_at(9, 15, 50), "101", "1012"), _at(9, 15, 50)),
        # First tick after the minute writes 09:15. There are no 09:16 ticks.
        (_tick(_at(9, 17, 1), "110", "1012"), _at(9, 17, 1)),
        # Late tick remains in raw ticks but cannot change the written 09:15 bar.
        (_tick(_at(9, 15, 40), "99", "1010"), _at(9, 17, 2)),
    ]

    with RawStreamFiles(day_dir) as files:
        for tick, received_at in recorded:
            record_stream_tick(files, builder, tick, received_at)
        files.write_bars(builder.flush_due(_at(9, 18, 5), delay_seconds=4))

    ticks = _read_jsonl(day_dir / "raw-ticks.jsonl")
    bars = _read_jsonl(day_dir / "raw-bars.jsonl")

    assert [row["tick"] for row in ticks] == [tick for tick, _received in recorded]
    assert all("received_at" in row for row in ticks)
    assert [bar["t"] for bar in bars] == ["2026-11-27T09:15", "2026-11-27T09:17"]
    assert bars[0] == {
        "s": "RELIANCE",
        "t": "2026-11-27T09:15",
        "o": 100,
        "h": 102,
        "l": 100,
        "c": 101,
        "v": 12,
        "source": "stream",
        "built_at": _at(9, 17, 1).isoformat(timespec="microseconds"),
    }
    assert bars[1]["o"] == bars[1]["h"] == bars[1]["l"] == bars[1]["c"] == 110
    assert bars[1]["v"] == 0
    assert not (day_dir / "bars.jsonl").exists()


def test_raw_files_only_append_and_resume_does_not_duplicate(tmp_path):
    day_dir = tmp_path / "2026-11-27"
    day_dir.mkdir(parents=True)
    ticks_path = day_dir / "raw-ticks.jsonl"
    bars_path = day_dir / "raw-bars.jsonl"
    old_tick = '{"existing_tick":true}\n'
    old_bar = (
        '{"s":"RELIANCE","t":"2026-11-27T09:14","o":98,"h":99,'
        '"l":98,"c":99,"v":3,"source":"stream","built_at":"prior"}\n'
    )
    ticks_path.write_text(old_tick, encoding="utf-8")
    bars_path.write_text(old_bar, encoding="utf-8")

    builder = TickBarBuilder(
        {"2885": "RELIANCE"},
        written_minutes=load_written_minutes(bars_path),
    )
    with RawStreamFiles(day_dir) as files:
        record_stream_tick(files, builder, _tick(_at(9, 15, 5), "100", "20"), _at(9, 15, 5))
        record_stream_tick(files, builder, _tick(_at(9, 16, 1), "101", "25"), _at(9, 16, 1))

    assert ticks_path.read_text(encoding="utf-8").startswith(old_tick)
    assert bars_path.read_text(encoding="utf-8").startswith(old_bar)
    bars = _read_jsonl(bars_path)
    assert [bar["t"] for bar in bars] == ["2026-11-27T09:14", "2026-11-27T09:15"]
    assert not (day_dir / "bars.jsonl").exists()

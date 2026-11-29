import json
from datetime import datetime, timedelta

from stock_gplm.app.live_stream_archive import LiveStreamArchive
from stock_gplm.app.minute_adapter import adapt_file, regime_policy


def bars(day="2026-11-26", symbol="TEST"):
    start = datetime.fromisoformat(f"{day}T09:15")
    for i in range(375):
        t = start + timedelta(minutes=i)
        price = 100 + i / 100
        yield {"s": symbol, "t": t.strftime("%Y-%m-%dT%H:%M"), "o": price, "h": price + 1,
               "l": price - 1, "c": price + 0.25, "v": 10, "vwap": price + 0.1}


def test_complete_live_session_publishes_valid_derived_triplet(tmp_path):
    archive = LiveStreamArchive(tmp_path / "derived", tmp_path / "audit.jsonl")
    for bar in bars():
        archive.accept(bar, schedule_close=False)
    archive.close_session("2026-11-26")  # S21: publish only once the reconciled session has settled
    payload = tmp_path / "derived/TEST-EQ/2026-11-26.json.gz"
    assert payload.is_file()
    assert payload.with_name("2026-11-26.meta.json").is_file()
    assert payload.with_name("2026-11-26.json.gz.done").is_file()
    result = adapt_file(payload, "TEST-EQ", "2026-11-26", regime_policy())
    assert result.usable
    assert result.regular_bars == 375
    events = [json.loads(x)["event"] for x in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert events[-1] == "LIVE_STREAM_SESSION_PUBLISHED"


def test_incomplete_live_session_stays_journal_only(tmp_path):
    archive = LiveStreamArchive(tmp_path / "derived", tmp_path / "audit.jsonl")
    rows = list(bars())
    for bar in rows[:-2] + rows[-1:]:
        archive.accept(bar, schedule_close=False)
    archive.close_session("2026-11-26")
    assert not (tmp_path / "derived/TEST-EQ/2026-11-26.json.gz").exists()
    event = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])
    assert event["event"] == "LIVE_STREAM_SESSION_INCOMPLETE"
    assert event["received"] == 374


def test_conflicting_duplicate_is_not_published(tmp_path):
    archive = LiveStreamArchive(tmp_path / "derived", tmp_path / "audit.jsonl")
    rows = list(bars())
    archive.accept(rows[0])
    changed = dict(rows[0], c=100.5)
    archive.accept(changed)
    for bar in rows[1:]:
        archive.accept(bar)
    assert not (tmp_path / "derived/TEST-EQ/2026-11-26.json.gz").exists()

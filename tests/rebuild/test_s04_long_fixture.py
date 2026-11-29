from __future__ import annotations

import hashlib
import json

import pandas as pd

from tests.fixtures.gen_long import generate_with_manifest


def _fingerprint(frame: pd.DataFrame, manifest: dict[str, object]) -> str:
    csv_bytes = frame.to_csv(index=False, float_format="%.12g").encode("utf-8")
    manifest_bytes = json.dumps(
        manifest, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(csv_bytes + manifest_bytes).hexdigest()


def test_seed_is_byte_identical_and_sessions_are_nse_minutes() -> None:
    first, first_manifest = generate_with_manifest(seed=404)
    second, second_manifest = generate_with_manifest(seed=404)

    assert _fingerprint(first, first_manifest) == _fingerprint(second, second_manifest)
    assert len(first) == 80 * 3 * 375
    per_session = first.groupby(["symbol", "session"], sort=False)["timestamp"]
    assert (per_session.size() == 375).all()
    assert (per_session.min().dt.strftime("%H:%M") == "09:15").all()
    assert (per_session.max().dt.strftime("%H:%M") == "15:29").all()
    assert not first["timestamp"].dt.day_of_week.isin([5, 6]).any()


def test_manifest_events_and_60m_warmup_boundary() -> None:
    frame, planted = generate_with_manifest(seed=405)
    events = planted["events"]

    crosses = [event for event in events if event["kind"] == "ema13_ema20_cross"]
    assert {event["proximity"] for event in crosses} == {"near", "far"}
    assert all(
        event["close_to_ema13_pct"] < 1.0
        for event in crosses
        if event["proximity"] == "near"
    )
    assert all(
        event["close_to_ema13_pct"] > 5.0
        for event in crosses
        if event["proximity"] == "far"
    )
    assert sum(event["kind"] == "ema13_pullback" for event in events) == 3
    assert sum(event["kind"] == "swing_low" for event in events) == 3

    far = [event for event in events if event["kind"] == "far_from_ema200"]
    assert {
        (event["timeframe_minutes"], event["relation"]) for event in far
    } == {(minutes, relation) for minutes in (5, 15, 60) for relation in ("above", "below")}
    assert all(event["distance_pct"] > 5.0 for event in far)

    assert planted["first_60m_ema200_session"] <= 33
    assert frame.loc[frame["session"] >= 33, "ema200_60m"].notna().all()


def test_60m_ema200_does_not_look_ahead_within_bucket() -> None:
    frame, _ = generate_with_manifest(seed=406, symbols=("RELIANCE",))
    session = frame.loc[frame["session"] == 33].set_index("minute")

    assert session.loc[70, "ema200_60m"] == session.loc[59, "ema200_60m"]

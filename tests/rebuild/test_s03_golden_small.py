from pathlib import Path

import pandas as pd


FIXTURE = (
    Path(__file__).parents[1] / "fixtures" / "golden-small" / "bars.csv.gz"
)
EXPECTED_SYMBOLS = {"RELIANCE", "HDFCBANK"}
EXPECTED_SESSIONS = {"2026-11-23", "2026-11-25", "2026-11-26"}


def test_golden_small_has_complete_unique_sessions() -> None:
    bars = pd.read_csv(FIXTURE, compression="gzip", parse_dates=["timestamp"])
    bars["session"] = bars["timestamp"].dt.strftime("%Y-%m-%d")

    assert set(bars["symbol"]) == EXPECTED_SYMBOLS
    assert set(bars["session"]) == EXPECTED_SESSIONS
    assert not bars.duplicated(["symbol", "timestamp"]).any()

    session_sizes = bars.groupby(["symbol", "session"]).size()
    assert len(session_sizes) == 6
    assert (session_sizes == 375).all()

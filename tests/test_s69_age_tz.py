"""Regression: signal age must compare IST bar times with a UTC-aware 'now' correctly (found live 9 Dec: every row showed 0 min)."""
from datetime import datetime, timezone

from stock_gplm.app.s68_information import _lifecycle


def _row(bar_time: str) -> dict:
    return {"symbol": "TITAN", "timeframe": "15m", "bar_time": bar_time, "direction": "short",
            "reference_entry": 4794.4, "stop": 4812.61, "target": 4776.19, "state": "PENDING_ENTRY"}


def test_age_with_utc_now_and_ist_bar_time() -> None:
    now_utc = datetime(2026, 12, 9, 9, 7, tzinfo=timezone.utc)  # 14:37 IST
    out = _lifecycle(_row("2026-12-09 14:00"), None, None, now_utc)
    assert out["age_minutes"] == 37


def test_age_with_naive_ist_now() -> None:
    out = _lifecycle(_row("2026-12-09 14:00"), None, None, datetime(2026, 12, 9, 14, 37))
    assert out["age_minutes"] == 37
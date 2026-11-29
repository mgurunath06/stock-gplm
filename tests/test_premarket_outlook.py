from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from stock_gplm.app.live_lab import display_daily_signals, premarket_outlook


IST = ZoneInfo("Asia/Kolkata")


def snapshot(asof: str, **extra: object) -> dict[str, object]:
    return {
        "contract": "stock-gplm.premarket.v1",
        "source": "NSE IX licensed feed",
        "source_kind": "LICENSED_VENDOR",
        "asof": asof,
        **extra,
    }


def test_fresh_gift_move_produces_qualified_gap_bias() -> None:
    clock = datetime(2026, 11, 25, 8, 35, tzinfo=IST)
    result = premarket_outlook(
        snapshot("2026-11-25T08:30:00+05:30", gift_nifty={"last": 25_600, "reference": 25_472}),
        clock,
        25_350,
    )
    assert result["state"] == "READY"
    assert result["direction"] == "GAP_UP"
    assert result["basis"] == "GIFT Nifty"
    assert result["confidence"] == "MEDIUM"
    assert result["expected_open"] == 25_477.39


def test_nse_indicative_open_takes_precedence_after_nine() -> None:
    clock = datetime(2026, 11, 25, 9, 5, tzinfo=IST)
    payload = snapshot(
        "2026-11-25T09:03:00+05:30",
        source="NSE official pre-open feed",
        source_kind="OFFICIAL_EXCHANGE",
        nifty_indicative_open=25_500,
        gift_nifty={"change_pct": -0.8},
    )
    result = premarket_outlook(payload, clock, 25_350)
    assert result["basis"] == "NSE indicative open"
    assert result["direction"] == "GAP_UP"
    assert result["confidence"] == "HIGH"
    assert result["expected_open"] == 25_500


def test_stale_or_unapproved_data_never_becomes_a_prediction() -> None:
    clock = datetime(2026, 11, 25, 8, 40, tzinfo=IST)
    stale = premarket_outlook(
        snapshot("2026-11-25T08:00:00+05:30", gift_nifty={"change_pct": 1.2}), clock, 25_350)
    unapproved = premarket_outlook({
        "contract": "stock-gplm.premarket.v1", "source": "unknown", "source_kind": "WEB_SCRAPE",
        "asof": "2026-11-25T08:39:00+05:30", "gift_nifty": {"change_pct": 1.2},
    }, clock, 25_350)
    assert stale["state"] == "STALE"
    assert stale["direction"] == "UNKNOWN"
    assert unapproved["state"] == "UNAVAILABLE"
    assert unapproved["direction"] == "UNKNOWN"


def test_preopen_daily_candidate_expires_at_market_open_without_mutating_record() -> None:
    recorded = [{"tf": "1d", "date": "2026-11-23", "actionable": True, "status": "NEXT_OPEN"}]
    before = display_daily_signals(recorded, "2026-11-25", datetime(2026, 11, 25, 9, 14, tzinfo=IST))
    after = display_daily_signals(recorded, "2026-11-25", datetime(2026, 11, 25, 9, 15, tzinfo=IST))
    assert before[0]["actionable"] is True
    assert after[0]["actionable"] is False
    assert after[0]["status"] == "OPEN_PASSED"
    assert recorded[0]["status"] == "NEXT_OPEN"

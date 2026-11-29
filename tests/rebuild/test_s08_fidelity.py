from __future__ import annotations

import pandas as pd

from stock_gplm.app.fidelity import classify_fidelity, read_owner_trades


def test_fidelity_answer_key_counts_and_candle_values() -> None:
    times = pd.date_range("2026-09-01 09:15", periods=9, freq="15min")
    ema13 = [9.0, 11.0, 9.0, 11.0, 9.0, 11.0, 9.0, 11.0, 12.0]
    ema20 = [10.0] * len(times)
    bars = pd.DataFrame({
        "symbol": "RELIANCE", "tf": "15m", "signal_candle": times,
        "open": [100.0 + i for i in range(9)], "high": [101.0 + i for i in range(9)],
        "low": [99.0 + i for i in range(9)], "close": [100.5 + i for i in range(9)],
        "volume": 1000.0, "EMA13": ema13, "EMA20": ema20, "EMA200": [90.0 + i for i in range(9)],
    })
    takes = [
        {"symbol": "RELIANCE", "tf": "15m", "side": "long", "signal_candle": times[1], "decision": "take"},
        {"symbol": "RELIANCE", "tf": "15m", "side": "long", "signal_candle": times[3], "decision": "take"},
        {"symbol": "RELIANCE", "tf": "15m", "side": "long", "signal_candle": times[7], "decision": "take"},
        {"symbol": "RELIANCE", "tf": "15m", "side": "long", "signal_candle": times[5], "decision": "skip"},
    ]
    fires = [
        {"symbol": "RELIANCE", "tf": "15m", "side": "long", "signal_candle": times[1],
         "entry_candle": times[2], "entry_price": 102.0},
        {"symbol": "RELIANCE", "tf": "15m", "side": "long", "signal_candle": times[5],
         "entry_candle": times[6], "entry_price": 106.0},
        {"symbol": "RELIANCE", "tf": "15m", "side": "long", "signal_candle": times[7],
         "entry_candle": times[8], "entry_price": 108.0},
        {"symbol": "RELIANCE", "tf": "15m", "side": "short", "signal_candle": times[8],
         "entry_candle": times[8], "entry_price": 108.0},
    ]
    windows = [{"symbol": "RELIANCE", "tf": "15m", "start": times[0], "end": times[7]}]

    report = classify_fidelity(bars, fires, takes, windows)

    assert report.counts == {
        "caught": 2, "missed": 1, "extra": 1, "skipped-correctly": 3, "unreviewed": 1,
    }
    extra = next(row for row in report.rows if row["category"] == "extra")
    assert extra["signal_candle"] == times[5]
    assert extra["open"] == 105.0
    assert extra["high"] == 106.0
    assert extra["low"] == 104.0
    assert extra["close"] == 105.5
    assert extra["EMA13"] == 11.0
    assert extra["EMA20"] == 10.0
    assert extra["EMA200"] == 95.0
    assert extra["entry_candle"] == times[6]
    assert extra["entry_price"] == 106.0


def test_milestone_take_is_caught_by_milestone_fire() -> None:
    times = pd.date_range("2026-10-14 14:00", periods=3, freq="15min")
    bars = pd.DataFrame({
        "symbol": "RELIANCE", "tf": "15m", "signal_candle": times,
        "open": [100.0, 101.0, 102.0], "high": [101.0, 102.0, 103.0],
        "low": [99.0, 100.0, 101.0], "close": [100.5, 101.5, 102.5],
        "EMA13": [99.0, 101.0, 102.0], "EMA20": [100.0, 100.0, 100.0],
        "EMA200": [100.0, 100.0, 100.0],
    })
    fires = [{
        "symbol": "RELIANCE", "tf": "15m", "side": "long", "signal_candle": times[1],
        "strategy_id": "owner-ema13x200-milestone-long",
    }]
    takes = [{
        "symbol": "RELIANCE", "tf": "15m", "side": "long", "signal_candle": times[1],
        "decision": "take",
    }]

    report = classify_fidelity(bars, fires, takes, [])

    assert report.counts["caught"] == 1
    assert report.counts["missed"] == 0
    assert report.rows[0]["strategy_id"] == "owner-ema13x200-milestone-long"


def test_unmarked_milestone_cross_in_window_is_skipped_correctly() -> None:
    times = pd.date_range("2026-10-14 14:00", periods=3, freq="15min")
    bars = pd.DataFrame({
        "symbol": "RELIANCE", "tf": "15m", "signal_candle": times,
        "open": [100.0, 101.0, 102.0], "high": [101.0, 102.0, 103.0],
        "low": [99.0, 100.0, 101.0], "close": [100.5, 101.5, 102.5],
        "EMA13": [99.0, 101.0, 102.0], "EMA20": [100.0, 100.0, 100.0],
        "EMA200": [100.0, 100.0, 100.0],
    })
    windows = [{"symbol": "RELIANCE", "tf": "15m", "start": times[0], "end": times[2]}]

    report = classify_fidelity(bars, [], [], windows)

    assert report.counts["skipped-correctly"] == 1
    assert report.rows[0]["signal_candle"] == times[1]


def test_read_owner_trades_ignores_blank_symbol(tmp_path, capsys) -> None:
    path = tmp_path / "owner_trades.csv"
    path.write_text(
        "symbol,tf,side,signal_candle,decision,stop_candle,exit_candle,exit_reason,why\n"
        ",15m,long,14-10-2026 14:15,take,,,,blank symbol\n"
        "RELIANCE,15m,long,14-10-2026 14:15,take,,,,valid\n",
        encoding="utf-8",
    )

    rows = read_owner_trades(path)

    assert len(rows) == 1
    assert rows[0]["symbol"] == "RELIANCE"
    assert "warning: skipping owner trade with empty symbol or tf" in capsys.readouterr().err

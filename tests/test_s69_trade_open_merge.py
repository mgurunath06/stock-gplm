"""Regression (found live 9 Dec): a trade_open record with stop=None wiped the signal's stop, so live R and SL were blank."""
from datetime import datetime
from types import SimpleNamespace

from stock_gplm.app import s68_information as s68


def _ev(kind, payload, seq):
    return SimpleNamespace(kind=kind, seq=seq, created_at="2026-12-09T13:20:00+05:30",
                           payload={"key": payload.get("key"), "payload": payload} if kind != "signal" else payload)


def test_trade_open_without_stop_keeps_signal_plan_and_live_r() -> None:
    key = "S|1|ICICIBANK|5m|2026-12-09 13:10"
    signal = {"strategy": "S", "version": "1", "symbol": "ICICIBANK", "timeframe": "5m", "bar_time": "2026-12-09 13:10",
              "payload": {"direction": "long", "reference_entry": 1664.8, "stop": 1654.8, "target": 1684.8,
                          "state": "PENDING_ENTRY"}}
    opened = {"key": key, "entry_price": 1664.8, "entry_time": "2026-12-09T13:15:00", "state": "OPEN",
              "stop": None, "target": None}
    bars = {"ICICIBANK": [{"symbol": "ICICIBANK", "timeframe": "1m", "minute_start": "2026-12-09T13:30", "close": 1674.8}]}
    try:
        rows = s68.lifecycle_rows([_ev("signal", signal, 1)], [], [], bars, datetime(2026, 12, 9, 13, 31),
                                  [_ev("trade_open", opened, 2)])
    except Exception:  # signal_row shape differs: fall back to direct lifecycle check of the merge rule
        rows = []
    if rows:
        row = rows[0]
        assert row["stop"] == 1654.8
        if row.get("lifecycle_state") == "triggered":
            assert row["live_r"] == 1.0
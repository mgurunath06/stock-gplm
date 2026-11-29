from __future__ import annotations

import numpy as np
import pandas as pd

from stock_gplm.app import strategy_dsl as dsl
from stock_gplm.app.live_lab import why_response
from stock_gplm.app.strategy_library import StrategyDef
from stock_gplm.app.trace import build_trace


def _strategy() -> StrategyDef:
    expression = "close > ema(close, 3) and volume > 100"
    return StrategyDef(
        doc={
            "id": "s11-volume-trend",
            "origin": "USER_DEFINED",
            "direction": "long",
            "entry": expression,
            "exit": {"max_hold_bars": 3},
            "applicability": {"symbols": "*", "timeframes": ["5m"]},
        },
        path="",
        root="",
        entry_node=dsl.parse(expression),
        version=7,
        sha256="abc123",
    )


def _frame(last_volume: float) -> pd.DataFrame:
    close = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
    start = pd.date_range("2026-11-27 09:15", periods=len(close), freq="5min", tz="Asia/Kolkata")
    return pd.DataFrame({
        "session": ["2026-11-27"] * len(close),
        "label": start.strftime("%Y-%m-%d %H:%M"),
        "open": close - 0.1,
        "high": close + 0.2,
        "low": close - 0.2,
        "close": close,
        "volume": [200.0, 200.0, 200.0, 200.0, last_volume],
        "end_ns": (start + pd.Timedelta(minutes=5)).astype("int64"),
    })


def test_firing_trace_has_identity_bar_and_every_condition_value() -> None:
    strategy, frame = _strategy(), _frame(200.0)
    trace = build_trace(strategy, dsl.Context.from_frame(frame, "5m", True), -1)

    assert trace["result"] is True
    assert (trace["strategy_id"], trace["version"], trace["definition_sha"]) == (
        "s11-volume-trend", 7, "abc123"
    )
    assert trace["bar"] == "2026-11-27 09:35"
    values = {condition["expression"]: condition for condition in trace["conditions"]}
    assert values["(close > ema(close, 3))"]["result"] is True
    assert values["(volume > 100)"]["result"] is True
    assert values["ema(close, 3)"]["value"] == 4.0
    assert all("result" in values[name] for name in (
        "((close > ema(close, 3)) and (volume > 100))",
        "(close > ema(close, 3))",
        "(volume > 100)",
    ))


def test_why_response_returns_the_specific_failed_condition_without_http() -> None:
    strategy, frame = _strategy(), _frame(50.0)

    class FakeLab:
        strats = [{
            "id": strategy.id,
            "definition": strategy,
            "tfs": {"5m"},
            "apply": lambda symbol, timeframe: symbol == "RELIANCE" and timeframe == "5m",
        }]

        def _stored_frame(self, symbol: str, tf: str, live: bool = False) -> pd.DataFrame:
            assert (symbol, tf, live) == ("RELIANCE", "5m", True)
            return frame

        def strategy_context(self, symbol: str, tf: str, selected: pd.DataFrame,
                             live: bool = False) -> dsl.Context:
            assert live is True
            return dsl.Context.from_frame(selected, tf, True)

    response = why_response(FakeLab(), {"symbol": "RELIANCE", "tf": "5m", "strategy": strategy.id})

    assert response["ok"] is True
    assert response["trace"]["bar"] == "2026-11-27 09:35"
    assert response["trace"]["result"] is False
    assert "volume was 50.0" in response["first_failing_condition"]
    assert "did not satisfy >" in response["first_failing_condition"]

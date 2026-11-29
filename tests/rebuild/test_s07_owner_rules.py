from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from stock_gplm.app import strategy_engine
from stock_gplm.app.strategy_engine import Exit, simulate
from stock_gplm.app.strategy_library import StrategyLibrary
from stock_gplm.m54.backtest import LaneMarket
from tests.fixtures.gen_long import generate_with_manifest


REPO = Path(__file__).resolve().parents[2]
OWNER_LIBRARY = REPO / "config" / "strategies" / "library" / "owner"


@pytest.fixture(scope="module")
def long_fixture():
    frame, manifest = generate_with_manifest(seed=7, sessions=60, symbols=["RELIANCE"])
    assert manifest["sessions"] == 60
    return frame


def _market(long_fixture, times: list[str], close: list[float] | None = None) -> LaneMarket:
    source = long_fixture.set_index(long_fixture["timestamp"].dt.strftime("%Y-%m-%d %H:%M"))
    picked = source.loc[times]
    values = np.asarray(close if close is not None else picked["close"], dtype=float)
    n = len(values)
    end_ns = np.asarray([ts.value for ts in picked["timestamp"]], dtype=np.int64)
    sessions = picked["timestamp"].dt.strftime("%Y-%m-%d").to_numpy()
    return LaneMarket(
        timeframe="15m",
        sessions=sessions,
        session_id=np.zeros(n, dtype=np.int64),
        end_ns=end_ns,
        open=values.copy(),
        high=values + 0.2,
        low=values - 0.2,
        close=values.copy(),
        volume=np.asarray(picked["volume"], dtype=float),
        natr=np.full(n, 0.01),
        blocked=np.zeros(n, dtype=bool),
        no_signal=np.zeros(n, dtype=bool),
        intraday=True,
        bars_per_year=25 * 252,
    )


def _regime_exit(*, on_target: str = "trail") -> Exit:
    return Exit.of(
        {
            "max_hold_bars": 2000,
            "stop_atr": None,
            "target_atr": None,
            "trail_atr": None,
            "overnight": True,
            "ema_regime": {
                "anchor": 200,
                "trail": 20,
                "target": "live",
                "margin": 0.001,
                "breach_fill": "close",
                "on_target": on_target,
            },
        }
    )


@pytest.mark.parametrize(
    ("short", "close", "anchor", "high", "low"),
    [
        (False, [100.0, 100.0, 105.0], 105.0, 105.0, 99.8),
        (True, [100.0, 100.0, 95.0], 95.0, 100.2, 95.0),
    ],
)
def test_ema200_ahead_target_is_hit(long_fixture, monkeypatch, short, close, anchor, high, low):
    market = _market(
        long_fixture,
        ["2026-01-05 09:15", "2026-01-05 09:30", "2026-01-05 09:45"],
        close,
    )
    market.high[1], market.low[1] = high, low
    ema = {200: np.full(3, anchor), 20: np.full(3, 100.0)}
    monkeypatch.setattr(strategy_engine, "_ema_of", lambda _market, span: ema[span])
    trade = simulate(
        market,
        np.array([True, False, False]),
        (0, 3),
        _regime_exit(on_target="exit"),
        0.0,
        0.0,
        short=short,
    )[0]
    assert trade["exit_reason"] in {"TARGET", "TARGET_GAP"}
    assert trade["exit_index"] == 1


@pytest.mark.parametrize(
    ("short", "close", "anchor", "trail"),
    [
        (False, [110.0, 99.0, 99.0], 100.0, 100.0),
        (True, [90.0, 101.0, 101.0], 100.0, 100.0),
    ],
)
def test_ema20_exit_uses_completed_close(long_fixture, monkeypatch, short, close, anchor, trail):
    market = _market(
        long_fixture,
        ["2026-01-05 09:15", "2026-01-05 09:30", "2026-01-05 09:45"],
        close,
    )
    ema = {200: np.full(3, anchor), 20: np.full(3, trail)}
    monkeypatch.setattr(strategy_engine, "_ema_of", lambda _market, span: ema[span])
    trade = simulate(
        market,
        np.array([True, False, False]),
        (0, 3),
        _regime_exit(),
        0.0,
        0.0,
        short=short,
    )[0]
    assert trade["exit_reason"] == "EMA_BREACH"
    assert trade["exit_index"] == 1
    assert trade["exit_price"] == close[1]


def test_short_cutoff_and_square_off_are_applied(long_fixture):
    times = [
        "2026-01-05 14:15",
        "2026-01-05 14:30",
        "2026-01-05 14:45",
        "2026-01-05 15:00",
        "2026-01-05 15:15",
    ]
    market = _market(long_fixture, times, [100.0] * len(times))
    policy = Exit.of(
        {
            "max_hold_bars": 2000,
            "stop_atr": None,
            "target_atr": None,
            "trail_atr": None,
            "overnight": False,
            "entry_cutoff": "14:45",
            "square_off": "15:15",
        }
    )
    refused = simulate(
        market,
        np.array([False, False, False, True, False]),
        (0, len(times)),
        policy,
        0.0,
        0.0,
        short=True,
    )
    assert refused == []

    trade = simulate(
        market,
        np.array([True, False, False, False, False]),
        (0, len(times)),
        policy,
        0.0,
        0.0,
        short=True,
    )[0]
    assert trade["exit_reason"] == "SESSION_CLOSE"
    assert trade["exit_index"] == 4


def test_owner_json_loads_in_draft_from_a_temp_writable_library(tmp_path):
    source = OWNER_LIBRARY / "ema13x20.json"
    read_root = tmp_path / "shipped-library"
    read_root.mkdir()
    (read_root / source.name).write_bytes(source.read_bytes())
    writable = tmp_path / "strategy-library"
    result = StrategyLibrary([read_root], writable).load(record=False)
    expected = {
        "owner-ema13x20-long",
        "owner-ema13x20-short",
        "owner-ema13x200-milestone-long",
        "owner-ema13x200-milestone-short",
    }
    assert result.invalid == []
    assert set(result.strategies) == expected
    assert {strategy.state for strategy in result.strategies.values()} == {"Draft"}
    assert all(strategy.timeframes == ["15m"] for strategy in result.strategies.values())
    for strategy in result.strategies.values():
        assert strategy.doc["applicability"]["groups"] == ["NIFTY200"]
    for sid in expected:
        if result.strategies[sid].direction == "short":
            exit_doc = result.strategies[sid].doc["exit"]
            assert exit_doc["entry_cutoff"] == "14:45"
            assert exit_doc["square_off"] == "15:15"
            assert "square-off 15:15 IST" in Exit.of(exit_doc).text(None, short=True)

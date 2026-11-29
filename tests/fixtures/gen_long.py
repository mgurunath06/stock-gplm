"""Deterministic, in-memory long fixture for rebuild tests.

The fixture deliberately contains recognizable technical-analysis events.  It is
synthetic test data, not a model of real NSE prices.
"""

from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy
from typing import Any

import numpy as np
import pandas as pd


SESSION_START = "2026-01-05"
MINUTES_PER_SESSION = 375
DEFAULT_SYMBOLS = ("RELIANCE", "HDFCBANK", "INFY")
_TIMEFRAMES = (5, 15, 60)


def _symbol_names(symbols: int | Sequence[str]) -> tuple[str, ...]:
    if isinstance(symbols, int):
        if symbols < 1:
            raise ValueError("symbols must be positive")
        extra = tuple(f"SYNTH{i:03d}" for i in range(1, symbols + 1))
        return (DEFAULT_SYMBOLS + extra)[:symbols]
    names = tuple(str(symbol) for symbol in symbols)
    if not names or any(not symbol for symbol in names):
        raise ValueError("symbols must contain non-empty names")
    if len(set(names)) != len(names):
        raise ValueError("symbols must be unique")
    return names


def _timestamps(sessions: int) -> tuple[pd.DatetimeIndex, np.ndarray, np.ndarray]:
    if sessions < 1:
        raise ValueError("sessions must be positive")
    days = pd.bdate_range(SESSION_START, periods=sessions, tz="Asia/Kolkata")
    offsets = pd.to_timedelta(9 * 60 + 15 + np.arange(MINUTES_PER_SESSION), unit="m")
    # Built from Timestamp arithmetic, not raw integers, so it is correct under
    # any pandas datetime resolution (pandas 3 no longer defaults to ns).
    timestamps = days.repeat(MINUTES_PER_SESSION) + np.tile(offsets, sessions)
    session_number = np.repeat(np.arange(1, sessions + 1), MINUTES_PER_SESSION)
    minute_number = np.tile(np.arange(MINUTES_PER_SESSION), sessions)
    return timestamps, session_number, minute_number


def _event_row(
    kind: str,
    symbol: str,
    timestamp: pd.Timestamp,
    **details: Any,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "symbol": symbol,
        "timestamp": timestamp.isoformat(),
        **details,
    }


def _ema(values: np.ndarray, span: int, min_periods: int = 0) -> np.ndarray:
    return (
        pd.Series(values, copy=False)
        .ewm(span=span, adjust=False, min_periods=min_periods)
        .mean()
        .to_numpy()
    )


def _nearest_cross(
    ema13: np.ndarray, ema20: np.ndarray, target: int, radius: int
) -> int:
    crossed = np.flatnonzero(
        (ema13[1:] > ema20[1:]) & (ema13[:-1] <= ema20[:-1])
    ) + 1
    nearby = crossed[np.abs(crossed - target) <= radius]
    if nearby.size == 0:
        raise AssertionError("planted EMA cross was not generated")
    return int(nearby[np.argmin(np.abs(nearby - target))])


def _higher_timeframe_ema(
    close: np.ndarray,
    session_number: np.ndarray,
    minute_number: np.ndarray,
    timeframe: int,
) -> np.ndarray:
    buckets_per_session = (MINUTES_PER_SESSION + timeframe - 1) // timeframe
    bucket = (session_number - 1) * buckets_per_session + minute_number // timeframe
    end_positions = np.r_[np.flatnonzero(bucket[1:] != bucket[:-1]), len(bucket) - 1]
    bar_ema = _ema(close[end_positions], span=200, min_periods=200)
    minute_ema = np.full(close.shape, np.nan)
    minute_ema[end_positions] = bar_ema
    return pd.Series(minute_ema, copy=False).ffill().to_numpy()


def generate(
    seed: int,
    sessions: int = 80,
    symbols: int | Sequence[str] = 3,
) -> pd.DataFrame:
    """Return deterministic minute OHLCV data with a manifest in ``df.attrs``.

    Timestamps cover 09:15 through 15:29 Asia/Kolkata on weekdays.  The
    manifest is also available through :func:`manifest` and
    :func:`generate_with_manifest`.
    """

    if sessions < 60:
        raise ValueError("the long fixture needs at least 60 sessions")
    names = _symbol_names(symbols)
    timestamps, session_number, minute_number = _timestamps(sessions)
    rows_per_symbol = len(timestamps)
    frames: list[pd.DataFrame] = []
    events: list[dict[str, Any]] = []

    for symbol_index, symbol in enumerate(names):
        rng = np.random.default_rng(np.random.SeedSequence([int(seed), symbol_index]))
        returns = rng.normal(0.000015, 0.00045, rows_per_symbol)
        returns += 0.00008 * np.sin(np.arange(rows_per_symbol) / 211.0)

        near_target = 10 * MINUTES_PER_SESSION + 120
        returns[near_target - 90 : near_target] = -0.00055
        returns[near_target : near_target + 100] = 0.00072

        far_target = 18 * MINUTES_PER_SESSION + 150
        returns[far_target - 80 : far_target] = -0.0009
        returns[far_target] = 0.23 + symbol_index * 0.01

        pullback = 25 * MINUTES_PER_SESSION + 210
        returns[pullback - 100 : pullback] = 0.00065

        above_target = 44 * MINUTES_PER_SESSION + 180
        below_target = 54 * MINUTES_PER_SESSION + 180
        returns[above_target] = 0.38
        returns[below_target] = -0.55

        close = (95.0 + 37.0 * symbol_index) * np.exp(np.cumsum(returns))
        open_ = np.r_[close[0] / np.exp(returns[0]), close[:-1]]
        spread = rng.uniform(0.0002, 0.0014, rows_per_symbol)
        high = np.maximum(open_, close) * (1.0 + spread)
        low = np.minimum(open_, close) * (1.0 - spread)
        volume = rng.integers(100, 25_000, rows_per_symbol, dtype=np.int64)

        ema13 = _ema(close, 13)
        ema20 = _ema(close, 20)
        near_cross = _nearest_cross(ema13, ema20, near_target, 160)
        far_cross = _nearest_cross(ema13, ema20, far_target, 5)
        for proximity, position in (("near", near_cross), ("far", far_cross)):
            distance = abs(close[position] / ema13[position] - 1.0)
            events.append(
                _event_row(
                    "ema13_ema20_cross",
                    symbol,
                    timestamps[position],
                    proximity=proximity,
                    direction="up",
                    close_to_ema13_pct=round(distance * 100.0, 8),
                )
            )

        low[pullback] = ema13[pullback]
        events.append(
            _event_row(
                "ema13_pullback",
                symbol,
                timestamps[pullback],
                ema13=round(float(ema13[pullback]), 8),
            )
        )

        swing_low = 31 * MINUTES_PER_SESSION + 190
        low[swing_low] = min(low[swing_low - 2 : swing_low + 3]) * 0.94
        events.append(
            _event_row(
                "swing_low",
                symbol,
                timestamps[swing_low],
                lookaround_bars=2,
            )
        )

        indicator_columns: dict[str, np.ndarray] = {}
        for timeframe in _TIMEFRAMES:
            values = _higher_timeframe_ema(
                close, session_number, minute_number, timeframe
            )
            indicator_columns[f"ema200_{timeframe}m"] = values
            valid = np.flatnonzero(~np.isnan(values) & (session_number >= 40))
            ratios = close[valid] / values[valid]
            for relation, local_index in (
                ("above", int(np.argmax(ratios))),
                ("below", int(np.argmin(ratios))),
            ):
                position = int(valid[local_index])
                events.append(
                    _event_row(
                        "far_from_ema200",
                        symbol,
                        timestamps[position],
                        timeframe_minutes=timeframe,
                        relation=relation,
                        distance_pct=round(
                            abs(close[position] / values[position] - 1.0) * 100.0,
                            8,
                        ),
                    )
                )

        frames.append(
            pd.DataFrame(
                {
                    "timestamp": timestamps,
                    "symbol": symbol,
                    "session": session_number,
                    "minute": minute_number,
                    "open": open_,
                    "high": high,
                    "low": low,
                    "close": close,
                    "volume": volume,
                    "ema13": ema13,
                    "ema20": ema20,
                    **indicator_columns,
                }
            )
        )

    result = pd.concat(frames, ignore_index=True)
    complete_60m_sessions = (
        result["ema200_60m"]
        .notna()
        .groupby(result["session"], sort=True)
        .all()
    )
    first_60m_ema200_session = int(complete_60m_sessions[complete_60m_sessions].index[0])
    result.attrs["manifest"] = {
        "seed": int(seed),
        "sessions": sessions,
        "symbols": list(names),
        "timezone": "Asia/Kolkata",
        "session_minutes": "09:15-15:29",
        "first_60m_ema200_session": first_60m_ema200_session,
        "events": events,
    }
    return result


def manifest(frame: pd.DataFrame) -> dict[str, Any]:
    """Return a defensive copy of a generated frame's event manifest."""

    try:
        return deepcopy(frame.attrs["manifest"])
    except KeyError as exc:
        raise ValueError("frame has no long-fixture manifest") from exc


def generate_with_manifest(
    seed: int,
    sessions: int = 80,
    symbols: int | Sequence[str] = 3,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Return the generated frame and its JSON-serializable event manifest."""

    frame = generate(seed=seed, sessions=sessions, symbols=symbols)
    return frame, manifest(frame)

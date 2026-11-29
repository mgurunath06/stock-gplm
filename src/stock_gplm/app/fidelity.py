"""Owner fidelity answer key for the declarative EMA13xEMA20 strategy.

Inputs are read-only CSV files:

``config/research/owner_trades.csv``
    ``symbol,tf,side,signal_candle,decision,stop_candle,exit_candle,exit_reason,why``.
    Times are candle starts in IST formatted ``DD-MM-YYYY HH:MM`` exactly as
    TradingView shows them.  Only ``decision=take`` is a positive; every other
    decision in a reviewed window is a deliberate skip.

``config/research/reviewed_windows.csv``
    Owner-maintained ``symbol,tf,start,end`` rows.  Start and end use the same
    IST candle-start format and are inclusive.  This module defines and parses
    the format but never creates or changes the file.

Inside a reviewed window, every EMA13/EMA20 or EMA13/EMA200 cross without an
owner take is a deliberate negative.  A strategy fire for it is ``extra``; no
fire is ``skipped-correctly``.  Fires outside reviewed windows are
``unreviewed`` and are reported separately, never as errors.  A caught positive
has the same symbol, timeframe and side and lands within one candle of the
owner mark.

The pure :func:`classify_fidelity` core has no file or library dependencies.
The CLI loads local bars through the existing research loader, evaluates the
shipped owner strategies through :class:`StrategyLibrary` and the DSL, and
uses :func:`strategy_engine.owner_pullback_fill` for the reported entry.
"""
from __future__ import annotations

import argparse
import ast
import csv
import json
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

from . import strategy_dsl as dsl
from .strategy_engine import owner_pullback_fill
from .strategy_library import StrategyDef, StrategyLibrary
from ..m54.backtest import LaneMarket

REPO = Path(__file__).resolve().parents[3]
OWNER_TRADES = REPO / "config" / "research" / "owner_trades.csv"
REVIEWED_WINDOWS = REPO / "config" / "research" / "reviewed_windows.csv"
LIBRARY_ROOT = REPO / "config" / "strategies" / "library"
TIME_FORMAT = "%d-%m-%Y %H:%M"
TF_MINUTES = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "60m": 60}
COUNT_KEYS = ("caught", "missed", "extra", "skipped-correctly", "unreviewed")


@dataclass(frozen=True)
class FidelityReport:
    counts: dict[str, int]
    rows: list[dict[str, Any]]

    def to_frame(self) -> pd.DataFrame:
        return pd.DataFrame(self.rows)


def _records(value: pd.DataFrame | Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if isinstance(value, pd.DataFrame):
        return value.to_dict("records")
    return [dict(row) for row in value]


def _time(value: Any) -> pd.Timestamp:
    if isinstance(value, pd.Timestamp):
        ts = value
    elif isinstance(value, str):
        try:
            ts = pd.Timestamp(pd.to_datetime(value.strip(), format=TIME_FORMAT))
        except ValueError:
            ts = pd.Timestamp(value)
    else:
        ts = pd.Timestamp(value)
    if ts.tzinfo is not None:
        ts = ts.tz_convert("Asia/Kolkata").tz_localize(None)
    return ts.floor("min")


def _read_csv(path: Path, required: Sequence[str]) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = set(required) - set(reader.fieldnames or ())
        if missing:
            raise ValueError(f"{path}: missing columns {sorted(missing)}")
        return [{key: (value or "").strip() for key, value in row.items()} for row in reader]


def read_owner_trades(path: Path = OWNER_TRADES, *, symbol: str | None = None,
                      tf: str | None = None) -> list[dict[str, Any]]:
    required = ("symbol", "tf", "side", "signal_candle", "decision", "stop_candle",
                "exit_candle", "exit_reason", "why")
    out: list[dict[str, Any]] = []
    for row in _read_csv(Path(path), required):
        if not row["symbol"] or not row["tf"]:
            print(f"warning: skipping owner trade with empty symbol or tf: {row}", file=sys.stderr)
            continue
        row["symbol"] = row["symbol"].upper().removesuffix("-EQ")
        row["tf"] = row["tf"].lower()
        row["side"] = row["side"].lower()
        row["decision"] = row["decision"].lower()
        if symbol and row["symbol"] != symbol.upper().removesuffix("-EQ"):
            continue
        if tf and row["tf"] != tf.lower():
            continue
        row["signal_candle"] = _time(row["signal_candle"])
        out.append(row)
    return out


def read_reviewed_windows(path: Path = REVIEWED_WINDOWS, *, symbol: str | None = None,
                          tf: str | None = None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in _read_csv(Path(path), ("symbol", "tf", "start", "end")):
        row["symbol"] = row["symbol"].upper().removesuffix("-EQ")
        row["tf"] = row["tf"].lower()
        if symbol and row["symbol"] != symbol.upper().removesuffix("-EQ"):
            continue
        if tf and row["tf"] != tf.lower():
            continue
        row["start"], row["end"] = _time(row["start"]), _time(row["end"])
        if row["end"] < row["start"]:
            raise ValueError(f"reviewed window ends before it starts: {row}")
        out.append(row)
    return out


def _prepare_bars(bars: pd.DataFrame) -> pd.DataFrame:
    if bars.empty:
        raise ValueError("bars must not be empty")
    frame = bars.copy()
    time_col = next((name for name in ("signal_candle", "time", "timestamp") if name in frame), None)
    if time_col is None:
        raise ValueError("bars need signal_candle, time, or timestamp")
    frame["signal_candle"] = [_time(value) for value in frame[time_col]]
    for name in ("open", "high", "low", "close"):
        if name not in frame:
            raise ValueError(f"bars need {name}")
        frame[name] = pd.to_numeric(frame[name], errors="raise").astype(float)
    if "volume" not in frame:
        frame["volume"] = 0.0
    frame["symbol"] = frame.get("symbol", "").astype(str).str.upper().str.removesuffix("-EQ") \
        if "symbol" in frame else ""
    frame["tf"] = frame.get("tf", "").astype(str).str.lower() if "tf" in frame else ""
    frame = frame.sort_values(["symbol", "tf", "signal_candle"], kind="stable").reset_index(drop=True)
    for period in (13, 20, 200):
        canonical = f"EMA{period}"
        supplied = next((name for name in (canonical, canonical.lower(), f"ema_{period}") if name in frame), None)
        if supplied:
            frame[canonical] = pd.to_numeric(frame[supplied], errors="raise").astype(float)
        else:
            frame[canonical] = frame.groupby(["symbol", "tf"], sort=False)["close"].transform(
                lambda values, n=period: pd.Series(dsl.ema(values.to_numpy(float), n), index=values.index)
            )
    frame["bar_index"] = frame.groupby(["symbol", "tf"], sort=False).cumcount()
    return frame


def _key(row: Mapping[str, Any]) -> tuple[str, str]:
    return (str(row.get("symbol", "")).upper().removesuffix("-EQ"), str(row.get("tf", "")).lower())


def _normalise_events(rows: pd.DataFrame | Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out = _records(rows)
    for row in out:
        row["symbol"], row["tf"] = _key(row)
        row["side"] = str(row.get("side", "long")).lower()
        row["signal_candle"] = _time(row.get("signal_candle", row.get("time")))
        if "decision" in row:
            row["decision"] = str(row["decision"]).strip().lower()
    return out


def _bar_lookup(frame: pd.DataFrame) -> tuple[dict[tuple[str, str], pd.DataFrame], dict[tuple[str, str, pd.Timestamp], int]]:
    groups: dict[tuple[str, str], pd.DataFrame] = {}
    positions: dict[tuple[str, str, pd.Timestamp], int] = {}
    for key, group in frame.groupby(["symbol", "tf"], sort=False):
        group = group.reset_index(drop=True)
        groups[key] = group
        for index, value in enumerate(group["signal_candle"]):
            positions[(key[0], key[1], value)] = index
    return groups, positions


def _position(row: Mapping[str, Any], positions: Mapping[tuple[str, str, pd.Timestamp], int]) -> int | None:
    symbol, tf = _key(row)
    return positions.get((symbol, tf, _time(row["signal_candle"])))


def _inside(row: Mapping[str, Any], windows: Sequence[Mapping[str, Any]]) -> bool:
    symbol, tf = _key(row)
    when = _time(row["signal_candle"])
    return any(_key(window) == (symbol, tf) and _time(window["start"]) <= when <= _time(window["end"])
               for window in windows)


def _candle(row: Mapping[str, Any], group: pd.DataFrame, pos: int) -> dict[str, Any]:
    bar = group.iloc[pos]
    result = {
        "symbol": _key(row)[0], "tf": _key(row)[1], "side": str(row.get("side", "long")).lower(),
        "signal_candle": bar["signal_candle"],
        "open": float(bar["open"]), "high": float(bar["high"]), "low": float(bar["low"]),
        "close": float(bar["close"]), "EMA13": float(bar["EMA13"]), "EMA20": float(bar["EMA20"]),
        "EMA200": float(bar["EMA200"]),
    }
    for name in ("fire_candle", "entry_candle", "entry_price", "strategy_id"):
        if name in row:
            result[name] = row[name]
    return result


def _crosses(frame: pd.DataFrame) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, pd.Timestamp]] = set()
    for (symbol, tf), group in frame.groupby(["symbol", "tf"], sort=False):
        fast = group["EMA13"].to_numpy(float)
        times = group["signal_candle"].to_numpy()
        for slow_name in ("EMA20", "EMA200"):
            slow = group[slow_name].to_numpy(float)
            valid = np.isfinite(fast) & np.isfinite(slow)
            long = valid & (fast > slow) & (np.roll(fast, 1) <= np.roll(slow, 1))
            short = valid & (fast < slow) & (np.roll(fast, 1) >= np.roll(slow, 1))
            long[0] = short[0] = False
            for side, mask in (("long", long), ("short", short)):
                for index in np.flatnonzero(mask):
                    when = pd.Timestamp(times[index])
                    key = (symbol, tf, side, when)
                    if key not in seen:
                        seen.add(key)
                        out.append({"symbol": symbol, "tf": tf, "side": side, "signal_candle": when})
    return out


def classify_fidelity(bars: pd.DataFrame, fires: pd.DataFrame | Iterable[Mapping[str, Any]],
                      takes: pd.DataFrame | Iterable[Mapping[str, Any]],
                      windows: pd.DataFrame | Iterable[Mapping[str, Any]]) -> FidelityReport:
    """Classify one fidelity review without reading files or changing state."""
    frame = _prepare_bars(bars)
    fire_rows = _normalise_events(fires)
    owner_rows = _normalise_events(takes)
    positives = [row for row in owner_rows if row.get("decision", "take") == "take"]
    window_rows = _records(windows)
    for row in window_rows:
        row["symbol"], row["tf"] = _key(row)
        row["start"], row["end"] = _time(row["start"]), _time(row["end"])

    groups, positions = _bar_lookup(frame)
    fire_pos = [_position(row, positions) for row in fire_rows]
    take_pos = [_position(row, positions) for row in positives]
    used_fires: set[int] = set()
    owner_crosses: set[tuple[str, str, str, int]] = set()
    rows: list[dict[str, Any]] = []

    for take_index, take in enumerate(positives):
        pos = take_pos[take_index]
        candidates = [
            (abs(int(fire_pos[index]) - int(pos)), index)
            for index, fire in enumerate(fire_rows)
            if index not in used_fires and pos is not None and fire_pos[index] is not None
            and _key(fire) == _key(take) and fire["side"] == take["side"]
            and abs(int(fire_pos[index]) - int(pos)) <= 1
        ]
        if candidates:
            _, fire_index = min(candidates)
            used_fires.add(fire_index)
            fire, matched_pos = fire_rows[fire_index], int(fire_pos[fire_index])
            row = _candle(fire, groups[_key(fire)], matched_pos)
            row.update(category="caught", owner_signal_candle=take["signal_candle"])
            rows.append(row)
        else:
            if pos is None:
                raise ValueError(f"owner take is not present in bars: {take}")
            row = _candle(take, groups[_key(take)], int(pos))
            row.update(category="missed", owner_signal_candle=take["signal_candle"])
            rows.append(row)

    crosses = _crosses(frame)
    cross_pos = [_position(row, positions) for row in crosses]
    for cross_index, cross in enumerate(crosses):
        pos = int(cross_pos[cross_index])
        if any(take_pos[index] is not None and _key(take) == _key(cross) and take["side"] == cross["side"]
               and abs(int(take_pos[index]) - pos) <= 1 for index, take in enumerate(positives)):
            owner_crosses.add((*_key(cross), cross["side"], pos))

    for index, fire in enumerate(fire_rows):
        if index in used_fires:
            continue
        pos = fire_pos[index]
        if pos is None:
            raise ValueError(f"strategy fire is not present in bars: {fire}")
        row = _candle(fire, groups[_key(fire)], int(pos))
        row["category"] = "extra" if _inside(fire, window_rows) else "unreviewed"
        rows.append(row)

    for index, cross in enumerate(crosses):
        pos = int(cross_pos[index])
        cross_key = (*_key(cross), cross["side"], pos)
        if cross_key in owner_crosses or not _inside(cross, window_rows):
            continue
        fired = any(_key(fire) == _key(cross) and fire["side"] == cross["side"]
                    and fire_pos[fire_index] is not None and abs(int(fire_pos[fire_index]) - pos) <= 1
                    for fire_index, fire in enumerate(fire_rows))
        if not fired:
            row = _candle(cross, groups[_key(cross)], pos)
            row["category"] = "skipped-correctly"
            rows.append(row)

    order = {name: index for index, name in enumerate(COUNT_KEYS)}
    rows.sort(key=lambda row: (order[row["category"]], row["symbol"], row["tf"], row["signal_candle"], row["side"]))
    return FidelityReport({key: sum(row["category"] == key for row in rows) for key in COUNT_KEYS}, rows)


def _context(frame: pd.DataFrame, tf: str) -> dsl.Context:
    minutes = TF_MINUTES.get(tf, 0)
    data = frame.copy()
    data["session"] = data["signal_candle"].dt.date.astype(str)
    end = data["signal_candle"] + pd.to_timedelta(minutes, unit="m")
    data["end_ns"] = end.astype("datetime64[ns]").astype(np.int64)
    data["minute_of_session"] = data["signal_candle"].dt.hour * 60 + data["signal_candle"].dt.minute
    return dsl.Context.from_frame(data, tf, intraday=tf in TF_MINUTES)


def _market(frame: pd.DataFrame, tf: str) -> LaneMarket:
    ctx = _context(frame, tf)
    sessions = np.asarray(ctx.session)
    _, session_ids = np.unique(sessions, return_inverse=True)
    n = len(frame)
    return LaneMarket(tf, sessions, session_ids.astype(np.int64), ctx.end_ns, ctx.open, ctx.high, ctx.low,
                      ctx.close, ctx.volume, np.full(n, np.nan), np.zeros(n, bool), np.zeros(n, bool),
                      tf in TF_MINUTES, 98_550.0)


def _entry_args(strategy: StrategyDef) -> tuple[int, int, float, int, str, int]:
    text = dsl.unparse(dsl.substitute(strategy.entry_node, strategy.defaults()))
    match = re.fullmatch(r"ema_pullback_entry\((.*)\)", text)
    if not match:
        raise ValueError(f"{strategy.id}: expected ema_pullback_entry, got {text}")
    parsed = ast.parse(f"f({match.group(1)})", mode="eval").body
    assert isinstance(parsed, ast.Call)
    values = [ast.literal_eval(arg) for arg in parsed.args]
    defaults: list[Any] = [13, 20, 0.003, 400, strategy.direction, 20]
    values += defaults[len(values):]
    return int(values[0]), int(values[1]), float(values[2]), int(values[3]), str(values[4]), int(values[5])


def strategy_fires(bars: pd.DataFrame, *, symbol: str, tf: str,
                   library_root: Path = LIBRARY_ROOT) -> list[dict[str, Any]]:
    """Evaluate the shipped owner library definitions and attach causal fills."""
    frame = _prepare_bars(bars)
    symbol = symbol.upper().removesuffix("-EQ")
    tf = tf.lower()
    frame = frame[(frame["symbol"].isin(("", symbol))) & (frame["tf"].isin(("", tf)))].copy()
    frame["symbol"], frame["tf"] = symbol, tf
    frame = frame.reset_index(drop=True)
    ctx, market = _context(frame, tf), _market(frame, tf)
    with tempfile.TemporaryDirectory(prefix="stock-gplm-s08-") as writable:
        loaded = StrategyLibrary([Path(library_root)], Path(writable)).load(record=False)
        if loaded.invalid:
            raise ValueError(f"invalid strategy library: {loaded.invalid}")
        strategies = [strategy for strategy_id, strategy in sorted(loaded.strategies.items())
                      if strategy_id.startswith("owner-")]

    fires: list[dict[str, Any]] = []
    for strategy in strategies:
        if tf not in strategy.timeframes or not strategy.applies(symbol, tf, {"NIFTY200": [symbol]}):
            continue
        fast_n, slow_n, distance, wait, side, cancel_n = _entry_args(strategy)
        mask = np.asarray(dsl.signal(strategy.entry_node, ctx, strategy.defaults()), bool)
        fast = np.asarray(dsl.ema(ctx.close, fast_n), float)
        slow = np.asarray(dsl.ema(ctx.close, slow_n), float)
        previous_fast, previous_slow = np.roll(fast, 1), np.roll(slow, 1)
        cross = ((fast < slow) & (previous_fast >= previous_slow)) if side == "short" else \
            ((fast > slow) & (previous_fast <= previous_slow))
        cross[0] = False
        candidates: dict[int, tuple[int, float]] = {}
        for signal_index in np.flatnonzero(cross):
            fill = owner_pullback_fill(market, int(signal_index), short=side == "short", fast=fast_n,
                                       cancel=cancel_n, max_dist_pct=distance, max_wait=wait)
            if fill is None:
                continue
            entry_index, price = fill
            near = abs(float(ctx.close[signal_index]) - float(fast[signal_index])) / float(fast[signal_index]) <= distance
            fire_index = int(signal_index) if near else int(entry_index)
            if fire_index < len(mask) and mask[fire_index]:
                candidates[fire_index] = (int(signal_index), float(price))
        for fire_index, (signal_index, price) in sorted(candidates.items()):
            fires.append({
                "symbol": symbol, "tf": tf, "side": side,
                "signal_candle": frame.at[signal_index, "signal_candle"],
                "fire_candle": frame.at[fire_index, "signal_candle"],
                "entry_candle": frame.at[fire_index + 1 if fire_index == signal_index else fire_index, "signal_candle"],
                "entry_price": price, "strategy_id": strategy.id,
            })
    return fires


def _local_bars(symbol: str, tf: str) -> pd.DataFrame:
    from . import tune_eval

    tuning = json.loads((REPO / "config" / "tuning" / "tuning.json").read_text(encoding="utf-8"))
    spec = tuning["timeframes"][tf]
    loaded = tune_eval._load(symbol, str(REPO / spec["config"]), [tf], bool(spec["use_minute"]))  # noqa: SLF001
    if tf not in loaded:
        raise ValueError(f"no local {tf} bars for {symbol}")
    market = loaded[tf]["m"]
    minutes = TF_MINUTES.get(tf, 0)
    starts = (pd.to_datetime(np.asarray(market.end_ns), unit="ns", utc=True).tz_convert("Asia/Kolkata")
              - pd.to_timedelta(minutes, unit="m")).tz_localize(None)
    return pd.DataFrame({
        "symbol": symbol.upper().removesuffix("-EQ"), "tf": tf, "signal_candle": starts,
        "open": market.open, "high": market.high, "low": market.low, "close": market.close,
        "volume": market.volume,
    })


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--tf", required=True)
    parser.add_argument("--owner-trades", type=Path, default=OWNER_TRADES)
    parser.add_argument("--reviewed-windows", type=Path, default=REVIEWED_WINDOWS)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    symbol, tf = args.symbol.upper().removesuffix("-EQ"), args.tf.lower()
    bars = _local_bars(symbol, tf)
    report = classify_fidelity(
        bars, strategy_fires(bars, symbol=symbol, tf=tf),
        read_owner_trades(args.owner_trades, symbol=symbol, tf=tf),
        read_reviewed_windows(args.reviewed_windows, symbol=symbol, tf=tf),
    )
    output = args.output or REPO / "reports" / "fidelity" / f"{symbol}-{tf}.csv"
    output.parent.mkdir(parents=True, exist_ok=True)
    report.to_frame().to_csv(output, index=False, encoding="utf-8")
    print(json.dumps(report.counts, sort_keys=True))
    print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())

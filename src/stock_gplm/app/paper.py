"""Pure paper-trade tracking for alerts stored in the shared event log."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta
import math
from typing import Any
from zoneinfo import ZoneInfo

from .costs import leg, slippage_bps, validate_schedule
from .eventlog import EventLog


DEFAULT_SLIPPAGE_PCT = 0.0005  # 0.05% on each fill when costs do not specify it.
IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True, slots=True)
class PaperCosts:
    """Fractional per-fill assumptions used by the paper tracker."""

    slippage: float = DEFAULT_SLIPPAGE_PCT
    buy_charges: float = 0.0
    sell_charges: float = 0.0


def track_paper_trade(
    alert: Mapping[str, Any],
    bars: Sequence[Mapping[str, Any]],
    *,
    costs: Mapping[str, Any] | None = None,
    square_off: str = "15:15",
) -> dict[str, Any] | None:
    """Return one closed paper outcome, or ``None`` while entry/exit is pending.

    Bars must be reconciled one-minute bars. Entry is considered only after the
    signal candle has closed. Stops are checked before targets on an ambiguous
    bar, matching the existing cost/fill convention.
    """

    direction = str(alert.get("direction", "long")).casefold()
    if direction not in {"long", "short"}:
        raise ValueError("paper alert direction must be 'long' or 'short'")
    signal_time = _timestamp(alert.get("bar_time"))
    signal_close = signal_time + _timeframe_delta(str(alert.get("timeframe", "1m")))
    ordered = sorted((_bar(row) for row in bars), key=lambda row: row["time"])
    eligible = [row for row in ordered if row["time"] >= signal_close]
    if not eligible:
        return None

    model = _paper_costs(costs or {}, _profile(alert, direction))
    limit = _entry_limit(alert)
    entry_bar: dict[str, Any] | None = None
    entry_raw: float | None = None
    for row in eligible:
        if limit is None:
            entry_bar, entry_raw = row, row["open"]
            break
        if direction == "long" and row["low"] <= limit:
            entry_bar, entry_raw = row, min(row["open"], limit)
            break
        if direction == "short" and row["high"] >= limit:
            entry_bar, entry_raw = row, max(row["open"], limit)
            break
    if entry_bar is None or entry_raw is None:
        return None

    entry_price = _adverse_fill(entry_raw, direction, entering=True, slippage=model.slippage)
    stop = _optional_number(alert.get("stop"))
    stop_is_trailing = False
    target = _optional_number(alert.get("target"))
    initial_stop = stop
    trail_fraction = _trailing_fraction(alert)
    high_water = entry_raw
    low_water = entry_raw
    exit_bar: dict[str, Any] | None = None
    exit_raw: float | None = None
    reason: str | None = None
    configured_square_off = _square_off(alert, square_off)
    ema20_exit = _ema20_exit_enabled(alert)

    for row in ordered:
        if row["time"] < entry_bar["time"]:
            continue
        high_water = max(high_water, row["high"])
        low_water = min(low_water, row["low"])

        hit = _protective_exit(
            row, direction, stop, target,
            stop_reason="TRAILING_STOP" if stop_is_trailing else "STOP",
        )
        if hit is not None:
            exit_raw, reason = hit
        else:
            if reason is None and ema20_exit:
                ema20 = _optional_number(row.get("ema20"))
                if ema20 is not None and ((direction == "long" and row["close"] < ema20)
                                          or (direction == "short" and row["close"] > ema20)):
                    exit_raw, reason = row["close"], "EMA20_CLOSE"
            if reason is None and configured_square_off is not None and row["time"].time() >= configured_square_off:
                exit_raw, reason = row["close"], "SQUARE_OFF"
            # A bar's completed high/low moves the trail for the next bar. This
            # avoids inventing an intrabar order between its high and low.
            if reason is None and trail_fraction is not None:
                candidate = (high_water * (1.0 - trail_fraction) if direction == "long"
                             else low_water * (1.0 + trail_fraction))
                moved = stop is None or (candidate > stop if direction == "long" else candidate < stop)
                stop = candidate if stop is None else (max(stop, candidate) if direction == "long" else min(stop, candidate))
                stop_is_trailing = stop_is_trailing or moved
        if reason is not None:
            exit_bar = row
            break

    if exit_bar is None or exit_raw is None or reason is None:
        return None

    exit_price = _adverse_fill(exit_raw, direction, entering=False, slippage=model.slippage)
    gross = ((exit_price / entry_price - 1.0) if direction == "long"
             else (entry_price / exit_price - 1.0))
    entry_charge = model.buy_charges if direction == "long" else model.sell_charges
    exit_charge = model.sell_charges if direction == "long" else model.buy_charges
    net = gross - entry_charge - exit_charge
    mfe = ((high_water / entry_price - 1.0) if direction == "long"
           else (entry_price / low_water - 1.0))
    mae = ((low_water / entry_price - 1.0) if direction == "long"
           else (entry_price / high_water - 1.0))
    risk = None
    if initial_stop is not None:
        risk = ((entry_price - initial_stop) / entry_price if direction == "long"
                else (initial_stop - entry_price) / entry_price)
    key = str(alert.get("key") or _alert_key(alert))
    strategy = str(alert.get("strategy", alert.get("strategy_id", "")))
    version = str(alert.get("version", alert.get("strategy_version", "")))
    state = str(alert.get("strategy_state", "Active"))
    return {
        "signal_key": key,
        "strategy_id": strategy,
        "strategy_version": version,
        "strategy_state": state,
        "symbol": str(alert.get("symbol", "")),
        "direction": direction,
        "entry_time": entry_bar["time"].isoformat(),
        "entry_price": round(entry_price, 8),
        "exit_time": exit_bar["time"].isoformat(),
        "exit_price": round(exit_price, 8),
        "exit_reason": reason,
        "gross_return_pct": round(gross * 100.0, 8),
        "net_return_pct": round(net * 100.0, 8),
        "r_multiple": None if risk is None or risk <= 0 else round(net / risk, 8),
        "mfe_pct": round(mfe * 100.0, 8),
        "mae_pct": round(mae * 100.0, 8),
        "fill_basis": "PAPER",
    }


def paper_trade_entry(
    alert: Mapping[str, Any],
    bars: Sequence[Mapping[str, Any]],
    *,
    costs: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return the first real paper fill, even while the trade remains open."""

    direction = str(alert.get("direction", "long")).casefold()
    if direction not in {"long", "short"}:
        raise ValueError("paper alert direction must be 'long' or 'short'")
    signal_close = _timestamp(alert.get("bar_time")) + _timeframe_delta(
        str(alert.get("timeframe", "1m"))
    )
    model = _paper_costs(costs or {}, _profile(alert, direction))
    limit = _entry_limit(alert)
    for row in sorted((_bar(item) for item in bars), key=lambda item: item["time"]):
        if row["time"] < signal_close:
            continue
        raw: float | None = None
        if limit is None:
            raw = row["open"]
        elif direction == "long" and row["low"] <= limit:
            raw = min(row["open"], limit)
        elif direction == "short" and row["high"] >= limit:
            raw = max(row["open"], limit)
        if raw is None:
            continue
        key = str(alert.get("key") or _alert_key(alert))
        return {
            "signal_key": key,
            "strategy_id": str(alert.get("strategy", alert.get("strategy_id", ""))),
            "strategy_version": str(alert.get("version", alert.get("strategy_version", ""))),
            "strategy_state": str(alert.get("strategy_state", "Active")),
            "symbol": str(alert.get("symbol", "")),
            "direction": direction,
            "entry_time": row["time"].isoformat(),
            "entry_price": round(_adverse_fill(raw, direction, entering=True, slippage=model.slippage), 8),
            "stop": _optional_number(alert.get("stop")),
            "target": _optional_number(alert.get("target")),
            "state": "OPEN",
            "fill_basis": "PAPER",
        }
    return None


def run_paper_tracker(
    event_log: EventLog,
    *,
    costs: Mapping[str, Any] | None = None,
    square_off: str = "15:15",
) -> int:
    """Track all logged alerts against logged bars and append new closed outcomes."""

    alerts: dict[str, dict[str, Any]] = {}
    bars: dict[tuple[str, str], dict[str, Any]] = {}
    for event in event_log.tail(0):
        if event.kind == "alert":
            payload = event.payload.get("payload")
            if isinstance(payload, Mapping):
                item = dict(payload)
                item.setdefault("key", event.payload.get("key"))
                alerts[str(item["key"])] = item
        elif event.kind in {"bar", "bar_correction"}:
            payload = event.payload.get("bar" if event.kind == "bar" else "after")
            if isinstance(payload, Mapping):
                symbol = str(payload.get("symbol", payload.get("s", "")))
                minute = str(payload.get("minute_start", payload.get("t", "")))
                bars[(symbol, minute)] = dict(payload)

    written = 0
    by_symbol: dict[str, list[dict[str, Any]]] = {}
    for (symbol, _minute), row in bars.items():
        by_symbol.setdefault(symbol, []).append(row)
    for key, alert in alerts.items():
        entry = paper_trade_entry(
            alert, by_symbol.get(str(alert.get("symbol", "")), ()), costs=costs
        )
        if entry is not None:
            event_log.append_trade_open(key, entry)
        outcome = track_paper_trade(
            alert, by_symbol.get(str(alert.get("symbol", "")), ()), costs=costs, square_off=square_off
        )
        if outcome is not None and event_log.append_outcome(key, outcome) is not None:
            written += 1
    return written


def _paper_costs(config: Mapping[str, Any], profile: str) -> PaperCosts:
    schedule = config.get("schedule")
    if isinstance(schedule, Mapping) and schedule.get("enabled", True):
        errors = validate_schedule(schedule)
        if errors:
            raise ValueError("; ".join(errors))
        slip_bps, _bucket = slippage_bps(schedule, None)
        notional = float(schedule["assumed_order_value_inr"])
        buy = leg(schedule, profile, "BUY", notional, 0.0)
        sell = leg(schedule, profile, "SELL", notional, 0.0)
        return PaperCosts(slip_bps / 10_000.0, buy.total / notional, sell.total / notional)

    flat = config.get(profile, config)
    if not isinstance(flat, Mapping):
        flat = {}
    if "slippage_pct" in flat:
        slippage = float(flat["slippage_pct"]) / 100.0
    elif "slippage_bps" in flat:
        slippage = float(flat["slippage_bps"]) / 10_000.0
    else:
        slippage = DEFAULT_SLIPPAGE_PCT
    commission = float(flat.get("commission_bps", 0.0)) / 10_000.0
    buy = commission + float(flat.get("buy_statutory_bps", 0.0)) / 10_000.0
    sell = commission + float(flat.get("sell_statutory_bps", 0.0)) / 10_000.0
    return PaperCosts(slippage, buy, sell)


def _bar(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "time": _timestamp(row.get("minute_start", row.get("t"))),
        "open": float(row.get("open", row.get("o"))),
        "high": float(row.get("high", row.get("h"))),
        "low": float(row.get("low", row.get("l"))),
        "close": float(row.get("close", row.get("c"))),
        "ema20": row.get("ema20"),
    }


def _protective_exit(
    row: Mapping[str, Any], direction: str, stop: float | None, target: float | None,
    *, stop_reason: str = "STOP",
) -> tuple[float, str] | None:
    stopped = _stop_exit(row, direction, stop, stop_reason)
    if stopped is not None:
        return stopped
    if target is None:
        return None
    if direction == "long":
        if row["open"] >= target:
            return float(row["open"]), "TARGET_GAP"
        if row["high"] >= target:
            return target, "TARGET"
    else:
        if row["open"] <= target:
            return float(row["open"]), "TARGET_GAP"
        if row["low"] <= target:
            return target, "TARGET"
    return None


def _stop_exit(
    row: Mapping[str, Any], direction: str, stop: float | None, reason: str
) -> tuple[float, str] | None:
    if stop is None:
        return None
    if direction == "long":
        if row["open"] <= stop:
            return float(row["open"]), f"{reason}_GAP"
        if row["low"] <= stop:
            return stop, reason
    else:
        if row["open"] >= stop:
            return float(row["open"]), f"{reason}_GAP"
        if row["high"] >= stop:
            return stop, reason
    return None


def _adverse_fill(price: float, direction: str, *, entering: bool, slippage: float) -> float:
    buying = (direction == "long") == entering
    return price * (1.0 + slippage if buying else 1.0 - slippage)


def _entry_limit(alert: Mapping[str, Any]) -> float | None:
    kind = str(alert.get("entry_type", alert.get("entry_kind", ""))).casefold()
    pending = str(alert.get("state", "")).upper() == "PENDING_ENTRY"
    if kind != "limit" and not pending:
        return None
    return _optional_number(alert.get("limit_price", alert.get("entry", alert.get("reference_entry"))))


def _trailing_fraction(alert: Mapping[str, Any]) -> float | None:
    exit_rule = alert.get("exit") if isinstance(alert.get("exit"), Mapping) else {}
    value = alert.get("trailing_stop_pct", exit_rule.get("trailing_stop_pct", exit_rule.get("trail_pct")))
    number = _optional_number(value)
    if number is None:
        return None
    return number / 100.0 if number >= 1.0 else number


def _ema20_exit_enabled(alert: Mapping[str, Any]) -> bool:
    exit_rule = alert.get("exit")
    if isinstance(exit_rule, Mapping):
        return bool(exit_rule.get("ema20_close") or exit_rule.get("ema20_close_exit"))
    return bool(alert.get("ema20_close_exit"))


def _square_off(alert: Mapping[str, Any], default: str) -> time | None:
    exit_rule = alert.get("exit") if isinstance(alert.get("exit"), Mapping) else {}
    value = alert.get("square_off", exit_rule.get("square_off"))
    intraday = bool(alert.get("intraday")) or str(alert.get("direction", "long")).casefold() == "short"
    if value is None and not intraday:
        return None
    return time.fromisoformat(str(value or default))


def _profile(alert: Mapping[str, Any], direction: str) -> str:
    return str(alert.get("cost_profile") or ("intraday" if direction == "short" or alert.get("intraday") else "delivery"))


def _timestamp(value: Any) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    # The reconciled bar table stores NSE wall-clock minutes without an offset.
    # Normalise aware alert timestamps to the same IST wall clock before ordering.
    return parsed.astimezone(IST).replace(tzinfo=None) if parsed.tzinfo is not None else parsed


def _timeframe_delta(value: str) -> timedelta:
    if value.casefold().endswith("mo"):
        return timedelta(days=31 * int(value[:-2] or 1))  # monthly lane: one calendar month upper bound
    unit = value[-1:].casefold()
    number = int(value[:-1])
    if unit == "m":
        return timedelta(minutes=number)
    if unit == "h":
        return timedelta(hours=number)
    if unit == "d":
        return timedelta(days=number)
    if unit == "w":
        return timedelta(weeks=number)
    raise ValueError(f"unsupported paper timeframe: {value!r}")


def _optional_number(value: Any) -> float | None:
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _alert_key(alert: Mapping[str, Any]) -> str:
    return "|".join(str(alert.get(name, "")) for name in ("strategy", "version", "symbol", "timeframe", "bar_time"))


__all__ = [
    "DEFAULT_SLIPPAGE_PCT", "PaperCosts", "paper_trade_entry", "run_paper_tracker",
    "track_paper_trade",
]

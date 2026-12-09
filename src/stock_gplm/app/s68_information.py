"""Bounded, presentation-only calculations for the S68 market-hours pages."""
from __future__ import annotations

import csv
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any


def inner(event: Any) -> Mapping[str, Any]:
    value = event.payload.get("payload")
    return value if isinstance(value, Mapping) else event.payload


def signal_row(event: Any) -> dict[str, Any]:
    row = dict(event.payload)
    nested = row.pop("payload", {})
    if isinstance(nested, Mapping):
        row.update(nested)
    return {"seq": event.seq, **row}


def signal_key(row: Mapping[str, Any]) -> str:
    explicit = row.get("key", row.get("signal_key"))
    if explicit:
        return str(explicit)
    return "|".join(str(row.get(name, "")) for name in (
        "strategy", "version", "symbol", "timeframe", "bar_time"
    ))


def _event_key(event: Any, payload: Mapping[str, Any]) -> str:
    key = str(event.payload.get("key", payload.get("key", payload.get("signal_key", ""))))
    return key.removeprefix("trade-open:") if getattr(event, "kind", "") == "trade_open" else key


def _number(value: Any) -> float | None:
    try:
        number = float(value)
        return number if number == number else None
    except (TypeError, ValueError):
        return None


def _time(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed
    except (TypeError, ValueError):
        return None


def _r_text(value: Any, default: str = "") -> str:
    number = _number(value)
    return default if number is None else f"{number:+.2f}R"


def _exit_type(reason: str) -> str:
    upper = reason.upper()
    if "TRAIL" in upper:
        return "Trail"
    if "TARGET" in upper:
        return "Target"
    if "STOP" in upper:
        return "Stop"
    return "Square-off"


def _lifecycle(row: dict[str, Any], outcome: Mapping[str, Any] | None,
               latest_close: float | None, now: datetime) -> dict[str, Any]:
    side = "Short" if str(row.get("direction", row.get("side", ""))).casefold() in {
        "short", "sell", "bearish", "down"
    } else "Long"
    entry = _number(row.get("entry", row.get("entry_price")))
    reference = _number(row.get("reference_entry", row.get("signal_close")))
    stop = _number(row.get("stop", row.get("stop_price")))
    target = _number(row.get("target", row.get("target_price")))
    raw_state = str(row.get("state", "")).upper()
    result = dict(row)
    result.update(side=side, entry=entry, reference_entry=reference, stop=stop, target=target,
                  display_entry=entry if entry is not None else reference)
    rr_entry = entry if entry is not None else reference
    if rr_entry is not None and stop is not None and target is not None and abs(rr_entry - stop) > 1e-12:
        result["rr"] = round(abs(target - rr_entry) / abs(rr_entry - stop), 4)
    else:
        result["rr"] = None
    bar_at = _time(row.get("bar_time", row.get("time")))
    if bar_at is not None:
        # Bar times are IST wall-clock; compare both sides in IST (now may arrive as UTC-aware).
        _ist = ZoneInfo("Asia/Kolkata")
        local_now = now.astimezone(_ist) if now.tzinfo is not None else now.replace(tzinfo=_ist)
        bar_at = bar_at.astimezone(_ist) if bar_at.tzinfo is not None else bar_at.replace(tzinfo=_ist)
        result["age_minutes"] = max(0, int((local_now - bar_at).total_seconds() // 60))
    else:
        result["age_minutes"] = None
    result["late"] = bool(row.get("catch_up", False))
    result["live_r"] = None

    if outcome is not None:
        reason = str(outcome.get("exit_reason", outcome.get("reason", outcome.get("status", "")))).upper()
        net_r = outcome.get("r_multiple", outcome.get("net_r"))
        result["net_r"] = _number(net_r)
        result["entry"] = _number(outcome.get("entry_price")) or entry
        result["display_entry"] = result["entry"] or reference
        result["entry_time"] = outcome.get("entry_time", row.get("entry_time"))
        if reason in {"EXPIRED", "CANCELLED", "CANCELED", "PENDING_ENTRY"}:
            result["lifecycle"] = "Expired"
            result["lifecycle_state"] = "expired"
        else:
            value = _number(net_r) or 0.0
            result_name = "Win" if value > 0 else "Loss" if value < 0 else "Flat"
            exit_type = _exit_type(reason)
            result["exit_type"] = exit_type
            result["lifecycle"] = f"{result_name} {_r_text(value, '0.00R')} · {exit_type}"
            result["lifecycle_state"] = "closed"
        return result

    if raw_state == "PENDING_ENTRY" or entry is None:
        result["lifecycle"] = "Waiting entry"
        result["lifecycle_state"] = "waiting"
        return result

    stamp = str(row.get("entry_time", row.get("bar_time", "")))
    hhmm = stamp[11:16] if len(stamp) >= 16 else ""
    result["lifecycle"] = f"Triggered @{entry:.2f}" + (f" {hhmm}" if hhmm else "")
    result["lifecycle_state"] = "triggered"
    if latest_close is not None and stop is not None and abs(entry - stop) > 1e-12:
        move = latest_close - entry if side == "Long" else entry - latest_close
        result["live_r"] = round(move / abs(entry - stop), 4)
    return result


def lifecycle_for_row(row: Mapping[str, Any], outcome: Mapping[str, Any] | None,
                      latest_close: float | None, now: datetime) -> dict[str, Any]:
    """Public single-row variant used by the stock page."""
    return _lifecycle(dict(row), outcome, latest_close, now)


def lifecycle_rows(signal_events: Iterable[Any], alert_events: Iterable[Any],
                   outcome_events: Iterable[Any], bars: Mapping[str, list[dict[str, Any]]],
                   now: datetime, trade_open_events: Iterable[Any] = ()) -> list[dict[str, Any]]:
    alerts: dict[str, Mapping[str, Any]] = {}
    for event in alert_events:
        payload = inner(event)
        key = _event_key(event, payload)
        if key:
            alerts[key] = payload
    outcomes: dict[str, Mapping[str, Any]] = {}
    for event in outcome_events:
        payload = inner(event)
        key = _event_key(event, payload)
        if key:
            outcomes[key] = payload
    opened: dict[str, Mapping[str, Any]] = {}
    for event in trade_open_events:
        payload = inner(event)
        key = _event_key(event, payload)
        if key:
            opened[key] = payload
    rows: list[dict[str, Any]] = []
    for event in signal_events:
        row = signal_row(event)
        key = signal_key(row)
        if key in alerts:
            row.update({k: v for k, v in dict(alerts[key]).items() if v is not None})
        if key in opened:
            # never let an entry record's empty stop/target wipe the signal's plan (live R needs the stop)
            row.update({k: v for k, v in dict(opened[key]).items() if v is not None})
        row["key"] = key
        symbol = str(row.get("symbol", "")).upper().removesuffix("-EQ")
        symbol_bars = bars.get(symbol, [])
        minute_bars = [item for item in symbol_bars if str(item.get("timeframe", "1m")) == "1m"]
        latest = (minute_bars or symbol_bars)[-1] if symbol_bars else {}
        close = _number(latest.get("close", latest.get("c")))
        rows.append(_lifecycle(row, outcomes.get(key), close, now))
    return rows


def lifecycle_numbers(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarise closed and currently-triggered rows for the Today cards."""

    materialised = list(rows)
    closed_values = [float(row["net_r"]) for row in materialised if row.get("net_r") is not None]
    opened = [row for row in materialised if row.get("lifecycle_state") == "triggered"]
    return {
        "closed": len(closed_values),
        "closed_net_r": round(sum(closed_values), 4),
        "win_pct": None if not closed_values else round(
            100 * sum(value > 0 for value in closed_values) / len(closed_values), 2
        ),
        "open": len(opened),
        "open_live_r": round(sum(float(row.get("live_r") or 0.0) for row in opened), 4),
    }


def group_rows(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for source in rows:
        row = dict(source)
        key = (str(row.get("symbol", "")), str(row.get("side", "")),
               str(row.get("timeframe", row.get("tf", ""))), str(row.get("bar_time", "")))
        grouped[key].append(row)
    answer: list[dict[str, Any]] = []
    rank = {"target": 5, "stopped": 5, "closed": 5, "triggered": 4, "waiting": 2, "expired": 1}
    for children in grouped.values():
        children.sort(key=lambda row: str(row.get("strategy", row.get("strategy_id", ""))))
        leader = max(children, key=lambda row: rank.get(str(row.get("lifecycle_state", "")), 0))
        item = dict(leader)
        item["strategies"] = [str(row.get("strategy", row.get("strategy_id", ""))) for row in children]
        item["strategy_count"] = len(children)
        item["strategy"] = item["strategies"][0] if len(children) == 1 else f"{len(children)} strategies agree"
        item["children"] = children
        answer.append(item)
    return sorted(answer, key=lambda row: (str(row.get("bar_time", "")), str(row.get("symbol", ""))), reverse=True)


def strategy_scoreboard(signal_events: Iterable[Any], alert_events: Iterable[Any],
                        outcome_events: Iterable[Any], day: date) -> list[dict[str, Any]]:
    signals = [signal_row(event) for event in signal_events]
    alerts = {_event_key(event, inner(event)): inner(event) for event in alert_events}
    outcomes = {_event_key(event, inner(event)): inner(event) for event in outcome_events}
    from .research_process import is_trading_day

    window_days: set[str] = set()
    cursor = day
    while len(window_days) < 20:
        if is_trading_day(datetime.combine(cursor, datetime.min.time())):
            window_days.add(cursor.isoformat())
        cursor -= timedelta(days=1)
    buckets: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: {"today": [], "last20": []})
    for row in signals:
        strategy = str(row.get("strategy", row.get("strategy_id", "")))
        key = signal_key(row)
        merged = {**row, **dict(alerts.get(key, {}))}
        merged["outcome"] = outcomes.get(key)
        stamp = str(row.get("bar_time", ""))[:10]
        if stamp == day.isoformat():
            buckets[strategy]["today"].append(merged)
        if stamp in window_days:
            buckets[strategy]["last20"].append(merged)

    def summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
        triggered = [row for row in rows if row.get("entry") is not None or row.get("outcome") is not None
                     or str(row.get("state", "")).upper() == "OPEN"]
        closed = [row["outcome"] for row in rows if isinstance(row.get("outcome"), Mapping)]
        values = [_number(row.get("r_multiple", row.get("net_r"))) for row in closed]
        values = [value for value in values if value is not None]
        return {"signals": len(rows), "triggered": len(triggered), "closed": len(closed),
                "win_pct": None if not values else round(100 * sum(value > 0 for value in values) / len(values), 2),
                "net_r": round(sum(values), 4), "avg_r": None if not values else round(sum(values) / len(values), 4)}

    result = [{"strategy": strategy, "today": summary(parts["today"]),
               "last20": summary(parts["last20"])} for strategy, parts in buckets.items() if strategy]
    return sorted(result, key=lambda row: (-float(row["last20"]["net_r"]), row["strategy"]))


def positive_evidence(events: Iterable[Any]) -> set[str]:
    positive: set[str] = set()
    latest: dict[str, tuple[int, bool]] = {}
    for event in events:
        payload = inner(event)
        record_type = str(payload.get("record_type", payload.get("kind", ""))).casefold()
        if "gate" not in record_type and "backtest" not in record_type:
            continue
        strategy = str(payload.get("strategy_id", payload.get("strategy", "")))
        if not strategy:
            continue
        verdict = str(payload.get("verdict", payload.get("status", payload.get("result", "")))).casefold()
        is_positive = bool(payload.get("positive", False)) or verdict in {"pass", "passed", "positive", "approved", "promote"}
        if event.seq >= latest.get(strategy, (0, False))[0]:
            latest[strategy] = (event.seq, is_positive)
    positive.update(strategy for strategy, (_seq, passed) in latest.items() if passed)
    return positive


def focus_strategies(scoreboard: Iterable[Mapping[str, Any]], evidence: set[str]) -> set[str]:
    result = set(evidence)
    for row in scoreboard:
        strategy = str(row.get("strategy", ""))
        stats = row.get("last20", {})
        if strategy.casefold().startswith("owner-") or (
            int(stats.get("closed", 0) or 0) >= 10 and float(stats.get("net_r", 0) or 0) > 0
        ):
            result.add(strategy)
    return result


def sector_summaries(path: Path, bars: Mapping[str, list[dict[str, Any]]],
                     signal_counts: Mapping[str, int]) -> list[dict[str, Any]]:
    members: dict[str, list[str]] = defaultdict(list)
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                sector = str(row.get("Industry", "")).strip()
                symbol = str(row.get("Symbol", "")).strip().upper().removesuffix("-EQ")
                if sector and symbol:
                    members[sector].append(symbol)
    except OSError:
        return []
    result: list[dict[str, Any]] = []
    for sector, symbols in sorted(members.items()):
        changes: list[float] = []
        advancers = decliners = 0
        for symbol in symbols:
            rows = bars.get(symbol, [])
            if not rows:
                continue
            latest = rows[-1]
            close = _number(latest.get("close", latest.get("c")))
            base = _number(latest.get("prev_close", latest.get("previous_close")))
            if base is None and rows:
                base = _number(rows[0].get("open", rows[0].get("o")))
            if close is None or base in {None, 0.0}:
                continue
            change = (close / base - 1) * 100
            changes.append(change)
            advancers += change > 0
            decliners += change < 0
        result.append({"name": sector, "change_pct": None if not changes else round(sum(changes) / len(changes), 3),
                       "advancers": advancers, "decliners": decliners, "covered": len(changes),
                       "total": len(symbols), "signal_count": sum(signal_counts.get(symbol, 0) for symbol in symbols)})
    return result


def decision_rows(existing: Iterable[Mapping[str, Any]], scoreboard: Iterable[Mapping[str, Any]],
                  open_gaps: int, readiness: Mapping[str, Any], kite_login_url: str) -> list[dict[str, Any]]:
    rows = [dict(row) for row in existing]
    for row in scoreboard:
        stats = row.get("last20", {})
        if float(stats.get("net_r", 0) or 0) < -10:
            strategy = str(row.get("strategy", ""))
            rows.append({"kind": "performance", "title": f"Pause {strategy}?",
                         "detail": f"Last 20 trading days: {float(stats['net_r']):.2f}R",
                         "action_label": "Review strategy", "action_url": f"/app/strategies#strategy-{strategy}"})
    if open_gaps:
        rows.append({"kind": "data_gap", "title": f"{open_gaps} open data gap{'s' if open_gaps != 1 else ''}",
                     "detail": "Review missing minute candles before acting.",
                     "action_label": "Open health", "action_url": "/app/health"})
    facts = readiness.get("facts", {}) if isinstance(readiness.get("facts"), Mapping) else {}
    message = str(readiness.get("message", "")).casefold()
    kite_missing = facts.get("kite") in {False, "needs_login", "missing"} or "kite" in message and "login" in message
    if kite_missing:
        rows.append({"kind": "kite", "title": "Kite login required", "detail": "Kite is not authenticated for market hours.",
                     "action_label": "Log in to Kite", "action_url": kite_login_url})
    for row in rows:
        if row.get("kind") in {"drift", "recommendation"} and not row.get("action_url"):
            row.update(action_label="Review strategy", action_url="/app/strategies")
    return rows


__all__ = ["decision_rows", "focus_strategies", "group_rows", "lifecycle_for_row", "lifecycle_numbers", "lifecycle_rows", "positive_evidence",
           "sector_summaries", "signal_key", "strategy_scoreboard"]

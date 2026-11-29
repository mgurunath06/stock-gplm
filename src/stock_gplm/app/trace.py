"""Compact, deterministic explanations of one strategy decision."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

from . import strategy_dsl as dsl
from .strategy_library import StrategyDef


IST = ZoneInfo("Asia/Kolkata")


def _value(value: Any, index: int) -> Any:
    if isinstance(value, np.ndarray):
        value = value[index]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float):
        return round(value, 8) if np.isfinite(value) else None
    return value


def _result(value: Any, index: int) -> bool:
    value = _value(value, index)
    return bool(value) if value is not None else False


def _bar_label(ctx: dsl.Context, index: int) -> str:
    if not ctx.intraday:
        return str(ctx.session[index])
    end = datetime.fromtimestamp(int(ctx.end_ns[index]) / 1_000_000_000, IST)
    minutes = int(ctx.timeframe[:-1]) if ctx.timeframe.endswith("m") else 0
    return (end - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M")


def _ema_pullback_state(node: tuple, ctx: dsl.Context, index: int) -> dict[str, Any]:
    raw = [dsl.evaluate(arg, ctx) for arg in node[2]]
    args = raw + [13, 20, 0.003, 400, "long", 20][len(raw):]
    fast, slow, distance, wait, side, cancel = (
        int(args[0]), int(args[1]), float(args[2]), int(args[3]), str(args[4]), int(args[5])
    )
    ef, es, ec = dsl.ema(ctx.close, fast), dsl.ema(ctx.close, slow), dsl.ema(ctx.close, cancel)
    prev_f, prev_s = dsl.shift(ef, 1), dsl.shift(es, 1)
    with np.errstate(divide="ignore", invalid="ignore"):
        distances = np.abs(ctx.close - ef) / ef
    short = side.lower() == "short"
    crosses = ((ef < es) & (prev_f >= prev_s)) if short else ((ef > es) & (prev_f <= prev_s))
    fars = distances > distance
    pending_since: int | None = None
    pending_level: float | None = None
    touched = cancelled = False
    for i in range(index + 1):
        touched = cancelled = False
        if crosses[i] and fars[i]:
            pending_since = i
            pending_level = float(ef[i]) if np.isfinite(ef[i]) else None
            continue
        if pending_since is None:
            pending_level = None
            continue
        if i - pending_since > wait:
            pending_since, pending_level = None, None
            continue
        if i <= pending_since:
            continue
        if i - 1 > pending_since and ((ef[i - 1] >= ec[i - 1]) if short else (ef[i - 1] <= ec[i - 1])):
            cancelled = i == index
            pending_since, pending_level = None, None
            continue
        pending_level = float(ef[i - 1]) if np.isfinite(ef[i - 1]) else None
        if pending_level is not None and ((ctx.high[i] >= pending_level) if short else
                                          (ctx.low[i] <= pending_level)):
            touched = i == index
            pending_since = None
    return {
        "cross": bool(crosses[index]),
        "distance_pct": _value(distances, index),
        "far": bool(fars[index]),
        "near": bool(crosses[index] and not fars[index]),
        "pending_since": pending_since,
        "pending_limit_level": round(pending_level, 8) if pending_level is not None else None,
        "touched": touched,
        "cancelled": cancelled,
    }


def build_trace(strategy: StrategyDef, ctx: dsl.Context, bar_index: int,
                bar_label: str | None = None) -> dict[str, Any]:
    """Return the DSL result and every evaluated call/comparison/logical sub-condition."""
    if strategy.entry_node is None:
        raise ValueError(f"strategy {strategy.id} has no entry expression")
    index = bar_index if bar_index >= 0 else ctx.n + bar_index
    if not 0 <= index < ctx.n:
        raise IndexError(f"bar index {bar_index} outside 0..{ctx.n - 1}")
    node = dsl.substitute(strategy.entry_node, strategy.defaults())
    conditions: list[dict[str, Any]] = []
    memo: dict[str, Any] = {}

    def evaluate(part: tuple) -> Any:  # each sub-expression is evaluated once per trace
        key = dsl.unparse(part)
        if key not in memo:
            memo[key] = dsl.evaluate(part, ctx)
        return memo[key]

    def walk(part: tuple) -> None:
        kind = part[0]
        if kind == "call":
            item = {"expression": dsl.unparse(part), "kind": "call",
                    "value": _value(evaluate(part), index)}
            if isinstance(evaluate(part), np.ndarray) and evaluate(part).dtype == bool:
                item["result"] = _result(evaluate(part), index)
            if part[1] == "ema_pullback_entry":
                item["state"] = _ema_pullback_state(part, ctx, index)
            conditions.append(item)
            for arg in part[2]:
                walk(arg)
            return
        if kind == "cmp":
            left, right = evaluate(part[2]), evaluate(part[3])
            conditions.append({"expression": dsl.unparse(part), "kind": "comparison", "operator": part[1],
                               "left_expression": dsl.unparse(part[2]), "right_expression": dsl.unparse(part[3]),
                               "left": _value(left, index), "right": _value(right, index),
                               "result": _result(evaluate(part), index)})
            walk(part[2])
            walk(part[3])
            return
        if kind in {"and", "or", "not"}:
            conditions.append({"expression": dsl.unparse(part), "kind": kind,
                               "result": _result(evaluate(part), index)})
        children = part[1:] if kind not in {"bin", "lag"} else part[2:] if kind == "bin" else part[1:]
        for child in children:
            if isinstance(child, tuple) and child and isinstance(child[0], str):
                walk(child)

    walk(node)
    overall = _result(evaluate(node), index)
    by_expression = {item["expression"]: item for item in conditions}

    def failed(part: tuple) -> dict[str, Any] | None:
        kind = part[0]
        item = by_expression.get(dsl.unparse(part))
        if kind == "and" and item and not item["result"]:
            return failed(part[1]) if not _result(evaluate(part[1]), index) else failed(part[2])
        if kind == "or" and item and not item["result"]:
            return failed(part[1]) or failed(part[2])
        if kind == "not" and item and not item["result"]:
            return item
        if item and item.get("result") is False and kind in {"cmp", "call"}:
            return item
        return None

    failure = None if overall else failed(node)
    if failure:
        if failure["kind"] == "comparison":
            plain = (f"{failure['left_expression']} was {failure['left']}; it did not satisfy "
                     f"{failure['operator']} {failure['right_expression']} ({failure['right']})")
        else:
            plain = f"{failure['expression']} was false"
    else:
        plain = None
    return {
        "strategy_id": strategy.id,
        "version": strategy.version,
        "definition_sha": strategy.sha256,
        "bar": bar_label or _bar_label(ctx, index),
        "result": overall,
        "conditions": conditions,
        "first_failing_condition": plain,
    }


__all__ = ["build_trace"]

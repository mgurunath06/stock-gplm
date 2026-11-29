"""Build the S36 strategy-rule fragment from deterministic form blocks."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from . import strategy_dsl as dsl
from .text_screener import NotUnderstood, _fragment, indicator_expression


def _period(block: Mapping[str, Any], *keys: str) -> int | None:
    value = next((block.get(key) for key in keys if block.get(key) not in (None, "")), None)
    if value is None:
        return None
    try:
        period = int(value)
    except (TypeError, ValueError) as exc:
        raise NotUnderstood(f"period {value}") from exc
    if not 1 <= period <= 2000:
        raise NotUnderstood(f"period {value}")
    return period


def _indicator(name: Any, period: int | None, block: Mapping[str, Any] | None = None) -> str:
    indicator = str(name or "").strip().lower()
    if indicator in {"close", "open", "high", "low", "volume"}:
        if period is not None:
            raise NotUnderstood(f"{indicator} period")
        return indicator
    if indicator == "vwap":
        if period is not None:
            raise NotUnderstood("vwap period")
        return "vwap()"
    if indicator in {"volume average", "average volume", "volume sma"}:
        if period is None:
            raise NotUnderstood("volume average period")
        return f"sma(volume, {period})"
    parameters: list[Any] = []
    if block and isinstance(block.get("indicator_params"), Sequence) and not isinstance(block.get("indicator_params"), str):
        parameters = list(block["indicator_params"])
    elif period is not None:
        parameters.append(period)
        for key in ("deviation", "fast_period", "slow_period", "signal_period", "atr_period"):
            if block and block.get(key) not in (None, ""):
                parameters.append(block[key])
    return indicator_expression(indicator, *parameters)


def _right(block: Mapping[str, Any]) -> str:
    if block.get("value") not in (None, ""):
        try:
            number = float(block["value"])
        except (TypeError, ValueError) as exc:
            raise NotUnderstood(str(block["value"])) from exc
        value = str(int(number)) if number.is_integer() else f"{number:g}"
    else:
        value = _indicator(block.get("value_indicator", block.get("right_indicator")),
                           _period(block, "value_period", "right_period"), block)
    multiplier = block.get("multiplier")
    if multiplier not in (None, "", 1, 1.0, "1"):
        try:
            number = float(multiplier)
        except (TypeError, ValueError) as exc:
            raise NotUnderstood(f"multiplier {multiplier}") from exc
        rendered = str(int(number)) if number.is_integer() else f"{number:g}"
        value = f"{rendered} * {value}"
    return value


def _block(block: Mapping[str, Any]) -> str:
    left = _indicator(block.get("indicator", block.get("left_indicator")), _period(block, "period"), block)
    comparison = str(block.get("comparison") or "").strip().lower().replace(" ", "_")
    if comparison == "between":
        try:
            lower, upper = float(block["lower"]), float(block["upper"])
        except (KeyError, TypeError, ValueError) as exc:
            raise NotUnderstood("between limits") from exc
        lo = str(int(lower)) if lower.is_integer() else f"{lower:g}"
        hi = str(int(upper)) if upper.is_integer() else f"{upper:g}"
        return f"between({left}, {lo}, {hi})"
    right = _right(block)
    operators = {"above": ">", "below": "<", "at_least": ">=", "at_most": "<=",
                 "crosses_above": "cross_above", "cross_above": "cross_above",
                 "crosses_below": "cross_below", "cross_below": "cross_below"}
    operator = operators.get(comparison)
    if operator is None:
        raise NotUnderstood(str(block.get("comparison")))
    return f"{operator}({left}, {right})" if operator.startswith("cross_") else f"{left} {operator} {right}"


def build_rule(blocks: Sequence[Mapping[str, Any]], *, timeframe: str = "1d",
               side: str = "long") -> dict[str, Any]:
    """Build the same validated fragment as ``words_to_rule``; ``join`` is on each later block."""
    if not blocks:
        raise NotUnderstood("no form blocks")
    expressions: list[str] = []
    for index, block in enumerate(blocks):
        if index:
            join = str(block.get("join", "and")).lower()
            if join not in {"and", "or"}:
                raise NotUnderstood(f"join {join}")
            expressions.append(join)
        expressions.append(_block(block))
    if timeframe not in {"1m", "5m", "15m", "30m", "60m", "1d", "1w", "1mo"}:
        raise NotUnderstood(f"timeframe {timeframe}")
    if side not in {"long", "short"}:
        raise NotUnderstood(f"side {side}")
    expression = " ".join(expressions)
    if timeframe == "1d" and dsl.functions_used(dsl.parse(expression)) & dsl.INTRADAY_ONLY:
        timeframe = "5m"
    return _fragment(expression, timeframe, side)


from_blocks = build_rule
__all__ = ["build_rule", "from_blocks"]

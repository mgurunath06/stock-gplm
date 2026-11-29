"""Deterministic English strategy rules with the legacy screener API."""
from __future__ import annotations

import json
import re
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from . import strategy_dsl as dsl
from . import strategy_library

NUM = r"-?\d+(?:\.\d+)?"
TF_WORDS = {"1m": "1 minute", "5m": "5 minute", "15m": "15 minute", "30m": "30 minute",
            "60m": "60 minute", "1d": "daily", "1w": "weekly", "1mo": "monthly"}


class NotUnderstood(ValueError):
    def __init__(self, part: str):
        self.part = " ".join(str(part).strip().split()) or "empty phrase"
        super().__init__(f"not understood: {self.part}")


@dataclass(frozen=True)
class IndicatorTerm:
    function: str
    phrases: tuple[str, ...]
    template: str
    defaults: tuple[float, ...] = ()


def _t(fn: str, phrases: str, template: str, defaults: tuple[float, ...] = ()) -> IndicatorTerm:
    return IndicatorTerm(fn, tuple(phrases.split("|")), template, defaults)


# The single vocabulary table drives parsing, rendering, form blocks and coverage.
INDICATOR_TERMS = (
    _t("bb_upper", "bollinger bands upper|bollinger upper|bb upper|boll upper", "bb_upper(close, {0}, {1})", (20, 2)),
    _t("bb_lower", "bollinger bands lower|bollinger lower|bb lower|boll lower", "bb_lower(close, {0}, {1})", (20, 2)),
    _t("bb_middle", "bollinger bands middle|bollinger middle|bb middle|boll middle|bollinger basis", "bb_middle(close, {0})", (20,)),
    _t("pctb", "bollinger percent b|bollinger %b|percent b|%b", "pctb(close, {0}, {1})", (20, 2)),
    _t("bb_width", "bollinger bandwidth|bollinger band width|bb width|bandwidth", "bb_width(close, {0}, {1})", (20, 2)),
    _t("kc_upper", "keltner channel upper|keltner upper|kc upper", "kc_upper({0}, {1}, {2})", (20, 2, 20)),
    _t("kc_lower", "keltner channel lower|keltner lower|kc lower", "kc_lower({0}, {1}, {2})", (20, 2, 20)),
    *(_t(f"donchian_{side}", f"donchian channel {side}|donchian {side}", f"donchian_{side}({{0}})", (20,)) for side in ("upper", "lower", "middle")),
    _t("supertrend", "supertrend line|super trend line|supertrend|super trend|st", "supertrend({0}, {1})", (10, 3)),
    _t("supertrend_dir", "supertrend direction|super trend direction|st direction", "supertrend_dir({0}, {1})", (10, 3)),
    _t("psar", "parabolic sar|psar|sar", "psar({0}, {1})", (0.02, 0.2)),
    _t("ichimoku_tenkan", "ichimoku tenkan sen|ichimoku tenkan|tenkan sen|tenkan", "ichimoku_tenkan({0})", (9,)),
    _t("ichimoku_kijun", "ichimoku kijun sen|ichimoku kijun|kijun sen|kijun", "ichimoku_kijun({0})", (26,)),
    _t("senkou_a", "ichimoku senkou span a|senkou span a|senkou a", "senkou_a()"),
    _t("senkou_b", "ichimoku senkou span b|senkou span b|senkou b", "senkou_b()"),
    _t("macd", "macd line|macd", "macd(close, {0}, {1})", (12, 26)),
    _t("macd_signal", "macd signal line|macd signal", "macd_signal(close, {0}, {1}, {2})", (12, 26, 9)),
    _t("macd_hist", "macd histogram|macd hist", "macd_hist(close, {0}, {1}, {2})", (12, 26, 9)),
    _t("rsi", "relative strength index|rsi", "rsi(close, {0})", (14,)),
    _t("stochrsi_k", "stochastic rsi percent k|stoch rsi percent k|stochrsi percent k|stochrsi %k|stochrsi k", "stochrsi_k({0}, {1}, {2})", (14, 14, 3)),
    _t("stochrsi_d", "stochastic rsi percent d|stoch rsi percent d|stochrsi percent d|stochrsi %d|stochrsi d", "stochrsi_d({0}, {1}, {2}, {3})", (14, 14, 3, 3)),
    _t("stoch_k", "stochastic percent k|stochastic %k|stochastic k|stoch %k|stoch k|%k|k", "stoch_k({0}, {1})", (14, 3)),
    _t("stoch_d", "stochastic percent d|stochastic %d|stochastic d|stoch %d|stoch d|%d|d", "stoch_d({0}, {1}, {2})", (14, 3, 3)),
    _t("willr", "williams percent r|williams %r|williams r|williams r oscillator|willr", "willr({0})", (14,)),
    _t("cci", "commodity channel index|cci", "cci({0})", (20,)), _t("mfi", "money flow index|mfi", "mfi({0})", (14,)),
    _t("adx", "average directional index|adx", "adx({0})", (14,)),
    _t("plus_di", "positive directional indicator|plus di|+di", "plus_di({0})", (14,)),
    _t("minus_di", "negative directional indicator|minus di|-di", "minus_di({0})", (14,)),
    _t("aroon_up", "aroon up", "aroon_up({0})", (25,)), _t("aroon_down", "aroon down", "aroon_down({0})", (25,)),
    _t("roc", "rate of change|roc", "roc(close, {0})", (12,)), _t("change", "price momentum|momentum", "change(close, {0})", (10,)),
    _t("cmo", "chande momentum oscillator|cmo", "cmo({0})", (14,)), _t("trix", "trix", "trix({0})", (15,)),
    _t("tsi", "true strength index|tsi", "tsi(close, {0}, {1})", (25, 13)),
    _t("uo", "ultimate oscillator|uo", "uo({0}, {1}, {2})", (7, 14, 28)), _t("ao", "awesome oscillator|ao", "ao()"),
    _t("atr", "average true range|atr", "atr({0})", (14,)), _t("tr", "true range", "tr()"),
    _t("hv", "historical volatility|historic volatility", "hv({0})", (20,)),
    _t("obv", "on balance volume|on-balance volume|obv", "obv()"), _t("cmf", "chaikin money flow|cmf", "cmf({0})", (20,)),
    _t("ad", "accumulation distribution|accumulation/distribution|a/d line|ad line", "ad()"),
    _t("vwap", "session vwap|vwap", "vwap()"), _t("vwma", "volume weighted moving average|vwma", "vwma(close, {0})", (20,)),
    _t("anchored_vwap", "anchored vwap from day open|day anchored vwap|anchored vwap", "anchored_vwap(bar_of_session() == 1)"),
    *(_t(fn, phrases, f"{fn}(close, {{0}})", (default,)) for fn, phrases, default in (
        ("sma", "simple moving average|sma", 20), ("ema", "exponential moving average|ema", 20),
        ("wma", "weighted moving average|wma", 20), ("hma", "hull moving average|hma", 20),
        ("dema", "double exponential moving average|double ema|dema", 20),
        ("tema", "triple exponential moving average|triple ema|tema", 20),
        ("kama", "kaufman adaptive moving average|kama", 10))),
    *(_t(f"ha_{part}", f"heikin ashi {part}|heiken ashi {part}|heikin-ashi {part}|ha {part}", f"ha_{part}()") for part in ("open", "high", "low", "close")),
    _t("prev_day_high", "previous day high|previous high|prev day high|prev high|prior day high|yesterday day high|yesterday high|yesterdays high|pdh", "prev_day_high()"),
    _t("prev_day_low", "previous day low|previous low|prev day low|prev low|prior day low|yesterday day low|yesterday low|yesterdays low|pdl", "prev_day_low()"),
    _t("prev_day_close", "previous day close|previous close|prev day close|prev close|prior day close|yesterday day close|yesterday close|yesterdays close|pdc", "prev_day_close()"),
    _t("day_open", "day open|current day open", "day_open()"), _t("session_high", "session high|intraday high", "session_high()"),
    _t("session_low", "session low|intraday low", "session_low()"),
    _t("or_high", "opening range high|or high", "or_high({0})", (15,)), _t("or_low", "opening range low|or low", "or_low({0})", (15,)),
    _t("highest", "highest high|rolling high", "highest(high, {0})", (20,)), _t("lowest", "lowest low|rolling low", "lowest(low, {0})", (20,)),
    _t("avg_day_volume", "average daily volume|average volume", "avg_day_volume({0})", (20,)),
    _t("pivot", "classic pivot|floor pivot|pivot point|pivot", "pivot()"),
    *(_t(f"pivot_{level}", f"pivot {level}|floor pivot {level}|floor {level}|{level}", f"pivot_{level}()")
      for level in ("r1", "r2", "r3", "s1", "s2", "s3")),
    *(_t(f"cam_{level}", f"camarilla {level}|cam {level}", f"cam_{level}()")
      for level in ("r1", "r2", "r3", "r4", "s1", "s2", "s3", "s4")),
    _t("cpr_pivot", "cpr pivot|central pivot range pivot|cpr central pivot", "cpr_pivot()"),
    _t("cpr_bc", "cpr bc|cpr bottom central|cpr bottom centre|cpr bottom central pivot", "cpr_bc()"),
    _t("cpr_tc", "cpr tc|cpr top central|cpr top centre|cpr top central pivot", "cpr_tc()"),
)
SUPPORTED_FUNCTIONS = {row.function for row in INDICATOR_TERMS} | {"cross_above", "cross_below", "max", "min", "between"}

_ADVANCED_GROUPS = (
    (("rma", "rvwap", "sum", "median", "stdev", "zscore", "abs", "log", "sqrt", "sign", "cummax", "cummin", "floor_to", "nz", "iff"), "Low-level mathematical building block."),
    (("mcginley", "linreg", "slope", "r2", "stderr", "quad_a", "quad_b", "quad_c", "quad_fit", "dtw_distance", "skew", "correl", "beta", "autocorr", "percentrank"), "Advanced statistical indicator requiring an expert form."),
    (("ema_pullback_entry", "count", "all_of", "any_of", "rising", "falling", "barssince", "valuewhen"), "Strategy-composition primitive, not a standalone indicator."),
    (("rsi_all", "ema_all", "ppo", "weis_wave_volume", "weis_prev_wave_volume", "weis_wave_direction", "pvt", "nvi", "pvi", "force", "eom", "kvo", "kvo_signal", "kst", "stc", "vi_plus", "vi_minus", "midpoint", "dpo", "rvi", "rvi_signal", "chop", "mass_index", "ulcer", "parkinson", "chaikin_vol", "fisher", "ift_rsi", "wt1", "wt2", "demarker", "laguerre_rsi", "cog", "gapo", "er", "vstop"), "Specialist indicator outside the common vocabulary."),
    (("swing_high", "swing_low", "swing_high_age", "swing_low_age", "swing_low_value", "swing_high_value"), "Swing primitive needs confirmation and occurrence parameters."),
    (("vwap_std", "minute_of_session", "bar_of_session", "session_open", "smart_money_index", "virgin_cpr_touch", "virgin_cpr_count", "open_fvg_direction", "open_fvg_count", "slot_rvol", "vp_poc", "vp_vah", "vp_val", "vp_density", "cusum_up", "window_high", "window_low"), "Advanced intraday primitive needing lane-specific semantics."),
    (("kalman", "hurst", "updown_entropy", "day_of_month", "day_of_week", "month", "session_of_month"), "Advanced model or calendar primitive."),
    (("feature", "htf", "bench", "ref_symbol"), "Requires external feature, timeframe, benchmark or symbol context."),
    (("adf_critical", "adf_stat", "bos", "harmonic", "hmm_bull_prob", "knn_analogue", "meta_prob",
      "order_block_high", "order_block_low", "pattern", "pattern_level", "pitchfork", "pnf_boxes",
      "pnf_breakout", "pnf_direction", "trendline", "trendline_slope", "vcp_contractions", "vcp_depth"),
     "Advanced structure, statistical or meta-model primitive requiring an expert form."),
)
ADVANCED_ONLY_REASONS = {name: reason for names, reason in _ADVANCED_GROUPS for name in names}
ADVANCED_ONLY = set(ADVANCED_ONLY_REASONS)


def _num(value: Any) -> str:
    x = float(value)
    return str(int(x)) if x.is_integer() else f"{x:g}"


def _norm(text: str) -> str:
    value = text.strip().lower().replace("×", " x ").replace("'", "").replace("’", "")
    value = re.sub(r"(?<=[a-z])[-/](?=[a-z])", " ", value)
    value = re.sub(r"(?<=\d)-(?=[a-z])", " ", value)
    value = re.sub(r"[(),:;!?]", " ", value)
    value = re.sub(r"(?<!\d)\.(?!\d)", " ", value)
    value = " ".join(value.replace("% k", "%k").replace("% d", "%d").split())
    return re.sub(r"(?<=\d)x(?=[a-z])", " x ", value)


_TERM_FILLERS = {"a", "an", "the", "value", "of", "is", "band", "bands", "line", "lines", "level", "levels", "candle", "candles"}


def _term_norm(text: str) -> str:
    """Canonical indicator spelling; comparison grammar remains untouched."""
    return " ".join(word for word in _norm(text).split() if word not in _TERM_FILLERS)


PHRASE_ROWS = tuple(sorted(((_term_norm(p), row) for row in INDICATOR_TERMS for p in row.phrases),
                           key=lambda x: len(x[0]), reverse=True))


def _make(row: IndicatorTerm, numbers: list[str]) -> str:
    if len(numbers) > len(row.defaults):
        raise NotUnderstood(" ".join((row.phrases[0], *numbers)))
    values = list(row.defaults)
    for i, value in enumerate(numbers):
        values[i] = float(value)
    if any(v <= 0 or v > 5000 for v in values):
        raise NotUnderstood(row.phrases[0])
    return row.template.format(*map(_num, values))


def indicator_expression(name: Any, *parameters: Any) -> str:
    value = _term_norm(str(name or ""))
    for phrase, row in PHRASE_ROWS:
        if value in {phrase, _term_norm(row.function)}:
            return _make(row, [str(v) for v in parameters if v not in (None, "")])
    raise NotUnderstood(str(name))


def _operand(text: str) -> str:
    value = re.sub(r"^(?:the|a|an)\s+", "", _norm(text))
    lagged = bool(re.search(r"\s+(?:previous\s+bar|(?:of\s+)?1\s+bar\s+ago)$", value))
    if lagged:
        value = re.sub(r"\s+(?:previous\s+bar|(?:of\s+)?1\s+bar\s+ago)$", "", value).strip()
    if re.fullmatch(NUM, value):
        return _num(value)
    variables = {"price": "close", "closing price": "close", "close": "close", "open": "open", "high": "high", "low": "low", "volume": "volume", "body": "body", "candle body": "body", "upper wick": "upper_wick", "lower wick": "lower_wick", "cloud upper": "max(senkou_a(), senkou_b())", "cloud lower": "min(senkou_a(), senkou_b())"}
    if value in variables:
        return variables[value]
    m = re.fullmatch(r"(?:(52)\s*(?:weeks?|w)|(1)\s*year|([0-9]+)\s*(?:day|days|d|bar|bars))\s+(high|low)", value)
    if m:
        n, side = (252 if m.group(1) or m.group(2) else int(m.group(3))), m.group(4)
        result = f"{'highest' if side == 'high' else 'lowest'}({side}, {n})"
        return result + ("[1]" if lagged else "")
    m = re.fullmatch(r"(?:([0-9]+)\s*(?:day|bar|period)\s+)?average\s+volume", value)
    if m:
        return f"sma(volume, {int(m.group(1) or 20)})"
    term_value = _term_norm(value)
    term_value = re.sub(r"^(ema|sma|wma|hma|dema|tema|kama|rsi|cci|mfi|adx|atr|roc)(-?\d)", r"\1 \2", term_value)
    for phrase, row in PHRASE_ROWS:
        m = re.fullmatch(re.escape(phrase) + rf"(?:\s+((?:{NUM})(?:\s+{NUM})*))?", term_value)
        if m:
            result = _make(row, re.findall(NUM, m.group(1) or ""))
            return result + ("[1]" if lagged else "")
        m = re.fullmatch(rf"({NUM})\s+" + re.escape(phrase), term_value)
        if m and row.defaults:
            result = _make(row, [m.group(1)])
            return result + ("[1]" if lagged else "")
    m = re.fullmatch(rf"({NUM})\s*(?:times|x)\s+(.+)", value)
    if m:
        return f"{_num(m.group(1))} * {_operand(m.group(2))}"
    m = re.fullmatch(rf"(.+)\s+(?:times|x)\s+({NUM})", value)
    if m:
        return f"{_operand(m.group(1))} * {_num(m.group(2))}"
    raise NotUnderstood(text)


def _is_price(expression: str) -> bool:
    return expression in {"close", "open", "high", "low"}


def _previous_breakout_level(expression: str) -> str:
    if expression.endswith("]"):
        return expression
    if re.match(r"^(?:highest|lowest|donchian_(?:upper|lower|middle)|window_(?:high|low))\(", expression):
        return expression + "[1]"
    return expression


def _comparison_operands(left_text: str, right_text: str) -> tuple[str, str]:
    left, right = _operand(left_text), _operand(right_text)
    if _is_price(left):
        right = _previous_breakout_level(right)
    if _is_price(right):
        left = _previous_breakout_level(left)
    return left, right


def _atom(text: str) -> str:
    atom = _norm(text)
    special = {"supertrend buy": "supertrend_dir(10, 3) > 0", "supertrend sell": "supertrend_dir(10, 3) < 0", "gap up": "day_open() > prev_day_close()", "gap down": "day_open() < prev_day_close()", "above cloud": "close > max(senkou_a(), senkou_b())", "price above cloud": "close > max(senkou_a(), senkou_b())", "below cloud": "close < min(senkou_a(), senkou_b())", "price below cloud": "close < min(senkou_a(), senkou_b())", "macd crosses above signal": "cross_above(macd(close, 12, 26), macd_signal(close, 12, 26, 9))", "macd crosses below signal": "cross_below(macd(close, 12, 26), macd_signal(close, 12, 26, 9))"}
    if atom in special:
        return special[atom]
    state = re.fullmatch(r"(?:(.+?)\s+)?(turns?\s+|flips?\s+)?(green|red|bullish|bearish)(?:\s+candles?)?", atom)
    if state:
        subject, turns, direction = _term_norm(state.group(1) or ""), bool(state.group(2)), state.group(3)
        bullish = direction in {"green", "bullish"}
        if subject in {"supertrend", "super trend", "st"}:
            if turns:  # a change of direction on this bar, not merely the current state
                return f"{'cross_above' if bullish else 'cross_below'}(supertrend_dir(10, 3), 0)"
            return f"supertrend_dir(10, 3) {'>' if bullish else '<'} 0"
        if subject in {"heikin ashi", "heiken ashi", "ha"}:
            if turns:
                return (f"{'cross_above' if bullish else 'cross_below'}(ha_close() - ha_open(), 0)")
            return f"ha_close() {'>' if bullish else '<'} ha_open()"
        if not subject:
            return f"close {'>' if bullish else '<'} open"
    m = re.fullmatch(rf"volume\s+(?:above|greater than)\s+({NUM})\s*(?:times|x)\s+(?:the\s+)?(?:([0-9]+)\s*(?:days?|bars?)\s+)?average\s+volume", atom)
    if m:
        return f"volume > {_num(m.group(1))} * sma(volume, {int(m.group(2) or 20)})"
    m = re.fullmatch(rf"(?:price|close)?\s*(?:near|within)\s+({NUM})\s*%\s*(?:of\s+)?(.+)", atom)
    if m:
        pct, level = float(m.group(1)), _operand(m.group(2))
        if not 0 < pct <= 100:
            raise NotUnderstood(atom)
        return f"close >= {level} * {1-pct/100:.10g} and close <= {level} * {1+pct/100:.10g}"
    m = re.fullmatch(rf"(.+?)\s+between\s+({NUM})\s+and\s+({NUM})", atom)
    if m:
        return f"between({_operand(m.group(1))}, {_num(m.group(2))}, {_num(m.group(3))})"
    m = re.fullmatch(r"(.+?)\s+(?:(?:cross(?:es|ing|ed)?\s+(above|over|below|under))|x)\s+(.+)", atom)
    if m:
        left, right = _comparison_operands(m.group(1), m.group(3))
        return f"{'cross_below' if m.group(2) in {'below','under'} else 'cross_above'}({left}, {right})"
    m = re.fullmatch(r"(.+?)\s+(greater\s+than\s+or\s+equal\s+to|less\s+than\s+or\s+equal\s+to|at\s+least|at\s+most|above|below|greater\s+than|less\s+than|equal\s+to)\s+(.+)", atom)
    if m:
        ops = {"greater than or equal to": ">=", "less than or equal to": "<=", "at least": ">=", "at most": "<=", "above": ">", "below": "<", "greater than": ">", "less than": "<", "equal to": "=="}
        left, right = _comparison_operands(m.group(1), m.group(3))
        return f"{left} {ops[m.group(2)]} {right}"
    raise NotUnderstood(text)


def _expression(text: str) -> str:
    protected = re.sub(rf"\bbetween\s+({NUM})\s+and\s+({NUM})\b", lambda m: f"between {m.group(1)} __BAND__ {m.group(2)}", text, flags=re.I)
    if re.search(r"\b(?:near|within)\b", protected, re.I):
        return _atom(protected.replace("__BAND__", "and"))
    parts = re.split(r"\s+(and|or)\s+", protected, flags=re.I)
    return " ".join(part.lower() if i % 2 else _atom(part.replace("__BAND__", "and")) for i, part in enumerate(parts))


def _fragment(expression: str, timeframe: str, direction: str) -> dict[str, Any]:
    canonical = dsl.unparse(dsl.parse(expression))
    fragment = {"entry": canonical, "direction": direction, "applicability": {"symbols": "*", "timeframes": [timeframe], "regimes": ["ALL"]}}
    strategy_library.validate(strategy_library.normalize({"id": "s36-validation-probe", "name": "S36 validation probe", "origin": "USER_DEFINED", "exit": {"max_hold_bars": 10}, **fragment}))
    return fragment


def words_to_rule(text: str) -> dict[str, Any]:
    if not isinstance(text, str) or not text.strip():
        raise NotUnderstood("empty phrase")
    if len(text) > 1000:
        raise NotUnderstood("phrase longer than 1000 characters")
    phrase = re.sub(r"^(?:show(?: me)?|find|scan for|stocks? (?:having|with|where)|shares? (?:having|with|where))\s+", "", _norm(text))
    direction = "long"
    direction_match = re.search(r"\s+(?:for\s+the\s+|for\s+|on\s+the\s+)?(long|short)(?:\s+side)?\s*$", phrase)
    if direction_match:
        direction = direction_match.group(1)
        phrase = phrase[:direction_match.start()].strip()
    tf = "1d"
    m = re.search(r"\s+(?:on|using)\s+(?:the\s+)?(?:(\d+)\s*)?(minutes?|mins?|hours?|hourly|days?|daily|weeks?|weekly|months?|monthly)(?:\s+(?:timeframe|chart))?\s*$", phrase)
    if m:
        n, unit = int(m.group(1) or 1), m.group(2)
        tf = f"{n}m" if unit.startswith(("min", "minute")) else f"{n*60}m" if unit.startswith("hour") else "1d" if unit.startswith("day") or unit == "daily" else "1w" if unit.startswith("week") or unit == "weekly" else "1mo"
        phrase = phrase[:m.start()].strip()
    if not direction_match:
        m = re.search(r"\s+(?:for\s+the\s+|for\s+|on\s+the\s+)?(long|short)(?:\s+side)?\s*$", phrase)
        if m:
            direction = m.group(1)
            phrase = phrase[:m.start()].strip()
    if tf not in strategy_library.TIMEFRAMES:
        raise NotUnderstood(tf)
    expression = _expression(phrase)
    if tf == "1d" and dsl.functions_used(dsl.parse(expression)) & dsl.INTRADAY_ONLY:
        tf = "5m"
    return _fragment(expression, tf, direction)


parse_words = words_to_rule


def _plain(node: tuple) -> str:
    kind = node[0]
    if kind == "num": return _num(node[1])
    if kind in {"str", "var"}: return str(node[1])
    if kind in {"and", "or"}: return f"{_plain(node[1])} {kind} {_plain(node[2])}"
    if kind == "lag":
        base, bars = node[1], _plain(node[2])
        if bars == "1" and base[0] == "call" and base[1] in {"highest", "lowest"}:
            n = _plain(base[2][1]); side = "high" if base[1] == "highest" else "low"
            return f"{'52 week' if n == '252' else n + ' day'} {side}"
        return f"{_plain(base)} of {bars} bar ago"
    if kind == "cmp":
        word = {">": "above", "<": "below", ">=": "at least", "<=": "at most", "==": "equal to", "!=": "not equal to"}[node[1]]
        return f"{_plain(node[2])} {word} {_plain(node[3])}"
    if kind == "bin":
        word = {"*": "times", "+": "plus", "-": "minus", "/": "divided by"}[node[1]]
        return f"{_plain(node[2])} {word} {_plain(node[3])}"
    if kind == "call":
        name, args = node[1], node[2]
        if name in {"cross_above", "cross_below"}: return f"{_plain(args[0])} {'crosses above' if name == 'cross_above' else 'crosses below'} {_plain(args[1])}"
        if name == "between": return f"{_plain(args[0])} between {_plain(args[1])} and {_plain(args[2])}"
        if name == "max" and {_plain(a) for a in args} == {"ichimoku senkou span a", "ichimoku senkou span b"}: return "cloud upper"
        if name == "min" and {_plain(a) for a in args} == {"ichimoku senkou span a", "ichimoku senkou span b"}: return "cloud lower"
        if name == "sma" and len(args) == 2 and _plain(args[0]) == "volume": return f"{_plain(args[1])} day average volume"
        if name in {"highest", "lowest"} and len(args) == 2:
            return f"{'highest high' if name == 'highest' else 'lowest low'} {_plain(args[1])}"
        rows = [row for row in INDICATOR_TERMS if row.function == name]
        if rows:
            row, nums = rows[0], [_plain(a) for a in args if a[0] == "num"]
            return row.phrases[0] + ((" " + " ".join(nums)) if nums else "")
        return name.replace("_", " ") + ("" if not args else " of " + ", ".join(_plain(a) for a in args))
    return dsl.unparse(node)


def rule_to_words(rule: Mapping[str, Any] | str) -> str:
    if isinstance(rule, str): expression, tf, direction = rule, None, None
    else:
        expression = str(rule.get("entry") or rule.get("expression") or "")
        app = rule.get("applicability") or {}; tfs = app.get("timeframes") if isinstance(app, Mapping) else None
        tf, direction = (tfs[0] if tfs else rule.get("timeframe")), (rule.get("direction") or rule.get("side"))
    words = _plain(dsl.parse(expression))
    if direction == "short": words += " for short"
    if tf: words += f" on {TF_WORDS.get(str(tf), str(tf))}"
    return words


render_rule = rule_to_words


def strategy_definition(rule: Mapping[str, Any], *, strategy_id: str, name: str, exit_rule: Mapping[str, Any]) -> dict[str, Any]:
    doc = strategy_library.normalize({"id": strategy_id, "name": name, "origin": "USER_DEFINED", "entry": rule.get("entry") or rule.get("expression"), "direction": rule.get("direction") or rule.get("side") or "long", "applicability": rule.get("applicability") or {"symbols": "*", "timeframes": [rule.get("timeframe", "1d")]}, "exit": dict(exit_rule)})
    strategy_library.validate(doc); return doc


def create_draft(library: strategy_library.StrategyLibrary, rule: Mapping[str, Any], *, strategy_id: str, name: str, exit_rule: Mapping[str, Any]) -> strategy_library.StrategyDef:
    definition = library.create(strategy_definition(rule, strategy_id=strategy_id, name=name, exit_rule=exit_rule))
    if definition.state != "Draft": raise RuntimeError("new strategy was not created as Draft")
    return definition


def _legacy(text: str) -> dict[str, str] | None:
    phrase = _norm(text)
    m = re.fullmatch(r"(?:stocks?\s+|price\s+|close\s+)?(?:near|within)\s+(\d+(?:\.\d+)?)\s*%\s*(?:of\s+)?(?:the\s+)?(ema|sma)\s*\(?\s*(\d+)\s*\)?(?:\s+(?:daily|on daily))?", phrase)
    if m:
        pct, kind, period = m.groups(); tol = float(pct) / 100; ind = f"{kind}(close, {period})"
        return {"expression": f"close >= {ind} * {1-tol:.10g} and close <= {ind} * {1+tol:.10g}", "interpretation": f"Closing price within ±{pct}% of {kind.upper()}{period}, including both boundaries, on the selected timeframe's latest completed candle."}
    m = re.fullmatch(r"(?:stocks?\s+|shares?\s+)?(?:having\s+|with\s+|where\s+)?(?:a\s+)?(?:\d+\s*(?:m|min|minute)s?\s+)?(?:candle|price|close)?\s*(?:outside|beyond)\s+(?:the\s+)?bollinger\s+bands?(?:\s*\(?\s*(\d+)\s*(?:,\s*(\d+(?:\.\d+)?))?\s*\)?)?", phrase)
    if m:
        n, k = int(m.group(1) or 20), float(m.group(2) or 2); ks = f"{k:g}"
        return {"expression": f"close > sma(close, {n}) + {ks} * stdev(close, {n}) or close < sma(close, {n}) - {ks} * stdev(close, {n})", "interpretation": f"Latest completed candle close outside standard Bollinger Bands ({n}-period SMA, {ks} population standard deviations) on the selected timeframe."}
    return None


def convert(text: str) -> dict[str, Any]:
    if not isinstance(text, str) or not text.strip() or len(text) > 1000: raise ValueError("Enter a filter of 1–1000 characters.")
    old = _legacy(text)
    if old: return old
    rule = words_to_rule(text)
    return {"expression": rule["entry"], "interpretation": rule_to_words(rule)}


def decipher(text: str, model: str = "qwen3:14b") -> dict[str, Any]:
    try: return {**convert(text), "source": "Rule converter"}
    except NotUnderstood: pass
    prompt = "Translate the stock screener request to one boolean Stock GPLM DSL expression. Return JSON only: expression, interpretation, clarification. Never invent thresholds; use registered DSL functions only."
    payload = json.dumps({"model": model, "stream": False, "think": False, "format": "json", "options": {"temperature": 0, "num_predict": 500}, "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": text}]}).encode()
    request = urllib.request.Request("http://127.0.0.1:11434/api/chat", payload, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=90) as response: raw = response.read(65537)
        if len(raw) > 65536: raise ValueError("Local model response exceeded the size limit")
        doc = json.loads(json.loads(raw)["message"]["content"])
    except Exception as exc: raise ValueError(f"Local model could not decipher the filter: {type(exc).__name__}. Check Ollama and {model}.") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("expression"), str) or doc.get("clarification") or not doc["expression"].strip(): raise ValueError(str(doc.get("clarification") or "Local model did not return a valid filter")[:500])
    expression = doc["expression"].strip(); node = dsl.parse(expression)
    probe = pd.DataFrame({k: np.arange(1, 301, dtype=float) for k in ("open", "high", "low", "close", "volume")}); probe["session"] = "2026-01-01"; probe["end_ns"] = np.arange(300, dtype=np.int64)
    dsl.evaluate(node, dsl.Context.from_frame(probe, "1d", False))
    return {"expression": expression, "interpretation": str(doc.get("interpretation") or rule_to_words(expression))[:1000], "source": f"Local Ollama · {model}"}


def matches(frame: pd.DataFrame, expression: str, timeframe: str) -> bool:
    ctx = dsl.Context.from_frame(frame, timeframe, False)
    result = dsl._bool(ctx, dsl.evaluate(dsl.parse(expression), ctx))
    return bool(len(result) and result[-1])


__all__ = ["ADVANCED_ONLY", "ADVANCED_ONLY_REASONS", "INDICATOR_TERMS", "NotUnderstood", "SUPPORTED_FUNCTIONS", "convert", "create_draft", "decipher", "indicator_expression", "matches", "parse_words", "render_rule", "rule_to_words", "strategy_definition", "words_to_rule"]

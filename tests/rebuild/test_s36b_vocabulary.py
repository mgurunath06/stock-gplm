import numpy as np
import pandas as pd
import pytest

from stock_gplm.app import strategy_dsl as dsl
from stock_gplm.app.rule_builder import build_rule
from stock_gplm.app.text_screener import (
    ADVANCED_ONLY, ADVANCED_ONLY_REASONS, INDICATOR_TERMS, SUPPORTED_FUNCTIONS,
    NotUnderstood, rule_to_words, words_to_rule,
)


PHRASE_CASES = [
    # Reviewer phrases.
    ("close crosses above bollinger upper band", "cross_above(close, bb_upper(close, 20, 2))", "1d", "long"),
    ("supertrend turns green on 15 minute", "cross_above(supertrend_dir(10, 3), 0)", "15m", "long"),
    ("close above cpr top central", "(close > cpr_tc())", "1d", "long"),
    ("heikin ashi green candle", "(ha_close() > ha_open())", "1d", "long"),
    ("stochastic k crosses above d", "cross_above(stoch_k(14, 3), stoch_d(14, 3, 3))", "1d", "long"),
    ("close above camarilla r3", "(close > cam_r3())", "1d", "long"),
    ("close above 52 week high", "(close > highest(high, 252)[1])", "1d", "long"),
    ("rsi 14 below 30 and close above vwap", "((rsi(close, 14) < 30) and (close > vwap()))", "5m", "long"),
    # Varied real-world daily/intraday, long/short, state, cross, boolean and volume requests.
    ("Close, crosses above the Bollinger upper band.", "cross_above(close, bb_upper(close, 20, 2))", "1d", "long"),
    ("BOLL lower line below close", "(bb_lower(close, 20, 2) < close)", "1d", "long"),
    ("close crosses below bb lower 20 2", "cross_below(close, bb_lower(close, 20, 2))", "1d", "long"),
    ("super trend is bearish", "(supertrend_dir(10, 3) < 0)", "1d", "long"),
    ("ST turns green on 5-minute chart", "cross_above(supertrend_dir(10, 3), 0)", "5m", "long"),
    ("parabolic SAR below close", "(psar(0.02, 0.2) < close)", "1d", "long"),
    ("close above PSAR", "(close > psar(0.02, 0.2))", "1d", "long"),
    ("HMA 55 above SMA 200", "(hma(close, 55) > sma(close, 200))", "1d", "long"),
    ("VWAP below close using 15 minutes", "(vwap() < close)", "15m", "long"),
    ("close above CPR TC", "(close > cpr_tc())", "1d", "long"),
    ("close below cpr bottom central level", "(close < cpr_bc())", "1d", "long"),
    ("close above pivot", "(close > pivot())", "1d", "long"),
    ("close above r2", "(close > pivot_r2())", "1d", "long"),
    ("close below floor s1", "(close < pivot_s1())", "1d", "long"),
    ("close above cam r4", "(close > cam_r4())", "1d", "long"),
    ("close below camarilla s3", "(close < cam_s3())", "1d", "long"),
    ("stoch %k crosses above %d", "cross_above(stoch_k(14, 3), stoch_d(14, 3, 3))", "1d", "long"),
    ("stochastic k 9 3 crosses below stochastic d", "cross_below(stoch_k(9, 3), stoch_d(14, 3, 3))", "1d", "long"),
    ("stochrsi %k 14 14 3 above stochrsi %d 14 14 3 3", "(stochrsi_k(14, 14, 3) > stochrsi_d(14, 14, 3, 3))", "1d", "long"),
    ("Williams %R 10 below -80", "(willr(10) < -80)", "1d", "long"),
    ("HA is bullish", "(ha_close() > ha_open())", "1d", "long"),
    ("heiken ashi red candle", "(ha_close() < ha_open())", "1d", "long"),
    ("green candle", "(close > open)", "1d", "long"),
    ("red candle for short", "(close < open)", "1d", "short"),
    ("close above 52w high", "(close > highest(high, 252)[1])", "1d", "long"),
    ("close below 1 year low", "(close < lowest(low, 252)[1])", "1d", "long"),
    ("close above 20 day high", "(close > highest(high, 20)[1])", "1d", "long"),
    ("30d low above close", "(lowest(low, 30)[1] > close)", "1d", "long"),
    ("close above donchian upper band 20", "(close > donchian_upper(20)[1])", "1d", "long"),
    ("donchian lower 55 below close", "(donchian_lower(55)[1] < close)", "1d", "long"),
    ("close above Keltner upper 20 2 10", "(close > kc_upper(20, 2, 10))", "1d", "long"),
    ("tenkan 9 crosses above kijun 26", "cross_above(ichimoku_tenkan(9), ichimoku_kijun(26))", "1d", "long"),
    ("macd crosses below signal", "cross_below(macd(close, 12, 26), macd_signal(close, 12, 26, 9))", "1d", "long"),
    ("RSI 7 above 60 or MFI 10 below 20", "((rsi(close, 7) > 60) or (mfi(10) < 20))", "1d", "long"),
    ("price within 2% of hma 50", "((close >= (hma(close, 50) * 0.98)) and (close <= (hma(close, 50) * 1.02)))", "1d", "long"),
    ("volume above 2 times average volume", "(volume > (2 * sma(volume, 20)))", "1d", "long"),
    ("volume above 1.5 x 50 days average volume", "(volume > (1.5 * sma(volume, 50)))", "1d", "long"),
    ("close above yesterday high", "(close > prev_day_high())", "1d", "long"),
    ("close below yesterday's low", "(close < prev_day_low())", "1d", "long"),
    ("previous day close above open", "(prev_day_close() > open)", "1d", "long"),
    ("close above previous high", "(close > prev_day_high())", "1d", "long"),
    ("gap up", "(day_open() > prev_day_close())", "1d", "long"),
    ("gap down for short", "(day_open() < prev_day_close())", "1d", "short"),
    ("above cloud", "(close > max(senkou_a(), senkou_b()))", "1d", "long"),
    ("price below cloud for short on 1 hour", "(close < min(senkou_a(), senkou_b()))", "60m", "short"),
    ("CCI 20 above 100 and ADX 14 above 25", "((cci(20) > 100) and (adx(14) > 25))", "1d", "long"),
    ("plus DI 14 crosses below minus DI 14", "cross_below(plus_di(14), minus_di(14))", "1d", "long"),
    ("OBV above 0 or CMF 20 above 0", "((obv() > 0) or (cmf(20) > 0))", "1d", "long"),
    ("close above VWAP and volume above 3 times 30 day average volume on 15 minute for long", "((close > vwap()) and (volume > (3 * sma(volume, 30))))", "15m", "long"),
]


@pytest.mark.parametrize("phrase,expected,timeframe,direction", PHRASE_CASES)
def test_real_world_phrases_have_exact_dsl_and_round_trip(phrase, expected, timeframe, direction):
    first = words_to_rule(phrase)
    assert first["entry"] == expected
    assert first["applicability"]["timeframes"] == [timeframe]
    assert first["direction"] == direction
    rendered = rule_to_words(first)
    assert words_to_rule(rendered) == first


def test_rendered_words_keep_explicit_indicator_parameters():
    rendered = rule_to_words(words_to_rule("rsi 14 below 30 and hma 55 above ema 21"))
    assert "relative strength index 14" in rendered
    assert "hull moving average 55" in rendered
    assert "exponential moving average 21" in rendered


@pytest.mark.parametrize("phrase,function", [
    ("bollinger upper above close", "bb_upper"), ("percent b above 0.8", "pctb"),
    ("keltner lower below close", "kc_lower"), ("donchian middle above close", "donchian_middle"),
    ("supertrend buy", "supertrend_dir"), ("parabolic sar below close", "psar"),
    ("tenkan above kijun", "ichimoku_tenkan"), ("macd crosses above signal", "macd"),
    ("rsi below 30", "rsi"), ("stochastic k above stochastic d", "stoch_k"),
    ("williams r below -80", "willr"), ("plus di above minus di", "plus_di"),
    ("historical volatility above 0.2", "hv"), ("obv above 0", "obv"),
    ("heikin ashi green", "ha_close"), ("previous day high below close", "prev_day_high"),
    ("opening range high below close", "or_high"), ("52 week high below close", "highest"),
    ("volume above 2 times average volume", "sma"), ("gap up", "day_open"),
    ("price within 1% of ema 20", "ema"), ("cpr pivot below close", "cpr_pivot"),
])
def test_terms_render_and_round_trip(phrase, function):
    first = words_to_rule(phrase)
    assert function in dsl.functions_used(dsl.parse(first["entry"]))
    rendered = rule_to_words(first)
    second = words_to_rule(rendered)
    assert second == first


def test_form_uses_the_same_vocabulary_table():
    words = words_to_rule("bollinger upper 20 2 above close")
    form = build_rule([{"indicator": "bollinger upper", "period": 20,
                        "deviation": 2, "comparison": "above", "value_indicator": "close"}])
    assert form == words


@pytest.mark.parametrize("row", INDICATOR_TERMS, ids=lambda row: row.function)
def test_every_vocabulary_row_round_trips(row):
    first = words_to_rule(f"{row.phrases[0]} above 0")
    assert words_to_rule(rule_to_words(first)) == first


def test_registry_has_words_or_an_explicit_advanced_reason():
    registered = set(dsl.FUNCTIONS)
    missing = registered - SUPPORTED_FUNCTIONS - ADVANCED_ONLY
    if missing:
        raise AssertionError(",".join(sorted(missing)))
    assert not ((SUPPORTED_FUNCTIONS | ADVANCED_ONLY) - registered), sorted((SUPPORTED_FUNCTIONS | ADVANCED_ONLY) - registered)
    assert ADVANCED_ONLY == set(ADVANCED_ONLY_REASONS)
    assert all(reason and "\n" not in reason for reason in ADVANCED_ONLY_REASONS.values())
    assert {row.function for row in INDICATOR_TERMS} <= registered


def test_unknown_part_is_reported_verbatim():
    with pytest.raises(NotUnderstood, match="^not understood: moon phase$"):
        words_to_rule("moon phase")


def _frame(open_, high, low, close, sessions=None, intraday=False):
    n = len(close)
    frame = pd.DataFrame({"open": open_, "high": high, "low": low, "close": close,
                          "volume": np.ones(n), "session": sessions or [f"2026-01-{i+1:02d}" for i in range(n)],
                          "end_ns": np.arange(n, dtype=np.int64)})
    return dsl.Context.from_frame(frame, "1m" if intraday else "1d", intraday)


def test_new_previous_session_levels_are_hand_checked_and_causal():
    ctx = _frame([9, 10, 100, 200], [10, 12, 999, 999], [8, 9, 1, 1], [9, 11, 500, 600],
                 ["2026-01-01", "2026-01-01", "2026-01-02", "2026-01-02"], True)
    expected = {"pivot()": 31/3, "pivot_r1()": 38/3, "pivot_r2()": 43/3, "pivot_r3()": 50/3,
                "pivot_s1()": 26/3, "pivot_s2()": 19/3, "pivot_s3()": 14/3,
                "cam_r1()": 11 + 4*1.1/12, "cam_r2()": 11 + 4*1.1/6,
                "cam_r3()": 11 + 4*1.1/4, "cam_r4()": 11 + 4*1.1/2,
                "cam_s1()": 11 - 4*1.1/12, "cam_s2()": 11 - 4*1.1/6,
                "cam_s3()": 11 - 4*1.1/4, "cam_s4()": 11 - 4*1.1/2,
                "cpr_pivot()": 31/3, "cpr_bc()": 10, "cpr_tc()": 32/3}
    for expression, value in expected.items():
        result = dsl.evaluate(dsl.parse(expression), ctx)
        assert result[2] == pytest.approx(value)
        assert result[3] == pytest.approx(value)


def test_new_band_and_ichimoku_calculations_and_population_bollinger():
    ctx = _frame([1]*4, [2, 4, 6, 8], [0, 2, 4, 6], [1, 2, 3, 4])
    assert dsl.evaluate(dsl.parse("bb_middle(close, 3)"), ctx)[2] == 2
    assert dsl.evaluate(dsl.parse("bb_upper(close, 3, 2)"), ctx)[2] == pytest.approx(2 + 2*np.sqrt(2/3))
    assert dsl.evaluate(dsl.parse("donchian_upper(3)"), ctx)[2] == 6
    assert dsl.evaluate(dsl.parse("donchian_lower(3)"), ctx)[2] == 0
    assert dsl.evaluate(dsl.parse("donchian_middle(3)"), ctx)[2] == 3
    assert dsl.evaluate(dsl.parse("ichimoku_tenkan(3)"), ctx)[2] == 3
    assert dsl.evaluate(dsl.parse("ichimoku_kijun(3)"), ctx)[2] == 3


def test_supertrend_direction_known_rise_then_break():
    ctx = _frame([10]*6, [11, 12, 13, 14, 10, 9], [9, 10, 11, 12, 7, 6], [10, 11, 12, 13, 8, 7])
    direction = dsl.evaluate(dsl.parse("supertrend_dir(2, 1)"), ctx)
    np.testing.assert_allclose(direction, [np.nan, np.nan, 1, 1, -1, -1], equal_nan=True)


def test_dsl_function_names_are_unique():
    """A new function must never silently replace an existing one (S36b r2 clash)."""
    from stock_gplm.app import strategy_dsl as dsl
    import inspect, re
    names = re.findall(r'fn\("([a-z_0-9]+)"', inspect.getsource(dsl))
    dupes = sorted({n for n in names if names.count(n) > 1})
    assert not dupes
    assert dsl.FUNCTIONS["r2"][0:2] == (2, 2)

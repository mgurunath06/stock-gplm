from __future__ import annotations

import pytest

from stock_gplm.app.rule_builder import build_rule
from stock_gplm.app.strategy_library import StrategyLibrary
from stock_gplm.app.text_screener import NotUnderstood, create_draft, rule_to_words, words_to_rule


CASES = [
    ("close crosses above 20 ema on 15 minute", "cross_above(close, ema(close, 20))", "15m", "long",
     [{"indicator": "close", "comparison": "crosses above", "value_indicator": "ema", "value_period": 20}]),
    ("ema 13 crosses below ema 20 for short", "cross_below(ema(close, 13), ema(close, 20))", "1d", "short",
     [{"indicator": "ema", "period": 13, "comparison": "crosses below", "value_indicator": "ema", "value_period": 20}]),
    ("rsi 14 below 30", "(rsi(close, 14) < 30)", "1d", "long",
     [{"indicator": "rsi", "period": 14, "comparison": "below", "value": 30}]),
    ("close above 100", "(close > 100)", "1d", "long",
     [{"indicator": "close", "comparison": "above", "value": 100}]),
    ("rsi 14 between 40 and 60", "between(rsi(close, 14), 40, 60)", "1d", "long",
     [{"indicator": "rsi", "period": 14, "comparison": "between", "lower": 40, "upper": 60}]),
    ("close below sma 50", "(close < sma(close, 50))", "1d", "long",
     [{"indicator": "close", "comparison": "below", "value_indicator": "sma", "value_period": 50}]),
    ("close above vwap on 5 minute", "(close > vwap())", "5m", "long",
     [{"indicator": "close", "comparison": "above", "value_indicator": "vwap"}]),
    ("volume above 2 times 20 day average volume", "(volume > (2 * sma(volume, 20)))", "1d", "long",
     [{"indicator": "volume", "comparison": "above", "value_indicator": "volume average",
       "value_period": 20, "multiplier": 2}]),
    ("ema 13 above ema 20 and rsi 14 above 50", "((ema(close, 13) > ema(close, 20)) and (rsi(close, 14) > 50))",
     "1d", "long",
     [{"indicator": "ema", "period": 13, "comparison": "above", "value_indicator": "ema", "value_period": 20},
      {"join": "and", "indicator": "rsi", "period": 14, "comparison": "above", "value": 50}]),
    ("close above ema 20 or close below sma 50", "((close > ema(close, 20)) or (close < sma(close, 50)))",
     "1d", "long",
     [{"indicator": "close", "comparison": "above", "value_indicator": "ema", "value_period": 20},
      {"join": "or", "indicator": "close", "comparison": "below", "value_indicator": "sma", "value_period": 50}]),
]


@pytest.mark.parametrize("phrase,expression,timeframe,side,blocks", CASES)
def test_words_render_round_trip_and_form_match(phrase, expression, timeframe, side, blocks):
    expected = {
        "entry": expression,
        "direction": side,
        "applicability": {"symbols": "*", "timeframes": [timeframe], "regimes": ["ALL"]},
    }
    parsed = words_to_rule(phrase)
    assert parsed == expected
    words = rule_to_words(parsed)
    assert words_to_rule(words) == parsed
    assert build_rule(blocks, timeframe=timeframe, side=side) == parsed


def test_unknown_phrase_is_not_guessed():
    with pytest.raises(NotUnderstood, match=r"^not understood: fundamentals are excellent$"):
        words_to_rule("fundamentals are excellent")


def test_create_uses_existing_draft_path(tmp_path):
    library = StrategyLibrary([], tmp_path / "strategy-library")
    definition = create_draft(library, words_to_rule("rsi 14 below 30"), strategy_id="owner-rsi-draft",
                              name="Owner RSI draft", exit_rule={"max_hold_bars": 10})
    assert definition.state == "Draft"
    assert definition.doc["entry"] == "(rsi(close, 14) < 30)"

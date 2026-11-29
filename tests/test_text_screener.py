import numpy as np
import pandas as pd
import pytest

from stock_gplm.app.text_screener import convert, matches
from stock_gplm.app import text_screener
import io
import json


def test_ema_cross_and_above_have_different_meanings():
    crossing = convert("stocks having EMA 13xEMA 20")["expression"]
    above = convert("EMA13 above EMA20 and RSI14 above 50")["expression"]
    assert crossing == "cross_above(ema(close, 13), ema(close, 20))"
    assert " > " in above
    close = np.concatenate([np.full(100, 100.), np.arange(101., 150.)])
    f = pd.DataFrame({k: close for k in ("open", "high", "low", "close", "volume")})
    f["session"] = "2026-11-23"
    f["end_ns"] = np.arange(len(f), dtype=np.int64) * 60_000_000_000
    assert matches(f, above, "1d")
    assert not matches(f, crossing, "1d")


def test_unsupported_text_rejected():
    with pytest.raises(ValueError):
        convert("give me amazing stocks tomorrow")


def test_near_ema_percentage_is_symmetric_and_does_not_call_llm(monkeypatch):
    monkeypatch.setattr(text_screener.urllib.request, "urlopen", lambda *a, **k: pytest.fail("Unnecessary LLM call"))
    parsed = text_screener.decipher("stocks near 0.1 % of EMA 200 daily")
    assert "0.999" in parsed["expression"]
    assert "1.001" in parsed["expression"]
    assert "±0.1%" in parsed["interpretation"]
    close = np.full(300, 100.)
    f = pd.DataFrame({k: close.copy() for k in ("open", "high", "low", "close", "volume")})
    f["session"] = "2026-11-23"
    f["end_ns"] = np.arange(len(f), dtype=np.int64)
    assert matches(f, parsed["expression"], "1d")
    f.loc[len(f)-1, "close"] = 101.
    assert not matches(f, parsed["expression"], "1d")


def test_bollinger_outside_uses_standard_defaults_without_llm(monkeypatch):
    monkeypatch.setattr(text_screener.urllib.request, "urlopen", lambda *a, **k: pytest.fail("Unnecessary LLM call"))
    parsed = text_screener.decipher("stock having 5 min candle outside bollinger bands")
    assert parsed["expression"] == (
        "close > sma(close, 20) + 2 * stdev(close, 20) or "
        "close < sma(close, 20) - 2 * stdev(close, 20)"
    )
    assert "20-period SMA" in parsed["interpretation"]
    assert "2 population standard deviations" in parsed["interpretation"]


def test_local_nlp_fallback_validates_expression(monkeypatch):
    def reply(request, timeout):
        assert request.full_url == "http://127.0.0.1:11434/api/chat"
        return io.BytesIO(json.dumps({"message": {"content": json.dumps({
            "expression": "ema(close,13) > ema(close,20)",
            "interpretation": "13-period EMA is above the 20-period EMA", "clarification": ""
        })}}).encode())
    monkeypatch.setattr(text_screener.urllib.request, "urlopen", reply)
    parsed = text_screener.decipher("Find shares whose thirteen period exponential average is higher than the twenty period average")
    assert "Local Ollama" in parsed["source"]
    assert "ema(close,13)" in parsed["expression"]


def test_simple_rules_do_not_need_llm(monkeypatch):
    monkeypatch.setattr(text_screener.urllib.request, "urlopen", lambda *a, **k: pytest.fail("Unnecessary LLM call"))
    assert text_screener.decipher("EMA13 above EMA20")["source"] == "Rule converter"


def test_local_nlp_invalid_expression_rejected(monkeypatch):
    monkeypatch.setattr(text_screener.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(
        json.dumps({"message": {"content": json.dumps({"expression": "__import__('os')"})}}).encode()))
    with pytest.raises(ValueError):
        text_screener.decipher("Find a complicated unknown condition")

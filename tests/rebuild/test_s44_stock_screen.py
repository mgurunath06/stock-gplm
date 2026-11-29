from __future__ import annotations

import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
ANDROID = ROOT / "android/app/src/main/java/com/jaitralabs/stockgplm"


def test_api_contract_has_stock_chart_fires_and_why_shapes() -> None:
    contract = json.loads((ROOT / "src/stock_gplm/app/api/openapi.json").read_text(encoding="utf-8"))
    paths = contract["paths"]
    assert "/api/v1/stocks/{symbol}" in paths
    assert "/api/v1/stocks/{symbol}/bars" in paths
    assert "/api/v1/stocks/{symbol}/fires" in paths
    assert "/api/v1/why" in paths
    candle_required = contract["components"]["schemas"]["StockBars"]["properties"]["candles"]["items"]["required"]
    assert {"open", "high", "low", "close", "ema13", "ema20", "ema200"} <= set(candle_required)
    assert set(contract["components"]["schemas"]["StockFires"]["required"]) == {
        "symbol", "fires", "open_plan", "timeline"
    }


def test_stock_screen_contains_approved_sections_and_sticky_actions() -> None:
    screen = (ANDROID / "StockScreen.kt").read_text(encoding="utf-8")
    for text in (
        "Live chart", "EMA13", "EMA20", "EMA200", "Trade plan", "Why it fired",
        "All fires on this stock", "Snooze", "Taken", "Open order",
    ):
        assert text in screen
    assert "bottomBar" in screen
    assert "minHeight = 44.dp" in screen
    assert "detectTransformGestures" in screen
    assert "detectTapGestures" in screen
    assert "PhoneSnoozeStore" in screen
    assert "NotificationActionRequest" in screen


def test_open_order_is_clipboard_and_launch_intent_only() -> None:
    screen = (ANDROID / "StockScreen.kt").read_text(encoding="utf-8")
    view_model = (ANDROID / "StockViewModel.kt").read_text(encoding="utf-8")
    order_section = screen[screen.index("onOpenOrder = {"):screen.index("onOpenOrder = {") + 650]
    assert "clipboard.setText" in order_section
    assert "openShoonyaIfInstalled" in order_section
    assert "requestWrite" not in order_section
    assert "confirm(" not in order_section
    assert "never places an order" in view_model


def test_stock_logic_is_plain_kotlin_and_has_jvm_tests() -> None:
    geometry = (ANDROID / "StockChartGeometry.kt").read_text(encoding="utf-8")
    reducer = (ANDROID / "StockViewModel.kt").read_text(encoding="utf-8")
    tests = ROOT / "android/app/src/test/java/com/jaitralabs/stockgplm"
    assert "object StockChartGeometry" in geometry
    assert "class StockViewModel" in reducer
    assert (tests / "StockChartGeometryTest.kt").is_file()
    assert (tests / "StockViewModelTest.kt").is_file()


def test_repository_is_cache_first_for_every_stock_read() -> None:
    repository = (ANDROID / "StockRepository.kt").read_text(encoding="utf-8")
    api = (ANDROID / "StockApi.kt").read_text(encoding="utf-8")
    assert '"bars|$normalized|$timeframe"' in repository
    assert '"fires|$normalized"' in repository
    assert '"why|$normalized|$timeframe|$strategy|' in repository
    assert "service.bars(symbol, timeframe).payload()" in api
    assert "service.fires(symbol).payload()" in api
    assert "service.why(symbol, timeframe, strategy, bar).payload()" in api

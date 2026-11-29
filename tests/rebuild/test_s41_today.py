import json
from pathlib import Path


ROOT = Path(__file__).parents[2]
ANDROID = ROOT / "android" / "app" / "src"
SCREEN = ANDROID / "main" / "java" / "com" / "jaitralabs" / "stockgplm" / "TodayScreen.kt"
REDUCER = ANDROID / "main" / "java" / "com" / "jaitralabs" / "stockgplm" / "TodayViewModel.kt"
FIXTURE = ANDROID / "test" / "resources" / "today.json"


def test_fixture_matches_today_api_shape():
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert {
        "date",
        "readiness",
        "watchlists",
        "indices",
        "breadth",
        "sectors",
        "signals",
        "decisions",
        "numbers",
    } <= data.keys()
    assert {"status", "state", "message"} <= data["readiness"].keys()
    assert all({"symbol", "direction", "strategy", "timeframe", "bar_time"} <= row.keys()
               for row in data["signals"])


def test_today_composable_contains_every_phone_section_and_repository_boundary():
    source = SCREEN.read_text(encoding="utf-8")
    for section in (
        "ReadinessPill",
        "Choose watchlist",
        "NIFTY 50",
        "BANK NIFTY",
        "Sparkline",
        "SectorChips",
        "Decisions waiting",
        "SignalFilterRow",
        "Open signals",
        "Closed signals",
        "Reset filters",
        "pull-to-refresh",
        "offlineLabel",
        "onOpenStock",
    ):
        assert section in source
    assert "StockRepository" in source
    assert "StockApi" not in source
    assert source.count("private fun SignalFilterRow") == 1
    assert "LazyRow" in source


def test_reducer_is_plain_kotlin_and_covers_today_rules():
    source = REDUCER.read_text(encoding="utf-8")
    assert "androidx.compose" not in source
    for contract in (
        "openSignals",
        "closedSignals",
        "showLong",
        "showShort",
        "DEFAULT_TIMEFRAMES",
        "earlierFiresLine",
        "shadow",
        "readinessTone",
        "offlineLabel",
    ):
        assert contract in source


def test_all_explicit_interactive_touch_targets_are_at_least_44dp():
    source = SCREEN.read_text(encoding="utf-8")
    assert "44.dp" in source
    assert source.count("minHeight = 44.dp") >= 8
    assert "minHeight = 40.dp" not in source
    assert "minHeight = 36.dp" not in source

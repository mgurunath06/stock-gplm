from __future__ import annotations

import csv
import io
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from stock_gplm.app.universe import LiveUniverse, UniverseError


NOW = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)


def _fixture_csv(folder: Path, symbols: tuple[str, ...] = ("AAA", "BBB", "CCC")) -> Path:
    folder.mkdir(parents=True)
    path = folder / "ind_nifty200list.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["Company Name", "Symbol", "Series"])
        writer.writeheader()
        for symbol in symbols:
            writer.writerow({"Company Name": symbol, "Symbol": symbol, "Series": "EQ"})
    return path


def _universe(tmp_path: Path) -> LiveUniverse:
    constituents = tmp_path / "constituents"
    _fixture_csv(constituents)
    return LiveUniverse(tmp_path / "home", constituents=constituents, now=lambda: NOW)


def test_empty_configuration_uses_fixture_and_formats_watchlist(tmp_path: Path) -> None:
    universe = _universe(tmp_path)
    assert universe.effective_universe(date(2026, 11, 29)) == ["AAA", "BBB", "CCC"]
    output = io.StringIO()
    universe.write_oracle_watchlist_content(output, "2026-11-29")
    assert output.getvalue() == "AAA\nBBB\nCCC\n"


def test_preview_does_not_apply_and_apply_starts_next_session(tmp_path: Path) -> None:
    universe = _universe(tmp_path)
    preview = universe.preview(["DDD"], ["BBB"], actor="owner", reason="reviewed change")
    assert preview.added == ("DDD",)
    assert preview.removed == ("BBB",)
    assert preview.resulting == ("AAA", "CCC", "DDD")
    assert preview.unknown == ("DDD",)
    assert universe.effective_universe("2026-11-29") == ["AAA", "BBB", "CCC"]
    universe.apply(preview.preview_id)
    assert universe.effective_universe("2026-11-29") == ["AAA", "BBB", "CCC"]
    assert universe.effective_universe("2026-11-30") == ["AAA", "CCC", "DDD"]
    assert '"actor": "owner"' in (tmp_path / "home/universe/overrides.json").read_text(encoding="utf-8")


def test_strategy_scope_narrows_and_reports_out_of_universe(tmp_path: Path) -> None:
    universe = _universe(tmp_path)
    assert universe.strategy_symbols({"groups": ["NIFTY200"]}, "2026-11-29") == (
        ["AAA", "BBB", "CCC"],
        [],
    )
    assert universe.strategy_symbols({"symbols": ["BBB", "OUTSIDE"]}, "2026-11-29") == (
        ["BBB"],
        ["OUTSIDE"],
    )


def test_missing_primary_uses_latest_saved_copy_and_reports_source(tmp_path: Path) -> None:
    home = tmp_path / "home"
    older = home / "universe/sources/2026-11-20"
    latest = home / "universe/sources/2026-11-28"
    _fixture_csv(older, ("OLD",))
    latest_csv = _fixture_csv(latest, ("NEW", "LATEST"))
    universe = LiveUniverse(home, constituents=tmp_path / "missing", now=lambda: NOW)
    assert universe.effective_universe("2026-11-29") == ["NEW", "LATEST"]
    assert universe.source().path == str(latest_csv)
    assert universe.source().date == "2026-11-28"
    assert universe.source().saved_copy is True


def test_missing_csv_and_saved_copy_is_a_clear_error(tmp_path: Path) -> None:
    universe = LiveUniverse(tmp_path / "home", constituents=tmp_path / "missing", now=lambda: NOW)
    with pytest.raises(UniverseError, match="no saved copy exists"):
        universe.effective_universe("2026-11-29")

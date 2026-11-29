from __future__ import annotations

import json
from pathlib import Path

import pytest

from stock_gplm.app import strategy_library
from stock_gplm.app.live_lab import load_strats
from stock_gplm.app.strategy_library import StrategyConfigError, StrategyLibrary


def _write_strategy(root: Path, sid: str, *, name: str | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{sid}.json"
    path.write_text(json.dumps({
        "id": sid,
        "name": name or sid,
        "origin": "USER_DEFINED",
        "entry": "close > open",
        "exit": {"max_hold_bars": 10},
        "applicability": {"symbols": "*", "timeframes": ["1d"]},
    }), encoding="utf-8")
    return path


def _promote_active(library: StrategyLibrary, sid: str) -> None:
    for state in ("Backtested", "Shadow", "Active"):
        library.transition(sid, state, effective_from_bar="2026-11-27T15:30:00+05:30",
                           actor="owner", reason=f"promote to {state}")


def test_state_machine_refuses_illegal_transition_and_records_audit_fields(tmp_path: Path) -> None:
    root = tmp_path / "library"
    writable = tmp_path / "writable"
    _write_strategy(root, "alpha")
    library = StrategyLibrary([root], writable)

    with pytest.raises(StrategyConfigError, match="Draft -> Active"):
        library.transition("alpha", "Active", effective_from_bar="bar-1", actor="owner", reason="skip gates")

    record = library.transition("alpha", "Backtested", effective_from_bar="bar-1",
                                actor="recommender", reason="small chronological test passed")
    assert record.version == 1
    assert record.effective_from_bar == "bar-1"
    assert record.actor == "recommender"
    assert record.reason == "small chronological test passed"
    assert library.load(record=False).strategies["alpha"].state == "Backtested"

    saved = json.loads((writable / "state.json").read_text(encoding="utf-8"))
    assert saved["strategies"]["alpha"]["transitions"] == [record.as_dict()]


def test_definition_edit_returns_strategy_to_draft(tmp_path: Path) -> None:
    root = tmp_path / "library"
    writable = tmp_path / "writable"
    _write_strategy(root, "alpha")
    library = StrategyLibrary([root], writable)
    _promote_active(library, "alpha")

    path = library.copy_for_edit("alpha", {"name": "edited alpha"})
    # S31: the edit is a new Draft version; the running (Active) version keeps running until v2 is promoted
    versions = {v.version: v.state for v in library.versions_of("alpha")}
    running = library.load(record=False).strategies["alpha"]

    assert path.is_file()
    assert versions == {1: "Active", 2: "Draft"}
    assert (running.version, running.state) == (1, "Active")


def test_live_loads_each_active_id_once_and_never_reads_parked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    library_root = tmp_path / "library"
    override_root = tmp_path / "override"
    parked_root = tmp_path / "parked"
    writable = tmp_path / "writable"
    _write_strategy(library_root, "active-one", name="default")
    _write_strategy(override_root, "active-one", name="override")
    _write_strategy(library_root, "draft-one")
    _write_strategy(parked_root, "parked-one")

    state_library = StrategyLibrary([library_root, override_root, parked_root], writable)
    _promote_active(state_library, "active-one")
    _promote_active(state_library, "parked-one")

    original_iter_files = strategy_library._iter_files

    def guarded_iter_files(root: Path):
        if root.resolve() == parked_root.resolve():
            raise AssertionError("parked strategy directory was read")
        return original_iter_files(root)

    monkeypatch.setattr(strategy_library, "_iter_files", guarded_iter_files)
    loaded, inventory = load_strats([library_root, override_root, parked_root], writable)

    assert [item["id"] for item in loaded] == ["active-one"]
    assert loaded[0]["name"] == "override"
    assert set(inventory.strategies) == {"active-one", "draft-one"}


def test_live_reads_active_state_from_configured_strategy_home(tmp_path: Path) -> None:
    library_root = tmp_path / "library"
    strategy_home = tmp_path / "app-home" / "strategy-library"
    other_home = tmp_path / "other-home"
    _write_strategy(library_root, "active-one")
    _promote_active(StrategyLibrary([library_root], strategy_home), "active-one")

    loaded, _ = load_strats([library_root], strategy_home)
    loaded_from_other_home, _ = load_strats([library_root], other_home)

    assert [item["id"] for item in loaded] == ["active-one"]
    assert loaded_from_other_home == []
    assert not (other_home / "state.json").exists()

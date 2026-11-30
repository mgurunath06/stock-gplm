from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import json

import pytest

from stock_gplm.app.eventlog import EventLog
from stock_gplm.app.gate_stats import CampaignLedger
from stock_gplm.app.nightly import collect_recorded_evidence, evaluate_recorded_evidence, run_nightly


DAY = "2026-11-30"


def _strategy(strategy_id: str, state: str = "Shadow") -> dict:
    return {"id": strategy_id, "version": 1, "sha": f"sha-{strategy_id}", "state": state,
            "enabled": True, "parameters": {"period": {"default": 13}}}


def _evidence(*, observations: list[dict] | None = None) -> dict:
    return {
        "last_gate_at": "2026-11-20T00:00:00+00:00",
        "test_window": {"development_end": "2026-08-13", "test_start": "2026-08-14",
                        "test_end": "2026-11-20"},
        "paper_inside_expected_range": True,
        "observations": observations or [],
    }


def _trade(day: int, value: float, *, replay_equal: bool = True) -> dict:
    stamp = f"2026-11-{day:02d}T10:00:00+00:00"
    return {"arrived_at": stamp, "exit_time": stamp, "r_multiple": value, "replay_equal": replay_equal}


def test_only_post_gate_evidence_is_used_and_frozen_inputs_are_unchanged(tmp_path):
    # The 100 pre-gate losses would reverse the decision if they leaked in.
    rows = [_trade(10, -10.0) for _ in range(100)] + [_trade(21 + index // 5, 1.0) for index in range(20)]
    strategy = _strategy("post-gate")
    evidence = {"post-gate:1": _evidence(observations=rows)}
    before_strategy, before_evidence = deepcopy(strategy), deepcopy(evidence)
    with EventLog(tmp_path / "events.sqlite3") as ledger:
        report = run_nightly(tmp_path, [strategy], evidence, ledger, run_date=DAY, trading_days={DAY})

    item = report["strategies"][0]
    assert item["evidence"]["post_gate_observation_count"] == 20
    assert item["evidence"]["average_net_r"] == 1.0
    assert item["proposed_state"] == "Active"
    assert strategy == before_strategy
    assert evidence == before_evidence
    assert item["frozen_test_window"]["test_end"] == "2026-11-20"
    assert item["frozen_parameters"] == {"period": {"default": 13}}


def test_proposals_do_not_change_library_state_and_rerun_is_idempotent(tmp_path):
    state_path = tmp_path / "strategy-library" / "state.json"
    state_path.parent.mkdir(parents=True)
    state_path.write_text('{"sentinel":"unchanged"}\n', encoding="utf-8")
    strategy = _strategy("proposal")
    evidence = {"proposal:1": _evidence(observations=[_trade(21 + index // 5, 0.5) for index in range(20)])}
    with EventLog(tmp_path / "events.sqlite3") as ledger:
        first = run_nightly(tmp_path, [strategy], evidence, ledger, run_date=DAY, trading_days={DAY})
        event_count = len([event for event in ledger.tail(0) if event.kind == "note"])
        second = run_nightly(tmp_path, [strategy], evidence, ledger, run_date=DAY, trading_days={DAY})
        assert len([event for event in ledger.tail(0) if event.kind == "note"]) == event_count == 1

    assert first == second
    assert state_path.read_text(encoding="utf-8") == '{"sentinel":"unchanged"}\n'
    assert json.loads((tmp_path / "reports" / "nightly" / f"{DAY}.json").read_text(encoding="utf-8")) == first
    assert "proposal v1: Shadow -> Active" in (tmp_path / "reports" / "nightly" / f"{DAY}.txt").read_text(encoding="utf-8")


def test_holiday_is_skipped_without_files_or_events(tmp_path):
    with EventLog(tmp_path / "events.sqlite3") as ledger:
        report = run_nightly(tmp_path, [_strategy("holiday")], {}, ledger, run_date="2026-11-24",
                             trading_days={DAY})
        assert ledger.tail(0) == []
    assert report["status"] == "skipped"
    assert not (tmp_path / "reports" / "nightly" / "2026-11-24.json").exists()


def test_resume_after_interruption_uses_per_strategy_checkpoint(tmp_path):
    calls: list[str] = []
    fail = True

    def evaluator(strategy, evidence, after, through):
        nonlocal fail
        calls.append(strategy["strategy_id"])
        if strategy["strategy_id"] == "second" and fail:
            fail = False
            raise RuntimeError("interrupted")
        return evaluate_recorded_evidence(strategy, evidence, after, through)

    strategies = [_strategy("first", "Active"), _strategy("second", "Active")]
    evidence = {f"{row['id']}:1": _evidence(observations=[_trade(21, 1.0)]) for row in strategies}
    with EventLog(tmp_path / "events.sqlite3") as ledger:
        with pytest.raises(RuntimeError, match="interrupted"):
            run_nightly(tmp_path, strategies, evidence, ledger, run_date=DAY, trading_days={DAY}, evaluator=evaluator)
        assert len(list((tmp_path / "nightly" / "checkpoints" / DAY).glob("*.json"))) == 1
        report = run_nightly(tmp_path, strategies, evidence, ledger, run_date=DAY,
                             trading_days={DAY}, evaluator=evaluator)

    assert report["status"] == "complete"
    assert calls == ["first", "second", "second"]


def test_dry_run_writes_nothing(tmp_path):
    report = run_nightly(tmp_path, [_strategy("dry", "Paused")], {"dry:1": _evidence()}, None,
                         run_date=DAY, trading_days={DAY}, dry_run=True)
    assert report["dry_run"] is True
    assert list(tmp_path.iterdir()) == []


def test_campaign_ledger_and_paper_outcomes_feed_nightly_evidence(tmp_path):
    ledger = CampaignLedger(tmp_path)
    row = {
        "strategy_id": "joined", "version": 1, "sha": "sha-joined", "scope": "ABC",
        "timeframe": "5m", "windows": {"development_end": "2026-08-13", "test_start": "2026-08-14",
                                             "test_end": "2026-11-20"},
        "p_value": 0.001, "metrics": {"economic_gate": {"passed": True}},
        "run_id": "gate-fixture", "tested_at": "2026-11-20T00:00:00+00:00",
    }
    assert ledger.append(row)
    with EventLog(tmp_path / "events.sqlite3") as events:
        events.append_outcome("joined-outcome", {
            "strategy_id": "joined", "strategy_version": "1", "r_multiple": 1.25,
            "exit_time": "2026-11-21T10:00:00+00:00",
        })
        evidence = collect_recorded_evidence(tmp_path, events)["joined:1"]

    assert evidence["last_gate_at"] == "2026-11-20T00:00:00+00:00"
    assert evidence["economic_verdict"] is True
    assert len(evidence["observations"]) == 1

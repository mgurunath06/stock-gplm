"""After-close, proposal-only strategy lifecycle evaluation.

The nightly job is intentionally separated from :meth:`StrategyLibrary.transition`.
It records evidence and recommendations, but an owner-confirmed API request is
still the only way to change lifecycle state.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from datetime import date, datetime, time, timezone
import json
import math
import os
from pathlib import Path
from typing import Any

from .eventlog import EventLog
from .gate_stats import CampaignLedger, ledger_identity
from .recommend import recommend
from .strategy_library import StrategyDef, StrategyLibrary
from .trading_calendar import OUT as DEFAULT_CALENDAR, load as load_trading_calendar


ENABLED_STATES = frozenset({"Backtested", "Shadow", "Active", "Paused"})
PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_HOME = PROJECT_ROOT / "var"
DEFAULT_LIBRARY_ROOT = PROJECT_ROOT / "config" / "strategies" / "library"
EvidenceEvaluator = Callable[[Mapping[str, Any], Mapping[str, Any], datetime, date], Mapping[str, Any]]


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _as_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime.combine(value, time.min)
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _number(row: Mapping[str, Any]) -> float | None:
    for field in ("r_multiple", "net_r", "net_r_multiple"):
        value = row.get(field)
        if value is not None:
            number = float(value)
            return number if math.isfinite(number) else None
    return None


def evaluate_recorded_evidence(
    strategy: Mapping[str, Any], evidence: Mapping[str, Any], after: datetime, through: date
) -> Mapping[str, Any]:
    """Summarise only observations that arrived strictly after the last gate."""

    end = datetime.combine(through, time.max, timezone.utc)
    observations: list[Mapping[str, Any]] = []
    for raw in evidence.get("observations", ()):
        if not isinstance(raw, Mapping):
            continue
        arrived = raw.get("arrived_at", raw.get("timestamp", raw.get("exit_time", raw.get("date"))))
        if arrived is None:
            continue
        stamp = _as_datetime(arrived)
        if after < stamp <= end:
            observations.append(raw)

    values = [number for row in observations if (number := _number(row)) is not None]
    gains = sum(value for value in values if value > 0)
    losses = -sum(value for value in values if value < 0)
    profit_factor = gains / losses if losses else (math.inf if gains else 0.0)
    sessions = {
        _as_datetime(row.get("exit_time", row.get("timestamp", row.get("arrived_at")))).date().isoformat()
        for row in observations
        if row.get("exit_time", row.get("timestamp", row.get("arrived_at"))) is not None
    }
    parity = bool(observations) and all(bool(row.get("replay_equal", True)) for row in observations)
    inside = evidence.get("paper_inside_expected_range")
    if inside is None and values:
        lower = evidence.get("expected_lower_average_net_r")
        inside = lower is None or sum(values) / len(values) >= float(lower)

    result = {
        "strategy_id": strategy["strategy_id"],
        "version": int(strategy["version"]),
        "state": strategy["state"],
        "last_gate_at": after.isoformat(),
        "evaluated_through": through.isoformat(),
        "paper_trades": len(values),
        "paper_sessions": len(sessions),
        "trade_count": len(values),
        "average_net_r": (sum(values) / len(values)) if values else None,
        "profit_factor": None if math.isinf(profit_factor) else profit_factor,
        "profit_factor_infinite": math.isinf(profit_factor),
        "daily_replay_equal": parity,
        "paper_inside_expected_range": inside,
        "post_gate_observation_count": len(observations),
    }
    # These are frozen last-gate facts, not a re-test or parameter choice.
    for field in ("gate_complete", "bh_verdict", "economic_verdict", "drift_state", "alerts_muted"):
        if field in evidence:
            result[field] = evidence[field]
    return result


def _strategy_row(value: StrategyDef | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(value, StrategyDef):
        return {
            "strategy_id": value.id,
            "version": value.version,
            "sha": value.sha256,
            "state": value.state,
            "enabled": value.enabled,
            "parameters": deepcopy(value.doc.get("params", {})),
        }
    row = deepcopy(dict(value))
    row["strategy_id"] = str(row.get("strategy_id", row.get("id", "")))
    row["version"] = int(row.get("version", 1))
    row["state"] = str(row.get("state", "Draft"))
    row["enabled"] = bool(row.get("enabled", True))
    return row


def _evidence_for(evidence: Mapping[str, Any], strategy_id: str, version: int) -> dict[str, Any]:
    for key in (f"{strategy_id}:{version}", strategy_id):
        value = evidence.get(key)
        if isinstance(value, Mapping):
            return deepcopy(dict(value))
    return {}


def _last_gate(evidence: Mapping[str, Any]) -> datetime:
    value = evidence.get("last_gate_at", evidence.get("gate_run_at", evidence.get("tested_at")))
    if value is None:
        # Missing gate provenance fails closed: no dated observation can qualify.
        return datetime.max.replace(tzinfo=timezone.utc)
    return _as_datetime(value)


def _checkpoint_name(strategy_id: str, version: int) -> str:
    safe = "".join(character if character.isalnum() or character in "-_." else "_" for character in strategy_id)
    return f"{safe}-v{version}.json"


def _summary(report: Mapping[str, Any]) -> str:
    if report.get("status") == "skipped":
        return f"Nightly {report['date']}: skipped ({report['reason']}).\n"
    lines = [
        f"Nightly {report['date']}: {len(report.get('strategies', []))} strategies evaluated; "
        f"{len(report.get('changes', []))} proposed changes."
    ]
    for change in report.get("changes", []):
        lines.append(
            f"- {change['strategy_id']} v{change['version']}: "
            f"{change['current_state']} -> {change['proposed_state']} ({'; '.join(change['reasons'])})"
        )
    return "\n".join(lines) + "\n"


def run_nightly(
    app_home: str | Path,
    strategies: Iterable[StrategyDef | Mapping[str, Any]],
    evidence: Mapping[str, Any],
    event_log: EventLog | None,
    *,
    run_date: date | str | None = None,
    dry_run: bool = False,
    trading_days: Sequence[str] | set[str] | None = None,
    evaluator: EvidenceEvaluator = evaluate_recorded_evidence,
) -> dict[str, Any]:
    """Evaluate enabled lifecycle candidates and write proposal-only reports."""

    day = date.fromisoformat(run_date) if isinstance(run_date, str) else (run_date or date.today())
    sessions = set(trading_days) if trading_days is not None else set(load_trading_calendar(DEFAULT_CALENDAR))
    report_dir = Path(app_home) / "reports" / "nightly"
    report_path = report_dir / f"{day.isoformat()}.json"
    text_path = report_dir / f"{day.isoformat()}.txt"
    if not dry_run and report_path.is_file():
        return json.loads(report_path.read_text(encoding="utf-8"))
    if day.isoformat() not in sessions:
        return {"date": day.isoformat(), "status": "skipped", "reason": "NSE non-trading day",
                "strategies": [], "changes": []}

    eligible = [
        _strategy_row(value) for value in strategies
        if (row := _strategy_row(value))["enabled"] and row["state"] in ENABLED_STATES
    ]
    eligible.sort(key=lambda row: (row["strategy_id"], row["version"]))
    checkpoint_dir = Path(app_home) / "nightly" / "checkpoints" / day.isoformat()
    results: list[dict[str, Any]] = []
    for strategy in eligible:
        checkpoint = checkpoint_dir / _checkpoint_name(strategy["strategy_id"], strategy["version"])
        if not dry_run and checkpoint.is_file():
            results.append(json.loads(checkpoint.read_text(encoding="utf-8")))
            continue
        source = _evidence_for(evidence, strategy["strategy_id"], strategy["version"])
        last_gate = _last_gate(source)
        evaluated = dict(evaluator(deepcopy(strategy), deepcopy(source), last_gate, day))
        evaluated.setdefault("strategy_id", strategy["strategy_id"])
        evaluated.setdefault("version", strategy["version"])
        evaluated.setdefault("state", strategy["state"])
        badge = recommend(evaluated)
        proposed_state = badge.target_state or strategy["state"]
        result = {
            "strategy_id": strategy["strategy_id"],
            "version": strategy["version"],
            "sha": strategy.get("sha"),
            "current_state": strategy["state"],
            "proposed_state": proposed_state,
            "badge": badge.badge,
            "reasons": list(badge.reasons),
            "last_gate_at": None if last_gate == datetime.max.replace(tzinfo=timezone.utc) else last_gate.isoformat(),
            "frozen_test_window": deepcopy(source.get("test_window", source.get("windows"))),
            "frozen_parameters": deepcopy(strategy.get("parameters", strategy.get("params"))),
            "evidence": evaluated,
        }
        results.append(result)
        if not dry_run:
            _atomic_write(checkpoint, _canonical(result) + "\n")

    changes = [row for row in results if row["proposed_state"] != row["current_state"]]
    report = {"date": day.isoformat(), "status": "complete", "dry_run": dry_run,
              "strategies": results, "changes": changes}
    if dry_run:
        return report

    if event_log is None:
        raise ValueError("event_log is required unless dry_run=True")
    for change in changes:
        key = (f"nightly-proposal|{day.isoformat()}|{change['strategy_id']}|"
               f"{change['version']}|{change['proposed_state']}")
        event_log.append_note(key, {"record_type": "nightly_proposal", "date": day.isoformat(),
                                    **{field: change[field] for field in (
                                        "strategy_id", "version", "current_state", "proposed_state",
                                        "badge", "reasons")}})
    _atomic_write(text_path, _summary(report))
    _atomic_write(report_path, json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return report


def collect_recorded_evidence(home: str | Path, event_log: EventLog | None = None) -> dict[str, Any]:
    """Join frozen campaign verdicts with paper outcomes already in the ledger."""

    ledger = CampaignLedger(home)
    rows = ledger.rows()
    verdicts = ledger.verdicts()
    grouped: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault((str(row.get("strategy_id", "")), int(row.get("version", 1))), []).append(row)
    evidence: dict[str, Any] = {}
    for (strategy_id, version), family in grouped.items():
        newest_end = max(str((row.get("windows") or {}).get("test_end", "")) for row in family)
        newest = [row for row in family if str((row.get("windows") or {}).get("test_end", "")) == newest_end]
        tested = [str(row.get("tested_at")) for row in newest if row.get("tested_at")]
        evidence[f"{strategy_id}:{version}"] = {
            "last_gate_at": max(tested) if tested else f"{newest_end}T00:00:00+00:00",
            "test_window": deepcopy((newest[0].get("windows") or {})),
            "gate_complete": bool(newest),
            "bh_verdict": bool(newest) and all(bool(verdicts.get(ledger_identity(row), False)) for row in newest),
            "economic_verdict": bool(newest) and all(
                bool(((row.get("metrics") or {}).get("economic_gate") or {}).get("passed", False))
                for row in newest
            ),
            "observations": [],
        }

    if event_log is not None:
        for event in event_log.tail(0):
            if event.kind != "outcome":
                continue
            payload = event.payload.get("payload")
            if not isinstance(payload, Mapping):
                continue
            strategy_id = str(payload.get("strategy_id", ""))
            version = int(payload.get("strategy_version", 1))
            row = evidence.setdefault(f"{strategy_id}:{version}", {"observations": []})
            observation = dict(payload)
            observation["arrived_at"] = event.created_at
            row.setdefault("observations", []).append(observation)
    return evidence


def _load_cli_evidence(home: Path, event_log: EventLog | None) -> dict[str, Any]:
    recorded = collect_recorded_evidence(home, event_log)
    path = home / "nightly" / "evidence.json"
    if not path.is_file():
        return recorded
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, Mapping):
        raise ValueError(f"nightly evidence must be a JSON object: {path}")
    for key, overlay in value.items():
        if not isinstance(overlay, Mapping):
            raise ValueError(f"nightly evidence row must be a JSON object: {key}")
        base = recorded.setdefault(str(key), {})
        observations = list(base.get("observations", ())) + list(overlay.get("observations", ()))
        base.update(dict(overlay))
        base["observations"] = observations
    return recorded


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--date", dest="run_date")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    home = Path(os.environ.get("STOCK_GPLM_HOME", DEFAULT_HOME))
    library = StrategyLibrary([DEFAULT_LIBRARY_ROOT], home / "strategy-library")
    strategies = library.load(record=False).strategies.values()
    event_path = home / "eventlog.sqlite3"
    event_log = EventLog(event_path) if event_path.exists() or not args.dry_run else None
    try:
        evidence = _load_cli_evidence(home, event_log)
        report = run_nightly(home, strategies, evidence, event_log, run_date=args.run_date, dry_run=args.dry_run)
        print(_summary(report), end="")
        return 0
    finally:
        if event_log is not None:
            event_log.close()


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["ENABLED_STATES", "collect_recorded_evidence", "evaluate_recorded_evidence", "main", "run_nightly"]

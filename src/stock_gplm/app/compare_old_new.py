"""Compare old Live Lab alerts with new-engine signal events during burn-in."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path
from typing import Any

from .eventlog import Event, EventLog


LEVEL_FIELDS = ("entry", "stop", "target")


@dataclass(frozen=True, slots=True)
class ComparisonSignal:
    strategy: str
    symbol: str
    timeframe: str
    bar: str
    entry: float | None
    stop: float | None
    target: float | None
    strategy_state: str | None = None
    catch_up: bool = False

    @property
    def key(self) -> tuple[str, str, str, str]:
        return self.strategy, self.symbol, self.timeframe, self.bar


def normalize_old_record(record: Mapping[str, Any]) -> ComparisonSignal | None:
    """Normalize one old Lab ``ALERT`` JSONL record; ignore unrelated records."""

    if str(record.get("kind", "")).upper() != "ALERT":
        return None
    try:
        return ComparisonSignal(
            strategy=str(record["strategy"]),
            symbol=str(record["symbol"]),
            timeframe=str(record.get("tf", record.get("timeframe"))),
            bar=str(record.get("bar", record.get("bar_time"))),
            entry=_number(record.get("entry")),
            stop=_number(record.get("stop")),
            target=_number(record.get("target")),
            strategy_state=_optional_text(record.get("strategy_state")),
            catch_up=bool(record.get("catch_up", False)),
        )
    except (KeyError, TypeError, ValueError):
        return None


def normalize_new_event(event: Event | Mapping[str, Any]) -> ComparisonSignal | None:
    """Normalize one event-log ``signal`` event."""

    if isinstance(event, Event):
        if event.kind != "signal":
            return None
        record: Mapping[str, Any] = event.payload
    else:
        if "kind" in event:
            if event.get("kind") != "signal":
                return None
            candidate = event.get("payload")
            if not isinstance(candidate, Mapping):
                return None
            record = candidate
        else:
            record = event
    details = record.get("payload")
    if not isinstance(details, Mapping):
        details = {}
    try:
        return ComparisonSignal(
            strategy=str(record["strategy"]),
            symbol=str(record["symbol"]),
            timeframe=str(record["timeframe"]),
            bar=str(record["bar_time"]),
            entry=_number(details.get("entry")),
            stop=_number(details.get("stop")),
            target=_number(details.get("target")),
            strategy_state=_optional_text(details.get("strategy_state")),
            catch_up=bool(details.get("catch_up", False)),
        )
    except (KeyError, TypeError, ValueError):
        return None


def compare_signals(
    old_signals: Iterable[ComparisonSignal],
    new_signals: Iterable[ComparisonSignal],
    *,
    start: str,
    end: str,
) -> dict[str, Any]:
    """Return a deterministic, JSON-ready comparison report."""

    old = {row.key: row for row in old_signals if start <= _day(row.bar) <= end}
    new = {row.key: row for row in new_signals if start <= _day(row.bar) <= end}
    rows: list[dict[str, Any]] = []
    exact = different = only_old = only_new = explained = 0
    for key in sorted(set(old) | set(new)):
        left, right = old.get(key), new.get(key)
        differences: dict[str, dict[str, float | None]] = {}
        explanation: str | None = None
        if left is not None and right is not None:
            for field in LEVEL_FIELDS:
                old_value, new_value = getattr(left, field), getattr(right, field)
                if old_value != new_value:
                    differences[field] = {"old": old_value, "new": new_value}
            status = "in_both_different" if differences else "in_both_equal"
            different += bool(differences)
            exact += not differences
        elif left is not None:
            status = "only_old"
            only_old += 1
            explanation = _expected_difference(left, "old")
        else:
            assert right is not None
            status = "only_new"
            only_new += 1
            explanation = _expected_difference(right, "new")
        if explanation:
            explained += 1
        rows.append({
            "strategy": key[0], "symbol": key[1], "timeframe": key[2], "bar": key[3],
            "status": status, "old": _levels(left), "new": _levels(right),
            "differences": differences, "explained": explanation,
        })

    actionable_total = exact + different + only_old + only_new - explained
    summary = {
        "total": len(rows), "in_both": exact + different, "exact_matches": exact,
        "field_differences": different, "only_old": only_old, "only_new": only_new,
        "explained": explained,
        "unexplained_mismatches": different + only_old + only_new - explained,
        "match_percent": round(100.0 * exact / actionable_total, 2) if actionable_total else 100.0,
    }
    return {
        "contract": "stock-gplm.old-new-comparison.v1",
        "range": {"start": start, "end": end},
        "summary": summary,
        "rows": rows,
    }


def load_old_signals(root: Path, start: str, end: str) -> list[ComparisonSignal]:
    result: list[ComparisonSignal] = []
    for day in _days(start, end):
        folder = root / day
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("events*.jsonl")):
            with path.open("r", encoding="utf-8") as source:
                for line in source:
                    try:
                        raw = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(raw, Mapping) and (item := normalize_old_record(raw)) is not None:
                        result.append(item)
    return result


def load_new_signals(path: Path) -> list[ComparisonSignal]:
    if not path.is_file():
        raise FileNotFoundError(f"new-engine event log does not exist: {path}")
    with EventLog(path) as log:
        return [item for event in log.tail(0) if (item := normalize_new_event(event)) is not None]


def write_report(report: Mapping[str, Any], output_dir: Path, stem: str) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path, text_path = output_dir / f"{stem}.json", output_dir / f"{stem}.txt"
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    summary = report["summary"]
    text = (
        f"Old/new burn-in comparison: {report['range']['start']} to {report['range']['end']}\n"
        f"Exact {summary['exact_matches']}; field differences {summary['field_differences']}; "
        f"only old {summary['only_old']}; only new {summary['only_new']}\n"
        f"Explained {summary['explained']}; unexplained mismatches {summary['unexplained_mismatches']}; "
        f"match {summary['match_percent']:.2f}%\n"
    )
    text_path.write_text(text, encoding="utf-8")
    return json_path, text_path


def run_comparison(
    *, old_root: Path, new_log: Path, output_dir: Path, start: str, end: str,
) -> tuple[dict[str, Any], Path, Path]:
    report = compare_signals(load_old_signals(old_root, start, end), load_new_signals(new_log),
                             start=start, end=end)
    stem = start if start == end else f"{start}_{end}"
    json_path, text_path = write_report(report, output_dir, stem)
    return report, json_path, text_path


def rollback_command(*, script: Path, forward: bool, dry_run: bool) -> list[str]:
    command = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
    if forward:
        command.append("-Forward")
    if dry_run:
        command.append("-DryRun")
    return command


def _expected_difference(signal: ComparisonSignal, side: str) -> str | None:
    if side == "old" and signal.strategy_state not in {None, "Shadow", "Active"}:
        return f"old strategy state {signal.strategy_state} is not Shadow/Active in the new store"
    if signal.catch_up:
        return f"{side} catch-up row"
    return None


def _levels(signal: ComparisonSignal | None) -> dict[str, float | None] | None:
    return None if signal is None else {field: getattr(signal, field) for field in LEVEL_FIELDS}


def _number(value: Any) -> float | None:
    if value is None:
        return None
    return float(value)


def _optional_text(value: Any) -> str | None:
    return None if value is None else str(value)


def _day(value: str) -> str:
    return value[:10]


def _days(start: str, end: str) -> list[str]:
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if last < first:
        raise ValueError("end date must not precede start date")
    return [date.fromordinal(day).isoformat() for day in range(first.toordinal(), last.toordinal() + 1)]


__all__ = [
    "ComparisonSignal", "compare_signals", "load_new_signals", "load_old_signals",
    "normalize_new_event", "normalize_old_record", "rollback_command", "run_comparison", "write_report",
]

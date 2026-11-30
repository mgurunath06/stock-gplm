"""Read-only daily burn-in evidence report for rebuild Gate G5."""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, timedelta
import gzip
import json
import math
from pathlib import Path
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo


IST = ZoneInfo("Asia/Kolkata")
CONTRACT = "stock-gplm.burnin.v1"
MEASURED = (
    "feed_uptime",
    "freshness",
    "signal_correctness",
    "alert_latency",
    "minute_files",
    "ci",
)
OWNER_CHECKS = ("strategy_control", "mobile", "honest_labels", "your_strategy")
READINESS_STATES = (
    "SERVICE_UP",
    "AUTHENTICATED",
    "SUBSCRIBED",
    "FIRST_DATA_RECEIVED",
)


def _parse_datetime(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    return parsed.astimezone(IST)


def _day(value: Mapping[str, Any]) -> str | None:
    for name in ("date", "day", "session", "session_date", "trading_day"):
        raw = value.get(name)
        if raw:
            return str(raw)[:10]
    for name in (
        "minute_start", "bar_time", "signal_bar", "bar", "created_at", "received_at",
        "published_at", "updated_at", "time", "t",
    ):
        raw = value.get(name)
        if raw:
            return str(raw)[:10]
    return None


def _read_json(path: Path) -> Any:
    try:
        if path.name.endswith(".gz"):
            return json.loads(gzip.decompress(path.read_bytes()))
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, gzip.BadGzipFile):
        return None


def _as_rows(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [dict(row) for row in value if isinstance(row, Mapping)]
    if not isinstance(value, Mapping):
        return []
    for name in ("rows", "records", "events", "bars", "alerts", "days", "results", "runs"):
        nested = value.get(name)
        if isinstance(nested, list):
            return [dict(row) for row in nested if isinstance(row, Mapping)]
    return [dict(value)]


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as source:
            for line in source:
                if not line.strip():
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(value, Mapping):
                    rows.append(dict(value))
    except OSError:
        return []
    return rows


def _candidate_files(path: Path | None, day: str, kind: str) -> list[Path]:
    if path is None:
        return []
    path = Path(path)
    if path.is_file():
        return [path]
    candidates = [
        path / f"{day}.json",
        path / f"{day}.jsonl",
        path / day / f"{kind}.json",
        path / day / f"{kind}.jsonl",
    ]
    if kind == "readiness":
        candidates.insert(0, path / day / "readiness.json")
    if kind == "parity":
        candidates.insert(0, path / f"{day}.json")
    present = [candidate for candidate in candidates if candidate.is_file()]
    if present:
        return list(dict.fromkeys(present))
    if path.is_dir():
        return sorted(
            candidate for candidate in path.rglob("*")
            if candidate.is_file() and day in candidate.as_posix()
            and candidate.suffix in {".json", ".jsonl", ".gz"}
        )
    return []


def _records(path: Path | None, day: str, kind: str) -> list[dict[str, Any]]:
    if path is not None and Path(path).is_file() and Path(path).suffix.casefold() in {".db", ".sqlite", ".sqlite3"}:
        return _event_log_records(Path(path), day, kind)
    rows: list[dict[str, Any]] = []
    for candidate in _candidate_files(path, day, kind):
        values = _read_jsonl(candidate) if candidate.suffix == ".jsonl" else _as_rows(_read_json(candidate))
        for value in values:
            value_day = _day(value)
            if kind == "owner-checks" or value_day in {None, day}:
                rows.append(value)
    return rows


def _event_log_records(path: Path, day: str, kind: str) -> list[dict[str, Any]]:
    """Read the operational ledger through SQLite's immutable read-only URI."""

    try:
        connection = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro&immutable=1", uri=True)
        result = connection.execute(
            "SELECT seq, kind, created_at, payload FROM events "
            "WHERE substr(created_at, 1, 10) = ? ORDER BY seq", (day,),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        if "connection" in locals():
            connection.close()
    rows: list[dict[str, Any]] = []
    notes: dict[int, dict[str, Any]] = {}
    for seq, event_kind, created_at, raw_payload in result:
        try:
            payload = json.loads(raw_payload)
        except (TypeError, json.JSONDecodeError):
            continue
        row = {"seq": seq, "event_kind": event_kind, "created_at": created_at, "payload": payload}
        if kind == "bars" and event_kind in {"bar", "bar_correction"}:
            bar = payload.get("bar" if event_kind == "bar" else "after")
            if isinstance(bar, Mapping):
                rows.append({**dict(bar), "received_at": created_at, "event_kind": event_kind})
        elif kind == "alerts" and event_kind == "note":
            note = payload.get("payload")
            if isinstance(note, Mapping):
                flattened = {**dict(note), "created_at": created_at, "seq": seq,
                             "note_key": payload.get("key")}
                notes[int(seq)] = flattened
                if note.get("record_type") == "phone_push":
                    source = note.get("source_seq")
                    original = notes.get(int(source)) if isinstance(source, int) else None
                    rows.append({**(original or {}), **flattened, "published_at": created_at})
                else:
                    rows.append(flattened)
    return rows


def _condition(passed: bool, reason: str, **metrics: Any) -> dict[str, Any]:
    return {"status": "PASS" if passed else "FAIL", "reason": reason, "metrics": metrics}


def _feed_condition(readiness: Mapping[str, Any] | None) -> dict[str, Any]:
    if not readiness:
        return _condition(False, "no data")
    states = readiness.get("states")
    if not isinstance(states, Mapping):
        return _condition(False, "no data")
    failures: list[str] = []
    times: dict[str, str | None] = {}
    for name in READINESS_STATES:
        state = states.get(name)
        if not isinstance(state, Mapping):
            failures.append(f"{name} missing")
            times[name] = None
            continue
        green = _parse_datetime(state.get("green_at"))
        deadline = _parse_datetime(state.get("deadline"))
        times[name] = green.isoformat(timespec="seconds") if green else None
        if state.get("status") != "green" or green is None or deadline is None or green > deadline:
            failures.append(f"{name} not green by deadline")
    return _condition(not failures, "all four green by deadline" if not failures else "; ".join(failures),
                      green_at=times)


def _bar_close(row: Mapping[str, Any]) -> datetime | None:
    for name in ("signal_candle_close", "candle_close", "bar_close", "close_time"):
        parsed = _parse_datetime(row.get(name))
        if parsed is not None:
            return parsed
    start = None
    for name in ("minute_start", "signal_bar", "bar_time", "bar", "t"):
        start = _parse_datetime(row.get(name))
        if start is not None:
            break
    if start is None:
        return None
    raw_tf = str(row.get("timeframe", row.get("tf", "1m"))).casefold()
    try:
        minutes = int(raw_tf[:-1]) * (60 if raw_tf.endswith("h") else 1)
    except (TypeError, ValueError):
        return None
    return start + timedelta(minutes=minutes)


def _received_at(row: Mapping[str, Any]) -> datetime | None:
    for name in ("pc_received_at", "received_at", "event_created_at", "created_at", "retrieved_at"):
        parsed = _parse_datetime(row.get(name))
        if parsed is not None:
            return parsed
    return None


def _is_stale_alert(row: Mapping[str, Any]) -> bool:
    text = json.dumps(row, ensure_ascii=False).casefold()
    return "stale" in text and any(token in text for token in ("phone", "push", "published", "notification"))


def _freshness_condition(bars: Sequence[Mapping[str, Any]], alerts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    lags: list[float] = []
    recorded_stale_periods = 0
    for row in bars:
        try:
            stale_seconds = float(row.get("stale_seconds", row.get("duration_seconds", 0)) or 0)
        except (TypeError, ValueError):
            stale_seconds = 0
        event_text = str(row.get("event", row.get("event_kind", ""))).casefold()
        if stale_seconds > 120 or ("stale" in event_text and stale_seconds > 0):
            recorded_stale_periods += 1
        timeframe = str(row.get("timeframe", row.get("tf", "1m"))).casefold()
        if timeframe not in {"1m", "1", "minute"}:
            continue
        close, received = _bar_close(row), _received_at(row)
        if close is not None and received is not None:
            lags.append(max(0.0, (received - close).total_seconds()))
    if not lags:
        return _condition(False, "no data")
    within = sum(lag <= 20.0 for lag in lags)
    stale = sum(lag > 120.0 for lag in lags) + recorded_stale_periods
    stale_alerts = sum(_is_stale_alert(row) for row in alerts)
    passed = within == len(lags) and (stale == 0 or stale_alerts > 0)
    reason = "all completed bars reached the PC within 20 s"
    if within != len(lags):
        reason = f"{len(lags) - within} completed bar(s) exceeded 20 s"
    if stale and not stale_alerts:
        reason += "; stale period had no phone alert"
    return _condition(passed, reason, completed_bars=len(lags), within_20_seconds=within,
                      share_within_20_seconds=round(within / len(lags), 6), stale_over_120_seconds=stale,
                      stale_phone_alerts=stale_alerts, max_seconds=round(max(lags), 3))


def _parity_condition(parity: Mapping[str, Any] | None) -> dict[str, Any]:
    if not parity:
        return _condition(False, "no data")
    banner = parity.get("banner")
    counts = parity.get("counts")
    status = banner.get("status") if isinstance(banner, Mapping) else parity.get("status")
    mismatches = 0
    if isinstance(counts, Mapping):
        mismatches = sum(int(counts.get(name, 0) or 0) for name in ("live_only", "replay_only", "field_mismatch"))
    elif isinstance(parity.get("mismatches"), list):
        mismatches = len(parity["mismatches"])
    passed = str(status).casefold() in {"ok", "pass", "passed"} and mismatches == 0
    return _condition(passed, "live equals replay bar for bar" if passed else "live/replay mismatch",
                      mismatches=mismatches, banner=status)


def _published_at(row: Mapping[str, Any]) -> datetime | None:
    for name in ("published_at", "publish_time", "pushed_at", "sent_at", "queued_at", "created_at"):
        parsed = _parse_datetime(row.get(name))
        if parsed is not None:
            return parsed
    return None


def _pushed_alerts(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    explicit = []
    for row in rows:
        text = " ".join(str(row.get(name, "")) for name in ("record_type", "kind", "event_kind", "status")).casefold()
        if any(token in text for token in ("phone_push", "phone push", "published", "pushed")) or row.get("published_at"):
            explicit.append(row)
    return explicit or [row for row in rows if _published_at(row) is not None and _bar_close(row) is not None]


def _alert_condition(alerts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    latencies: list[float] = []
    for row in _pushed_alerts(alerts):
        close, published = _bar_close(row), _published_at(row)
        if close is not None and published is not None:
            latencies.append(max(0.0, (published - close).total_seconds()))
    if not latencies:
        return _condition(False, "no data")
    ordered = sorted(latencies)
    p95 = ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]
    passed = max(ordered) <= 60.0
    return _condition(passed, "all pushed alerts published within 60 s" if passed else "alert exceeded 60 s",
                      pushed_alerts=len(ordered), max_seconds=round(max(ordered), 3),
                      p95_seconds=round(p95, 3))


def _minute_condition(rows: Sequence[Mapping[str, Any]], bars: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    evidence = list(rows) or list(bars)
    if not evidence:
        return _condition(False, "no data")
    patched = 0
    stream_evidence = False
    full_download = False
    for row in evidence:
        source = str(row.get("source", row.get("session_source", ""))).casefold()
        quality = str(row.get("quality_status", "")).casefold()
        event = str(row.get("event", row.get("event_kind", ""))).casefold()
        stream_evidence |= source in {"stream", "rest"} or "stream_complete" in quality or "stream_session" in event
        patched += int(source == "rest" or bool(row.get("patch_reason")) or bool(row.get("patched", False)))
        full_download |= bool(row.get("full_redownload", False)) or bool(row.get("redownloaded", False))
        full_download |= "full_re_download" in event or "full_redownload" in event
    passed = stream_evidence and not full_download
    reason = "stream session used; no full re-download" if passed else (
        "full re-download recorded" if full_download else "no stream-session evidence"
    )
    return _condition(passed, reason, patched_minutes=patched, full_redownload=full_download)


def _ci_condition(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    if not rows:
        return _condition(False, "unknown", result="unknown", commit=None)
    row = rows[-1]
    status = str(row.get("conclusion", row.get("result", row.get("status", "unknown")))).casefold()
    passed = status in {"success", "passed", "pass", "green"}
    return _condition(passed, "CI green" if passed else ("unknown" if status == "unknown" else "CI not green"),
                      result=status, commit=row.get("commit", row.get("sha")))


def _owner_checks(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    ticks: dict[str, Any] = {}
    for row in rows:
        name = str(row.get("check", row.get("name", ""))).strip().casefold().replace(" ", "_")
        if name in OWNER_CHECKS:
            ticks[name] = row.get("ticked_at", row.get("date", row.get("updated_at")))
        for check in OWNER_CHECKS:
            if check in row and row[check]:
                value = row[check]
                ticks[check] = value.get("ticked_at", value.get("date")) if isinstance(value, Mapping) else value
    return {name: {"status": "owner check", "last_tick": ticks.get(name)} for name in OWNER_CHECKS}


def _load_calendar(path: Path) -> tuple[set[str], set[str]]:
    value = _read_json(path)
    if not isinstance(value, Mapping):
        raise ValueError(f"NSE calendar is unavailable: {path}")
    closed = {str(item)[:10] for item in value.get("closed_dates", value.get("holidays", []))}
    special_raw = value.get("special_sessions", value.get("sessions", []))
    if isinstance(special_raw, Mapping):
        special = {str(item)[:10] for item in special_raw}
    else:
        special = {str(item.get("date", item))[:10] for item in special_raw}
    return closed, special


def trading_days(start: date, end: date, calendar_path: Path) -> list[str]:
    closed, special = _load_calendar(calendar_path)
    result: list[str] = []
    cursor = start
    while cursor <= end:
        text = cursor.isoformat()
        if text in special or (cursor.weekday() < 5 and text not in closed):
            result.append(text)
        cursor += timedelta(days=1)
    return result


def build_report(
    *, start: date, end: date, calendar_path: Path, readiness_path: Path | None,
    parity_path: Path | None, alerts_path: Path | None, bars_path: Path | None,
    minute_path: Path | None, ci_path: Path | None, owner_checks_path: Path | None,
    today: date | None = None,
) -> dict[str, Any]:
    if end < start:
        raise ValueError("--to must not precede --from")
    current = today or datetime.now(IST).date()
    days: list[dict[str, Any]] = []
    for day in trading_days(start, end, calendar_path):
        readiness_rows = _records(readiness_path, day, "readiness")
        parity_rows = _records(parity_path, day, "parity")
        bars = _records(bars_path, day, "bars")
        alerts = _records(alerts_path, day, "alerts")
        conditions = {
            "feed_uptime": _feed_condition(readiness_rows[-1] if readiness_rows else None),
            "freshness": _freshness_condition(bars, alerts),
            "signal_correctness": _parity_condition(parity_rows[-1] if parity_rows else None),
            "alert_latency": _alert_condition(alerts),
            "minute_files": _minute_condition(_records(minute_path, day, "minute-files"), bars),
            "ci": _ci_condition(_records(ci_path, day, "ci")),
        }
        passed = all(conditions[name]["status"] == "PASS" for name in MEASURED)
        days.append({"date": day, "status": "PASS" if passed else "FAIL", "passed": passed,
                     "conditions": conditions,
                     "owner_checks": _owner_checks(_records(owner_checks_path, day, "owner-checks"))})

    streak = 0
    if end == current:
        for row in reversed(days):
            if not row["passed"]:
                break
            streak += 1
    g5 = streak >= 10
    line = f"{streak} consecutive passing trading day(s) end today; G5 {'MET' if g5 else 'NOT MET'} (10 required)."
    return {
        "contract": CONTRACT,
        "generated_at": datetime.now(IST).isoformat(timespec="seconds"),
        "range": {"from": start.isoformat(), "to": end.isoformat()},
        "days": days,
        "summary": {
            "trading_days": len(days),
            "passing_days": sum(row["passed"] for row in days),
            "consecutive_passing_trading_days_ending_today": streak,
            "g5_met": g5,
            "line": line,
        },
    }


def _text_report(report: Mapping[str, Any]) -> str:
    lines = ["Stock GPLM burn-in", ""]
    for row in report["days"]:
        measured = " ".join(f"{name}={row['conditions'][name]['status']}" for name in MEASURED)
        lines.append(f"{row['date']} {row['status']} {measured}")
        checks = ", ".join(
            f"{name}=owner check (last tick: {value['last_tick'] or 'none'})"
            for name, value in row["owner_checks"].items()
        )
        lines.append(f"  {checks}")
    lines.extend(("", str(report["summary"]["line"]), ""))
    return "\n".join(lines)


def write_report(report: Mapping[str, Any], output_dir: Path) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    start, end = report["range"]["from"], report["range"]["to"]
    stem = start if start == end else f"{start}_{end}"
    json_path = output_dir / f"{stem}.json"
    text_path = output_dir / f"{stem}.txt"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    text_path.write_text(_text_report(report), encoding="utf-8")
    return json_path, text_path


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--from", dest="date_from", help="first date, YYYY-MM-DD (default: today)")
    parser.add_argument("--to", dest="date_to", help="last date, YYYY-MM-DD (default: today)")
    parser.add_argument("--readiness", type=Path, help="synced readiness.json file or root")
    parser.add_argument("--calendar", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--parity", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--alerts", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--bars", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--minute-files", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--ci", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--owner-checks", type=Path, help=argparse.SUPPRESS)


def run(args: argparse.Namespace, *, repo: Path | None = None, today: date | None = None) -> tuple[dict[str, Any], Path, Path]:
    root = Path(repo or Path(__file__).resolve().parents[3])
    current = today or datetime.now(IST).date()
    end = date.fromisoformat(args.date_to) if args.date_to else current
    start = date.fromisoformat(args.date_from) if args.date_from else end
    if repo is None:
        from .receiver import event_log_path

        event_log = Path(event_log_path())
    else:
        event_log = root / "var" / "eventlog.sqlite"
    report = build_report(
        start=start, end=end,
        calendar_path=Path(args.calendar or root / "config" / "calendar" / f"nse_{end.year}.json"),
        readiness_path=args.readiness or root / "var" / "oracle" / "readiness",
        parity_path=args.parity or root / "var" / "reports" / "parity",
        alerts_path=args.alerts or event_log,
        bars_path=args.bars or event_log,
        minute_path=args.minute_files or root / "data" / "derived" / "live-stream",
        ci_path=args.ci or root / "var" / "reports" / "ci",
        owner_checks_path=args.owner_checks or root / "var" / "reports" / "owner-checks.json",
        today=current,
    )
    output = getattr(args, "out", None) or root / "var" / "reports" / "burnin"
    json_path, text_path = write_report(report, Path(output))
    return report, json_path, text_path


def command(args: argparse.Namespace) -> int:
    report, json_path, text_path = run(args)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(_text_report(report), end="")
        print(f"JSON: {json_path}\nText: {text_path}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    add_arguments(parser)
    return command(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["CONTRACT", "MEASURED", "OWNER_CHECKS", "build_report", "command", "main", "trading_days", "write_report"]

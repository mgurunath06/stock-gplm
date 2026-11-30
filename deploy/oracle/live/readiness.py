#!/usr/bin/env python3
"""Evaluate the Oracle live-feed readiness states for one NSE session."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Mapping
from datetime import date, datetime, time as clock_time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


IST = ZoneInfo("Asia/Kolkata")
ROOT = Path.home() / "gplm-live"
DEFAULT_CALENDAR_DIR = ROOT / "config" / "calendar"
STATE_NAMES = (
    "SERVICE_UP",
    "AUTHENTICATED",
    "SUBSCRIBED",
    "FIRST_DATA_RECEIVED",
)
UNITS = ("gplm-collector.service", "gplm-reconcile.service")
AUTH_FAILURE_MESSAGE = (
    "Shoonya session failed: renew the token (auto-renewal); "
    "a restart will not fix this"
)
AUTH_FAILURE = re.compile(
    r"auth(?:entication)?\s*(?:failed|failure)|invalid\s+(?:access\s+)?token|"
    r"session\s+(?:expired|invalid|failed)|login\s+(?:failed|failure)|"
    r"token_(?:missing_or_expired|rejected)",
    re.IGNORECASE,
)
POST_LOGIN_STATES = {
    "SUBSCRIBING",
    "SUBSCRIBED",
    "RUNNING",
    "RECONNECTING",
    "STOPPED_AFTER_CLOSE",
    "STOPPED_ONCE",
}


def now_ist() -> datetime:
    return datetime.now(IST)


def systemctl_is_active(unit: str) -> bool:
    completed = subprocess.run(
        ["/usr/bin/systemctl", "is-active", unit],
        check=False,
        capture_output=True,
        text=True,
    )
    return completed.returncode == 0 and completed.stdout.strip() == "active"


def _load_gate_module() -> Any:
    # Repo layout first; on Oracle the gate is installed to /usr/local/lib/stock-gplm.
    gate_path = Path(__file__).with_name("systemd") / "gplm-calendar-gate.py"
    if not gate_path.exists():
        gate_path = Path("/usr/local/lib/stock-gplm/gplm-calendar-gate.py")
    spec = importlib.util.spec_from_file_location("gplm_calendar_gate", gate_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load calendar gate: {gate_path}")
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolves annotations through sys.modules while the module loads.
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def calendar_decision(now: datetime, calendar_dir: Path) -> Any:
    """Reuse S17's pure trading-session decision."""

    return _load_gate_module().decide(now, calendar_dir)


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    return parsed.astimezone(IST)


def _same_day(value: datetime | None, today: date) -> bool:
    return value is not None and value.astimezone(IST).date() == today


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return []
    return rows


def _first_jsonl_time(path: Path, fields: tuple[str, ...], today: date) -> datetime | None:
    for row in _read_jsonl(path):
        for field in fields:
            found = _parse_time(row.get(field))
            if _same_day(found, today):
                return found
    return None


def _event_time(row: Mapping[str, Any]) -> datetime | None:
    for field in ("at", "time", "timestamp", "updated", "started"):
        parsed = _parse_time(row.get(field))
        if parsed is not None:
            return parsed
    return None


def _auth_failure_at(
    heartbeat: Mapping[str, Any], events: list[dict[str, Any]], today: date
) -> datetime | None:
    candidates: list[datetime] = []
    heartbeat_text = json.dumps(heartbeat, ensure_ascii=False)
    if AUTH_FAILURE.search(heartbeat_text):
        when = (
            _parse_time(heartbeat.get("updated"))
            or _parse_time(heartbeat.get("started"))
        )
        if _same_day(when, today):
            candidates.append(when)
    for row in events:
        if AUTH_FAILURE.search(json.dumps(row, ensure_ascii=False)):
            when = _event_time(row)
            if _same_day(when, today):
                candidates.append(when)
    return max(candidates) if candidates else None


def _login_success_at(heartbeat: Mapping[str, Any], today: date) -> datetime | None:
    if str(heartbeat.get("state", "")).upper() not in POST_LOGIN_STATES:
        return None
    started = _parse_time(heartbeat.get("started"))
    return started if _same_day(started, today) else None


def _subscription_at(
    heartbeat: Mapping[str, Any], events: list[dict[str, Any]], today: date
) -> datetime | None:
    expected = int(heartbeat.get("symbols") or 0)
    observed = heartbeat.get("subscribed")
    if isinstance(observed, list):
        observed_count = len(observed)
    else:
        try:
            observed_count = int(observed or 0)
        except (TypeError, ValueError):
            observed_count = 0
    heartbeat_state = str(heartbeat.get("state", "")).upper()
    if (
        heartbeat_state in {"SUBSCRIBED", "RUNNING", "RECONNECTING", "STOPPED_ONCE"}
        and observed_count > 0
        and (expected == 0 or observed_count >= expected)
    ):
        when = _parse_time(heartbeat.get("updated"))
        if _same_day(when, today):
            return when

    for row in events:
        if row.get("event") not in {"socket_open", "gap_close", "subscribed"}:
            continue
        count = row.get("subscribed", row.get("resubscribed", 0))
        try:
            count = int(count)
        except (TypeError, ValueError):
            count = 0
        when = _event_time(row)
        if count > 0 and (expected == 0 or count >= expected) and _same_day(when, today):
            return when
    return None


def _first_data_at(
    day_dir: Path, heartbeat: Mapping[str, Any], today: date
) -> datetime | None:
    candidates = [
        _parse_time(heartbeat.get("first_tick_at")),
        _parse_time(heartbeat.get("last_tick_at"))
        if int(heartbeat.get("ticks") or 0) > 0
        else None,
        _first_jsonl_time(day_dir / "raw-bars.jsonl", ("t", "received_at"), today),
        _first_jsonl_time(day_dir / "bars.jsonl", ("t", "retrieved_at"), today),
    ]
    valid = [value for value in candidates if _same_day(value, today)]
    return min(valid) if valid else None


def _deadline_times(now: datetime, decision: Any) -> dict[str, datetime]:
    start = datetime.combine(now.date(), decision.start, tzinfo=IST)
    early = start + timedelta(minutes=15)
    if decision.special:
        first_data = start + timedelta(minutes=1)
    else:
        first_data = datetime.combine(now.date(), clock_time(9, 16), tzinfo=IST)
    return {
        "SERVICE_UP": early,
        "AUTHENTICATED": early,
        "SUBSCRIBED": early,
        "FIRST_DATA_RECEIVED": first_data,
    }


def _status(
    name: str,
    green_at: datetime | None,
    deadline: datetime,
    now: datetime,
    previous: Mapping[str, Any],
) -> dict[str, Any]:
    messages = {
        "SERVICE_UP": "Collector and reconciler services are active",
        "AUTHENTICATED": "Shoonya session authenticated today",
        "SUBSCRIBED": "Shoonya stream subscribed to the full universe",
        "FIRST_DATA_RECEIVED": "First session tick or bar received",
    }
    missing = {
        "SERVICE_UP": "Collector or reconciler service is not active",
        "AUTHENTICATED": "Shoonya session was not authenticated by the deadline",
        "SUBSCRIBED": "Shoonya stream was not subscribed to the full universe by the deadline",
        "FIRST_DATA_RECEIVED": "No first tick or raw bar was received by the deadline",
    }
    prior_green = previous.get("green_at") if previous.get("status") == "green" else None
    if green_at is not None:
        return {
            "status": "green",
            "green_at": prior_green or green_at.isoformat(timespec="seconds"),
            "deadline": deadline.isoformat(timespec="seconds"),
            "message": messages[name],
            "needs_owner": False,
        }
    overdue = now >= deadline
    return {
        "status": "red" if overdue else "amber",
        "green_at": prior_green,
        "deadline": deadline.isoformat(timespec="seconds"),
        "message": missing[name] if overdue else f"Waiting: {missing[name].lower()}",
        "needs_owner": False,
    }


def evaluate_readiness(
    day_dir: Path,
    *,
    now: datetime | None = None,
    calendar_dir: Path = DEFAULT_CALENDAR_DIR,
    is_active: Callable[[str], bool] = systemctl_is_active,
    decide: Callable[[datetime, Path], Any] = calendar_decision,
    previous: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return one readiness snapshot without writing it."""

    current = (now or now_ist()).astimezone(IST)
    prior = dict(previous or {})
    decision = decide(current, Path(calendar_dir))
    if decision.start is None:
        return {
            "date": current.date().isoformat(),
            "updated_at": current.isoformat(timespec="seconds"),
            "state": "closed",
            "message": decision.reason,
            "needs_owner": False,
            "states": {
                name: {
                    "status": "closed",
                    "green_at": None,
                    "deadline": None,
                    "message": decision.reason,
                    "needs_owner": False,
                }
                for name in STATE_NAMES
            },
        }

    heartbeat = _read_json(Path(day_dir) / "heartbeat.json")
    events = _read_jsonl(Path(day_dir) / "events.jsonl")
    prior_states = prior.get("states", {})
    if not isinstance(prior_states, Mapping):
        prior_states = {}
    deadlines = _deadline_times(current, decision)

    services_up = all(is_active(unit) for unit in UNITS)
    successful_login = _login_success_at(heartbeat, current.date())
    observed_failure = _auth_failure_at(heartbeat, events, current.date())
    prior_auth = prior_states.get("AUTHENTICATED", {})
    if not isinstance(prior_auth, Mapping):
        prior_auth = {}
    latched_failure = _parse_time(prior_auth.get("failure_at"))
    failure = max(
        (value for value in (observed_failure, latched_failure) if value is not None),
        default=None,
    )
    auth_ok = successful_login is not None and (
        failure is None or successful_login > failure
    )

    subscribed_at = _subscription_at(heartbeat, events, current.date())
    first_data_at = _first_data_at(Path(day_dir), heartbeat, current.date())
    if successful_login is not None:
        if subscribed_at is not None and subscribed_at < successful_login:
            subscribed_at = None
        if first_data_at is not None and first_data_at < successful_login:
            first_data_at = None
    green_times = {
        "SERVICE_UP": current if services_up else None,
        "AUTHENTICATED": successful_login if auth_ok else None,
        "SUBSCRIBED": subscribed_at,
        "FIRST_DATA_RECEIVED": first_data_at,
    }
    states = {
        name: _status(
            name,
            green_times[name],
            deadlines[name],
            current,
            prior_states.get(name, {})
            if isinstance(prior_states.get(name, {}), Mapping)
            else {},
        )
        for name in STATE_NAMES
    }
    if failure is not None and not auth_ok:
        states["AUTHENTICATED"] = {
            "status": "red",
            "green_at": prior_auth.get("green_at"),
            "deadline": deadlines["AUTHENTICATED"].isoformat(timespec="seconds"),
            "message": AUTH_FAILURE_MESSAGE,
            "needs_owner": True,
            "failure_at": failure.isoformat(timespec="seconds"),
        }
    # Subscription and data cannot be ready without a successful login today.
    if not auth_ok:
        for name in ("SUBSCRIBED", "FIRST_DATA_RECEIVED"):
            if states[name]["status"] == "green":
                states[name] = _status(name, None, deadlines[name], current, states[name])

    statuses = {value["status"] for value in states.values()}
    overall = "red" if "red" in statuses else "ready" if statuses == {"green"} else "pending"
    return {
        "date": current.date().isoformat(),
        "updated_at": current.isoformat(timespec="seconds"),
        "state": overall,
        "message": "All readiness checks are green" if overall == "ready" else "Readiness checks need attention" if overall == "red" else "Readiness checks are pending",
        "needs_owner": any(value.get("needs_owner", False) for value in states.values()),
        "states": states,
    }


def new_alert_messages(
    previous: Mapping[str, Any] | None, current: Mapping[str, Any]
) -> list[str]:
    """Return newly-red messages for S19's relay; this module sends nothing."""

    old_states = (previous or {}).get("states", {})
    if not isinstance(old_states, Mapping):
        old_states = {}
    messages: list[str] = []
    states = current.get("states", {})
    if not isinstance(states, Mapping):
        return messages
    for name in STATE_NAMES:
        state = states.get(name, {})
        old = old_states.get(name, {})
        if not isinstance(state, Mapping) or state.get("status") != "red":
            continue
        old_status = old.get("status") if isinstance(old, Mapping) else None
        old_message = old.get("message") if isinstance(old, Mapping) else None
        if old_status != "red" or old_message != state.get("message"):
            messages.append(str(state.get("message", name)))
    return messages


def _write_atomic(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _append_events(
    path: Path, previous: Mapping[str, Any] | None, current: Mapping[str, Any]
) -> None:
    old_states = (previous or {}).get("states", {})
    if not isinstance(old_states, Mapping):
        old_states = {}
    rows: list[dict[str, Any]] = []
    for name, state in current.get("states", {}).items():
        old = old_states.get(name, {})
        old_status = old.get("status") if isinstance(old, Mapping) else None
        if old_status == state.get("status") and (
            old.get("message") if isinstance(old, Mapping) else None
        ) == state.get("message"):
            continue
        rows.append(
            {
                "at": current["updated_at"],
                "event": "readiness_state",
                "state": name,
                "status": state.get("status"),
                "message": state.get("message"),
                "needs_owner": bool(state.get("needs_owner", False)),
            }
        )
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def run_once(
    day_dir: Path,
    *,
    now: datetime | None = None,
    calendar_dir: Path = DEFAULT_CALENDAR_DIR,
    is_active: Callable[[str], bool] = systemctl_is_active,
    decide: Callable[[datetime, Path], Any] = calendar_decision,
) -> tuple[dict[str, Any], list[str]]:
    output = Path(day_dir) / "readiness.json"
    previous = _read_json(output)
    snapshot = evaluate_readiness(
        Path(day_dir),
        now=now,
        calendar_dir=calendar_dir,
        is_active=is_active,
        decide=decide,
        previous=previous,
    )
    alerts = new_alert_messages(previous, snapshot)
    _append_events(Path(day_dir) / "readiness-events.jsonl", previous, snapshot)
    _write_atomic(output, snapshot)
    return snapshot, alerts


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", default=now_ist().date().isoformat())
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--calendar-dir", type=Path, default=DEFAULT_CALENDAR_DIR)
    parser.add_argument("--poll-seconds", type=float, default=5.0)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    day_dir = args.root / "data" / args.day
    while True:
        snapshot, _alerts = run_once(day_dir, calendar_dir=args.calendar_dir)
        print(json.dumps(snapshot, ensure_ascii=False), flush=True)
        if args.once:
            return
        time.sleep(max(0.5, args.poll_seconds))


if __name__ == "__main__":
    main()

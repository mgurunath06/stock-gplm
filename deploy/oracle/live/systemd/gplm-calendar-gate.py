#!/usr/bin/env python3
"""Start Stock GPLM only during an NSE collection window."""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
REGULAR_START = time(8, 30)
REGULAR_END = time(15, 35)
TARGET = "gplm-market.target"
INSTALLED_GATE = "/usr/local/lib/stock-gplm/gplm-calendar-gate.py"
PYTHON = "/home/ubuntu/stock-gplm-venv/bin/python"


@dataclass(frozen=True)
class GateDecision:
    may_start: bool
    reason: str
    start: time | None
    end: time | None
    special: bool = False
    calendar_missing: bool = False
    next_calendar_reminder: bool = False


def _clock(value: str) -> time:
    return time.fromisoformat(value)


def decide(now: datetime, calendar_dir: Path) -> GateDecision:
    """Return a pure start decision; missing yearly calendars fail open."""
    local = now.astimezone(IST)
    today = local.date()
    calendar_file = calendar_dir / f"nse_{today.year}.json"
    next_missing = today.month == 12 and not (
        calendar_dir / f"nse_{today.year + 1}.json"
    ).is_file()

    if not calendar_file.is_file():
        start, end = REGULAR_START, REGULAR_END
        allowed = start <= local.time().replace(tzinfo=None) < end
        return GateDecision(
            allowed,
            "calendar missing; fail-open collection window"
            if allowed
            else "calendar missing but outside fail-open collection window",
            start,
            end,
            calendar_missing=True,
            next_calendar_reminder=next_missing,
        )

    calendar = json.loads(calendar_file.read_text(encoding="utf-8"))
    iso_date = today.isoformat()
    special = calendar.get("special_sessions", {}).get(iso_date)
    if special:
        start = _clock(special["start"])
        end = _clock(special["end"])
        allowed = start <= local.time().replace(tzinfo=None) < end
        return GateDecision(
            allowed,
            f"{special.get('type', 'special')} session is active"
            if allowed
            else f"outside {special.get('type', 'special')} session hours",
            start,
            end,
            special=True,
            next_calendar_reminder=next_missing,
        )

    if today.weekday() >= 5:
        return GateDecision(
            False,
            "weekend",
            None,
            None,
            next_calendar_reminder=next_missing,
        )
    if iso_date in calendar.get("closed_dates", []):
        return GateDecision(
            False,
            "NSE trading holiday",
            None,
            None,
            next_calendar_reminder=next_missing,
        )

    allowed = REGULAR_START <= local.time().replace(tzinfo=None) < REGULAR_END
    return GateDecision(
        allowed,
        "regular trading day" if allowed else "outside regular collection hours",
        REGULAR_START,
        REGULAR_END,
        next_calendar_reminder=next_missing,
    )


def _systemctl(*args: str) -> None:
    subprocess.run(["/usr/bin/systemctl", *args], check=True)


def _schedule(action: str, when: datetime) -> None:
    stamp = when.strftime("%Y%m%d-%H%M")
    command = [
        "/usr/bin/systemd-run",
        f"--unit=gplm-market-{action}-{stamp}",
        f"--on-calendar={when.strftime('%Y-%m-%d %H:%M:%S Asia/Kolkata')}",
        "--timer-property=AccuracySec=1s",
        "--collect",
        PYTHON,
        INSTALLED_GATE,
        f"--action={action}",
    ]
    result = subprocess.run(command, check=False, capture_output=True, text=True)
    if result.returncode and "already exists" not in result.stderr:
        raise RuntimeError(result.stderr.strip() or "could not schedule systemd gate")


def _at(today: date, value: time) -> datetime:
    return datetime.combine(today, value, tzinfo=IST)


def run(action: str, calendar_dir: Path, now: datetime | None = None) -> int:
    local = (now or datetime.now(IST)).astimezone(IST)
    if action == "stop":
        _systemctl("stop", TARGET)
        logging.info("stopped %s at the scheduled collection end", TARGET)
        return 0

    decision = decide(local, calendar_dir)
    if decision.next_calendar_reminder:
        logging.warning(
            "REMINDER: config/calendar/nse_%d.json is missing", local.year + 1
        )
    if decision.may_start:
        _systemctl("start", TARGET)
        assert decision.end is not None
        _schedule("stop", _at(local.date(), decision.end))
        logging.info("started %s: %s", TARGET, decision.reason)
        return 0

    # The daily 08:30 invocation may prepare a later special session, but it
    # never starts either process before the configured special-session time.
    if decision.special and decision.start and local.time() < decision.start:
        _schedule("start", _at(local.date(), decision.start))
        logging.info("scheduled special-session gate for %s", decision.start)
        return 0

    logging.info("did not start %s: %s", TARGET, decision.reason)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--action", choices=("start", "stop"), default="start")
    parser.add_argument(
        "--calendar-dir", type=Path, default=Path("/home/ubuntu/gplm-live/config/calendar")
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    return run(args.action, args.calendar_dir)


if __name__ == "__main__":
    raise SystemExit(main())

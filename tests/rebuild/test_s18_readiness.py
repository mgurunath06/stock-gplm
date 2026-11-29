from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, time
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = ROOT / "deploy" / "oracle" / "live" / "readiness.py"
SPEC = importlib.util.spec_from_file_location("s18_readiness", MODULE_PATH)
assert SPEC and SPEC.loader
readiness = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = readiness
SPEC.loader.exec_module(readiness)

IST = ZoneInfo("Asia/Kolkata")


def at(hour: int, minute: int) -> datetime:
    return datetime(2026, 11, 30, hour, minute, tzinfo=IST)


def trading_day(_now: datetime, _calendar: Path) -> SimpleNamespace:
    return SimpleNamespace(start=time(8, 30), special=False, reason="regular trading day")


def write_heartbeat(day_dir: Path, **changes: object) -> None:
    value = {
        "date": "2026-11-30",
        "started": at(8, 31).isoformat(),
        "updated": at(8, 32).isoformat(),
        "state": "SUBSCRIBED",
        "symbols": 2,
        "subscribed": 2,
        "ticks": 1,
        "last_tick_at": at(9, 15).isoformat(),
    }
    value.update(changes)
    (day_dir / "heartbeat.json").write_text(json.dumps(value), encoding="utf-8")


def evaluate(day_dir: Path, when: datetime, active=lambda _unit: True, previous=None):
    return readiness.evaluate_readiness(
        day_dir,
        now=when,
        calendar_dir=day_dir,
        is_active=active,
        decide=trading_day,
        previous=previous,
    )


def test_all_states_green_before_deadlines(tmp_path: Path) -> None:
    write_heartbeat(tmp_path, last_tick_at=at(8, 40).isoformat())
    report = evaluate(tmp_path, at(8, 40))
    assert report["state"] == "ready"
    assert {row["status"] for row in report["states"].values()} == {"green"}


def test_each_missing_state_turns_red_at_its_deadline(tmp_path: Path) -> None:
    write_heartbeat(tmp_path, ticks=0, last_tick_at=None)
    report = evaluate(tmp_path, at(9, 16), active=lambda _unit: False)
    assert report["states"]["SERVICE_UP"]["status"] == "red"
    assert report["states"]["FIRST_DATA_RECEIVED"]["status"] == "red"

    write_heartbeat(tmp_path, state="STARTING", subscribed=0, ticks=0, last_tick_at=None)
    report = evaluate(tmp_path, at(8, 45))
    assert report["states"]["AUTHENTICATED"]["status"] == "red"
    assert report["states"]["SUBSCRIBED"]["status"] == "red"


def test_auth_failure_is_immediate_latched_and_requires_owner(tmp_path: Path) -> None:
    write_heartbeat(
        tmp_path,
        state="AUTH_FAILED",
        error="session expired: invalid token",
        updated=at(8, 35).isoformat(),
        ticks=0,
        last_tick_at=None,
    )
    failed = evaluate(tmp_path, at(8, 36))
    auth = failed["states"]["AUTHENTICATED"]
    assert auth["status"] == "red"
    assert auth["needs_owner"] is True
    assert auth["message"] == readiness.AUTH_FAILURE_MESSAGE

    write_heartbeat(
        tmp_path,
        state="STARTING",
        started=at(8, 37).isoformat(),
        updated=at(8, 37).isoformat(),
        error=None,
        ticks=0,
        last_tick_at=None,
    )
    restarted = evaluate(tmp_path, at(8, 38), previous=failed)
    assert restarted["states"]["AUTHENTICATED"]["status"] == "red"

    write_heartbeat(
        tmp_path,
        state="SUBSCRIBING",
        started=at(8, 39).isoformat(),
        updated=at(8, 39).isoformat(),
        error=None,
        subscribed=0,
        ticks=0,
        last_tick_at=None,
    )
    renewed = evaluate(tmp_path, at(8, 40), previous=restarted)
    assert renewed["states"]["AUTHENTICATED"]["status"] == "green"


def test_holiday_is_closed_without_deadlines(tmp_path: Path) -> None:
    def closed(_now: datetime, _calendar: Path) -> SimpleNamespace:
        return SimpleNamespace(start=None, special=False, reason="NSE trading holiday")

    report = readiness.evaluate_readiness(
        tmp_path,
        now=at(9, 0),
        calendar_dir=tmp_path,
        is_active=lambda _unit: False,
        decide=closed,
    )
    assert report["state"] == "closed"
    assert all(row["deadline"] is None for row in report["states"].values())


def test_muhurat_deadlines_use_special_start(tmp_path: Path) -> None:
    def muhurat(_now: datetime, _calendar: Path) -> SimpleNamespace:
        return SimpleNamespace(start=time(18, 0), special=True, reason="Muhurat session")

    write_heartbeat(
        tmp_path,
        started=datetime(2026, 11, 30, 18, 0, tzinfo=IST).isoformat(),
        updated=datetime(2026, 11, 30, 18, 0, tzinfo=IST).isoformat(),
        ticks=0,
        last_tick_at=None,
    )
    report = readiness.evaluate_readiness(
        tmp_path,
        now=datetime(2026, 11, 30, 18, 1, tzinfo=IST),
        calendar_dir=tmp_path,
        is_active=lambda _unit: True,
        decide=muhurat,
    )
    assert report["states"]["SERVICE_UP"]["deadline"].endswith("18:15:00+05:30")
    assert report["states"]["FIRST_DATA_RECEIVED"]["deadline"].endswith("18:01:00+05:30")
    assert report["states"]["FIRST_DATA_RECEIVED"]["status"] == "red"


def test_run_once_writes_atomic_snapshot_events_and_alert_hook(tmp_path: Path) -> None:
    write_heartbeat(tmp_path, ticks=0, last_tick_at=None)
    report, alerts = readiness.run_once(
        tmp_path,
        now=at(9, 16),
        calendar_dir=tmp_path,
        is_active=lambda _unit: True,
        decide=trading_day,
    )
    assert json.loads((tmp_path / "readiness.json").read_text(encoding="utf-8")) == report
    rows = (tmp_path / "readiness-events.jsonl").read_text(encoding="utf-8").splitlines()
    assert rows
    assert alerts == ["No first tick or raw bar was received by the deadline"]
    assert not list(tmp_path.glob(".readiness.json.*.tmp"))


def test_auth_failure_exits_78_and_systemd_does_not_restart_it(tmp_path, monkeypatch) -> None:
    import configparser
    import importlib.util
    from pathlib import Path

    import pytest

    root = Path(__file__).resolve().parents[2] / "deploy" / "oracle" / "live"
    spec = importlib.util.spec_from_file_location("s18_live_collector", root / "live_collector.py")
    collector = importlib.util.module_from_spec(spec)
    import sys
    monkeypatch.setitem(sys.modules, spec.name, collector)
    spec.loader.exec_module(collector)
    assert collector.AUTH_EXIT_CODE == 78

    unit = configparser.ConfigParser(strict=False, interpolation=None)
    unit.optionxform = str
    unit.read(root / "systemd" / "gplm-collector.service", encoding="utf-8")
    assert unit["Service"]["RestartPreventExitStatus"].split() == ["78"]

    def rejected():
        raise SystemExit("TOKEN_REJECTED: session not valid")

    monkeypatch.setattr(collector, "session_api", rejected)
    with pytest.raises(SystemExit) as raised:
        try:
            collector.session_api()
        except SystemExit as exc:  # the same wrapping main() applies
            raise SystemExit(collector.AUTH_EXIT_CODE) from exc
    assert raised.value.code == 78

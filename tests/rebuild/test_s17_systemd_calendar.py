from __future__ import annotations

import configparser
import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).parents[2]
SYSTEMD = ROOT / "deploy" / "oracle" / "live" / "systemd"
GATE_PATH = SYSTEMD / "gplm-calendar-gate.py"
SPEC = importlib.util.spec_from_file_location("gplm_calendar_gate", GATE_PATH)
assert SPEC and SPEC.loader
gate = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = gate
SPEC.loader.exec_module(gate)
IST = ZoneInfo("Asia/Kolkata")


def _at(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=IST)


def _calendar_dir(tmp_path: Path, include_2027: bool = False) -> Path:
    calendar = json.loads((ROOT / "config" / "calendar" / "nse_2026.json").read_text())
    (tmp_path / "nse_2026.json").write_text(json.dumps(calendar), encoding="utf-8")
    if include_2027:
        (tmp_path / "nse_2027.json").write_text(
            json.dumps({"closed_dates": [], "special_sessions": {}}), encoding="utf-8"
        )
    return tmp_path


def test_holiday_and_normal_trading_day(tmp_path: Path) -> None:
    calendars = _calendar_dir(tmp_path)
    holiday = gate.decide(_at("2026-01-26T10:00:00"), calendars)
    trading = gate.decide(_at("2026-01-27T10:00:00"), calendars)
    assert not holiday.may_start
    assert holiday.reason == "NSE trading holiday"
    assert trading.may_start


def test_muhurat_inside_and_outside_configured_hours(tmp_path: Path) -> None:
    calendars = _calendar_dir(tmp_path)
    before = gate.decide(_at("2026-11-08T10:00:00"), calendars)
    inside = gate.decide(_at("2026-11-08T14:30:00"), calendars)
    after = gate.decide(_at("2026-11-08T16:00:00"), calendars)
    assert before.special and not before.may_start
    assert inside.special and inside.may_start
    assert after.special and not after.may_start


def test_missing_year_calendar_fails_open(tmp_path: Path) -> None:
    decision = gate.decide(_at("2028-01-01T10:00:00"), tmp_path)
    assert decision.calendar_missing
    assert decision.may_start


def test_restart_gate_at_1000_but_not_1600(tmp_path: Path) -> None:
    calendars = _calendar_dir(tmp_path)
    assert gate.decide(_at("2026-01-27T10:00:00"), calendars).may_start
    assert not gate.decide(_at("2026-01-27T16:00:00"), calendars).may_start


def test_december_reminds_when_next_calendar_is_missing(tmp_path: Path) -> None:
    calendars = _calendar_dir(tmp_path)
    assert gate.decide(_at("2026-12-01T10:00:00"), calendars).next_calendar_reminder


def _unit(name: str) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=True)
    parser.optionxform = str
    with (SYSTEMD / name).open(encoding="utf-8") as handle:
        parser.read_file(handle)
    return parser


def test_service_units_have_oracle_runtime_and_restart_policy() -> None:
    for name, script in (
        ("gplm-collector.service", "live_collector.py"),
        ("gplm-reconcile.service", "reconcile.py"),
    ):
        unit = _unit(name)
        service = unit["Service"]
        assert service["User"] == "ubuntu"
        assert service["WorkingDirectory"] == "/home/ubuntu/gplm-live"
        assert service["ExecStart"] == (
            f"/home/ubuntu/stock-gplm-venv/bin/python /home/ubuntu/gplm-live/{script}"
        )
        assert "/home/ubuntu/StockGPLMDownloads/scripts" in service["Environment"]
        assert service["Restart"] == "on-failure"
        assert service["RestartSec"] == "10"
        assert service["StandardOutput"] == "journal"
        assert service["StandardError"] == "journal"


def test_timer_unit_has_exact_ist_schedule() -> None:
    timer = _unit("gplm-start.timer")
    assert timer["Timer"]["OnCalendar"] == "*-*-* 08:30:00 Asia/Kolkata"
    assert timer["Timer"]["Persistent"] == "true"
    gate_service = _unit("gplm-calendar-gate.service")
    assert "gplm-calendar-gate.py" in gate_service["Service"]["ExecStart"]

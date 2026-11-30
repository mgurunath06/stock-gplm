from __future__ import annotations

import argparse
from datetime import date, timedelta
import json
from pathlib import Path

from stock_gplm.app import burnin


DAY = "2026-11-27"


def _write(path: Path, value: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _fixture(tmp_path: Path, days: list[str] | None = None) -> dict[str, Path]:
    days = days or [DAY]
    calendar = _write(tmp_path / "calendar.json", {"closed_dates": ["2026-11-26"]})
    roots = {name: tmp_path / name for name in ("readiness", "parity", "alerts", "bars", "minute", "ci")}
    for day in days:
        states = {}
        for name, green, deadline in (
            ("SERVICE_UP", "08:31", "08:45"),
            ("AUTHENTICATED", "08:32", "08:45"),
            ("SUBSCRIBED", "08:33", "08:45"),
            ("FIRST_DATA_RECEIVED", "09:15", "09:16"),
        ):
            states[name] = {"status": "green", "green_at": f"{day}T{green}:00+05:30",
                            "deadline": f"{day}T{deadline}:00+05:30"}
        _write(roots["readiness"] / day / "readiness.json", {"date": day, "states": states})
        _write(roots["parity"] / f"{day}.json", {
            "date": day, "banner": {"status": "ok"},
            "counts": {"matched": 1, "live_only": 0, "replay_only": 0, "field_mismatch": 0},
        })
        _write(roots["bars"] / f"{day}.json", [{
            "date": day, "minute_start": f"{day}T09:15:00+05:30", "timeframe": "1m",
            "received_at": f"{day}T09:16:10+05:30", "source": "stream", "patch_reason": None,
        }])
        _write(roots["alerts"] / f"{day}.json", [{
            "date": day, "record_type": "phone_push", "signal_bar": f"{day}T09:15:00+05:30",
            "timeframe": "1m", "published_at": f"{day}T09:16:30+05:30",
        }])
        _write(roots["minute"] / f"{day}.json", [{
            "date": day, "session_source": "stream", "full_redownload": False, "patched": True,
        }])
        _write(roots["ci"] / f"{day}.json", {"date": day, "commit": "abc123", "conclusion": "success"})
    return {"calendar": calendar, **roots}


def _report(paths: dict[str, Path], start: str = DAY, end: str = DAY, **overrides: Path | None) -> dict:
    values = {
        "readiness_path": paths["readiness"], "parity_path": paths["parity"],
        "alerts_path": paths["alerts"], "bars_path": paths["bars"],
        "minute_path": paths["minute"], "ci_path": paths["ci"], "owner_checks_path": None,
    }
    values.update(overrides)
    return burnin.build_report(start=date.fromisoformat(start), end=date.fromisoformat(end),
                               calendar_path=paths["calendar"], today=date.fromisoformat(end), **values)


def test_every_condition_passes_and_owner_checks_are_never_auto_passed(tmp_path: Path) -> None:
    report = _report(_fixture(tmp_path))
    row = report["days"][0]
    assert row["passed"] is True
    assert {value["status"] for value in row["conditions"].values()} == {"PASS"}
    assert {value["status"] for value in row["owner_checks"].values()} == {"owner check"}
    assert row["conditions"]["minute_files"]["metrics"]["patched_minutes"] == 1


def test_each_measured_condition_fails_independently(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    bad_minute = tmp_path / "bad-minute"
    _write(bad_minute / f"{DAY}.json", {"date": DAY, "source": "stream", "full_redownload": True})
    cases = {
        "feed_uptime": ("readiness_path", None),
        "freshness": ("bars_path", None),
        "signal_correctness": ("parity_path", None),
        "alert_latency": ("alerts_path", None),
        "minute_files": ("minute_path", bad_minute),
        "ci": ("ci_path", None),
    }
    for expected, (argument, value) in cases.items():
        report = _report(paths, **{argument: value})
        failed = {name for name, condition in report["days"][0]["conditions"].items()
                  if condition["status"] == "FAIL"}
        assert failed == {expected}


def test_bad_evidence_for_each_condition_fails(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    readiness = json.loads((paths["readiness"] / DAY / "readiness.json").read_text(encoding="utf-8"))
    readiness["states"]["SERVICE_UP"]["green_at"] = f"{DAY}T08:46:00+05:30"
    _write(paths["readiness"] / DAY / "readiness.json", readiness)
    _write(paths["parity"] / f"{DAY}.json", {"date": DAY, "banner": {"status": "mismatch"},
                                               "counts": {"field_mismatch": 1}})
    _write(paths["bars"] / f"{DAY}.json", [{
        "date": DAY, "minute_start": f"{DAY}T09:15:00+05:30", "timeframe": "1m",
        "received_at": f"{DAY}T09:18:01+05:30", "source": "stream",
    }])
    _write(paths["alerts"] / f"{DAY}.json", [{
        "date": DAY, "record_type": "phone_push", "signal_bar": f"{DAY}T09:15:00+05:30",
        "timeframe": "1m", "published_at": f"{DAY}T09:17:01+05:30",
    }])
    _write(paths["minute"] / f"{DAY}.json", {"date": DAY, "source": "stream", "full_redownload": True})
    _write(paths["ci"] / f"{DAY}.json", {"date": DAY, "conclusion": "failure"})
    row = _report(paths)["days"][0]
    assert {name for name, value in row["conditions"].items() if value["status"] == "FAIL"} == set(burnin.MEASURED)
    assert row["conditions"]["freshness"]["metrics"]["stale_over_120_seconds"] == 1


def test_missing_data_is_fail_and_ci_is_unknown(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    missing = tmp_path / "none"
    report = burnin.build_report(
        start=date.fromisoformat(DAY), end=date.fromisoformat(DAY), calendar_path=paths["calendar"],
        readiness_path=missing, parity_path=missing, alerts_path=missing, bars_path=missing,
        minute_path=missing, ci_path=missing, owner_checks_path=missing, today=date.fromisoformat(DAY),
    )
    row = report["days"][0]
    assert row["passed"] is False
    assert all(value["status"] == "FAIL" for value in row["conditions"].values())
    assert row["conditions"]["ci"]["reason"] == "unknown"


def test_holiday_and_weekend_are_skipped(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    report = _report(paths, start="2026-11-26", end="2026-11-29")
    assert [row["date"] for row in report["days"]] == [DAY]


def test_consecutive_days_and_g5_line(tmp_path: Path) -> None:
    end = date(2026, 11, 30)
    days = [(end - timedelta(days=offset)).isoformat() for offset in range(15)
            if (end - timedelta(days=offset)).weekday() < 5][:10]
    paths = _fixture(tmp_path, days)
    _write(paths["calendar"], {"closed_dates": []})
    report = _report(paths, start=min(days), end=max(days))
    assert report["summary"]["consecutive_passing_trading_days_ending_today"] == 10
    assert report["summary"]["g5_met"] is True
    assert "G5 MET" in report["summary"]["line"]


def test_json_command_shape_and_report_files(tmp_path: Path, capsys) -> None:
    from stock_gplm.app.cli import build_parser

    paths = _fixture(tmp_path)
    out = tmp_path / "reports"
    args = argparse.Namespace(
        date_from=DAY, date_to=DAY, json=True, calendar=paths["calendar"], readiness=paths["readiness"],
        parity=paths["parity"], alerts=paths["alerts"], bars=paths["bars"], minute_files=paths["minute"],
        ci=paths["ci"], owner_checks=None, out=out,
    )
    report, json_path, text_path = burnin.run(args, repo=tmp_path, today=date.fromisoformat(DAY))
    assert report["contract"] == burnin.CONTRACT
    assert set(report) == {"contract", "generated_at", "range", "days", "summary"}
    assert json_path.is_file() and text_path.is_file()
    assert burnin.command(args) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["days"][0]["date"] == DAY
    parsed = build_parser().parse_args(["burnin", "--from", DAY, "--to", DAY, "--json",
                                        "--readiness", str(paths["readiness"])])
    assert parsed.command == "burnin" and parsed.date_from == DAY and parsed.json is True

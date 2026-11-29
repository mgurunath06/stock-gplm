"""Outside-market-hours launcher for the existing daily learning cycle."""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, time as wall_time
import json
import os
from pathlib import Path
import time
from zoneinfo import ZoneInfo

from .eventlog import EventLog
from .receiver import control_home, event_log_path


IST = ZoneInfo("Asia/Kolkata")
REPO = Path(__file__).resolve().parents[3]


def is_trading_day(now: datetime, calendar_dir: Path | None = None) -> bool:
    if now.weekday() >= 5:
        return False
    root = calendar_dir or (REPO / "config" / "calendar")
    try:
        calendar = json.loads((root / f"nse_{now.year}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True  # fail closed for the market-hours safety rule
    return now.date().isoformat() not in set(calendar.get("closed_dates", []))


def market_hours(now: datetime, calendar_dir: Path | None = None) -> bool:
    local = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
    return is_trading_day(local, calendar_dir) and wall_time(9, 0) <= local.time() <= wall_time(15, 35)


class ResearchProcess:
    def __init__(
        self,
        log: EventLog,
        marker_path: Path,
        *,
        runner: Callable[[list[str]], int] | None = None,
        clock: Callable[[], datetime] | None = None,
        calendar_dir: Path | None = None,
    ) -> None:
        self.log = log
        self.marker_path = marker_path
        self.runner = runner or self._run_cycle
        self.clock = clock or (lambda: datetime.now(IST))
        self.calendar_dir = calendar_dir

    @staticmethod
    def _run_cycle(argv: list[str]) -> int:
        from .learn_cycle import main as learn_main
        return learn_main(argv)

    def run_once(self) -> bool:
        now = self.clock()
        day = now.astimezone(IST).date().isoformat() if now.tzinfo else now.date().isoformat()
        if market_hours(now, self.calendar_dir):
            self.log.set_process_status("research", {"state": "waiting_market_close", "day": day})
            return False
        if self._last_day() == day:
            self.log.set_process_status("research", {"state": "idle", "last_cycle_day": day})
            return False
        self.log.set_process_status("research", {"state": "running", "day": day, "cadence": "daily"})
        result = self.runner(["daily", "--workers", "20"])
        if result != 0:
            raise RuntimeError(f"daily learn cycle exited {result}")
        self._write_day(day)
        self.log.set_process_status("research", {"state": "idle", "last_cycle_day": day})
        return True

    def _last_day(self) -> str | None:
        try:
            return str(json.loads(self.marker_path.read_text(encoding="utf-8"))["day"])
        except (OSError, KeyError, TypeError, ValueError):
            return None

    def _write_day(self, day: str) -> None:
        self.marker_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.marker_path.with_name(f".{self.marker_path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"day": day}) + "\n", encoding="utf-8")
        os.replace(tmp, self.marker_path)


def main() -> int:
    with EventLog(event_log_path()) as log:
        process = ResearchProcess(log, control_home() / "research-daily.json")
        while True:
            try:
                process.run_once()
            except Exception as exc:  # supervisor keeps the process alive; the next loop may recover
                log.set_process_status("research", {"state": "error", "error": str(exc)[:200]})
            time.sleep(300)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["ResearchProcess", "is_trading_day", "market_hours"]

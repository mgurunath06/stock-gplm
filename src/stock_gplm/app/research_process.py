"""Outside-market-hours launcher for the existing daily learning cycle."""
from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, time as wall_time, timedelta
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
        incremental_runner: Callable[[date], str] | None = None,
    ) -> None:
        self.log = log
        self.marker_path = marker_path
        self.runner = runner or self._run_cycle
        self.clock = clock or (lambda: datetime.now(IST))
        self.calendar_dir = calendar_dir
        self.incremental_runner = incremental_runner or (
            (lambda _day: "skipped_injected_runner") if runner is not None else self._run_incremental
        )

    @staticmethod
    def _run_cycle(argv: list[str]) -> int:
        from .learn_cycle import main as learn_main
        return learn_main(argv)

    @staticmethod
    def _run_incremental(day: date) -> str:
        from .kite_download import (
            DEFAULTS, Kite, KiteError, TokenExpired, credentials, incremental_download, load_token,
        )

        cfg = dict(DEFAULTS)
        try:
            api_key, _ = credentials(Path(cfg["env_file"]))
            kite = Kite(api_key, load_token(Path(cfg["token_file"]), api_key))
            incremental_download(cfg, kite, end=day)
        except (TokenExpired, SystemExit):
            return "needs_login"
        except (KiteError, OSError):
            return "error"
        return "ok"

    def run_once(self) -> bool:
        now = self.clock()
        local = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
        today = local.date()
        trading_today = is_trading_day(local, self.calendar_dir)
        if trading_today and local.time() < wall_time(15, 45):
            self.log.set_process_status("research", {
                "state": "waiting_market_close", "day": today.isoformat(),
            })
            return False
        target = today if trading_today else self._previous_trading_day(today)
        day = target.isoformat()
        if self._last_day() == day:
            self.log.set_process_status("research", {"state": "idle", "last_cycle_day": day})
            return False
        self.log.set_process_status("research", {"state": "running", "day": day, "cadence": "daily"})
        kite_status = self.incremental_runner(target)
        self.log.set_process_status("research", {
            "state": "running", "day": day, "cadence": "daily", "kite_download": kite_status,
        })
        result = self.runner(["daily", "--workers", "20"])
        if result != 0:
            raise RuntimeError(f"daily learn cycle exited {result}")
        self._write_day(day)
        self.log.set_process_status("research", {"state": "idle", "last_cycle_day": day})
        return True

    def _previous_trading_day(self, current: date) -> date:
        candidate = current - timedelta(days=1)
        while not is_trading_day(datetime.combine(candidate, wall_time(12), IST), self.calendar_dir):
            candidate -= timedelta(days=1)
        return candidate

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

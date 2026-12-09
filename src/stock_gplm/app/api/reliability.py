"""Small reliability primitives shared by the API handlers and process entry point."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path
import shutil
import threading
import time as monotonic_time
from typing import Any, TypeVar
from zoneinfo import ZoneInfo

from ..eventlog import Event


IST = ZoneInfo("Asia/Kolkata")
T = TypeVar("T")


@dataclass
class SingleFlightCache:
    ttl_seconds: float = 5.0
    _values: dict[str, tuple[float, Any]] = field(default_factory=dict)
    _locks: dict[str, threading.Lock] = field(default_factory=dict)
    _guard: threading.Lock = field(default_factory=threading.Lock)

    def get(self, key: str, clock: Callable[[], float], compute: Callable[[], T]) -> T:
        now = clock()
        cached = self._values.get(key)
        if cached is not None and now - cached[0] < self.ttl_seconds:
            return cached[1]
        with self._guard:
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            now = clock()
            cached = self._values.get(key)
            if cached is not None and now - cached[0] < self.ttl_seconds:
                return cached[1]
            value = compute()
            self._values[key] = (now, value)
            return value

    def clear(self) -> None:
        with self._guard:
            self._values.clear()


@dataclass
class HourlyStorageProbe:
    """Compute expensive disk/folder sizes no more than once per hour."""

    project_root: Path
    event_log_path: Path
    disk_root: Path = Path("H:/")
    ttl_seconds: float = 3600.0
    _cached_at: float = -1.0
    _cached: dict[str, Any] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def __call__(self) -> Mapping[str, Any]:
        now = monotonic_time.monotonic()
        if self._cached and now - self._cached_at < self.ttl_seconds:
            return dict(self._cached)
        with self._lock:
            now = monotonic_time.monotonic()
            if self._cached and now - self._cached_at < self.ttl_seconds:
                return dict(self._cached)
            try:
                free_gb = shutil.disk_usage(self.disk_root).free / (1024 ** 3)
            except OSError:
                free_gb = None
            try:
                event_bytes = self.event_log_path.stat().st_size
            except OSError:
                event_bytes = None
            folder_bytes = _folder_size(self.project_root)
            self._cached = {
                "h_free_gb": None if free_gb is None else round(free_gb, 2),
                "event_log_mb": None if event_bytes is None else round(event_bytes / (1024 ** 2), 2),
                "stock_gplm_folder_gb": round(folder_bytes / (1024 ** 3), 3),
                "computed_at": datetime.now(IST).isoformat(),
            }
            self._cached_at = now
            return dict(self._cached)


def _folder_size(root: Path) -> int:
    total = 0
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            children = list(directory.iterdir())
        except OSError:
            continue
        for child in children:
            try:
                if child.is_symlink():
                    continue
                if child.is_dir():
                    pending.append(child)
                elif child.is_file():
                    total += child.stat().st_size
            except OSError:
                continue
    return total


def live_readiness(
    log: Any,
    now: datetime,
    *,
    disk_root: str | Path = "H:\\",
    disk_free_gb: float | None = None,
) -> dict[str, Any]:
    """Compute readiness from current rows; no stored readiness record is trusted."""

    local = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
    market_hours = local.weekday() < 5 and time(9, 15) <= local.time() <= time(15, 30)
    statuses = _status_rows(log)
    receiver = statuses.get("receiver", {})
    engine = statuses.get("engine", {})
    api = statuses.get("api", {})
    reader = getattr(log, "by_kind", None)
    if callable(reader):
        bars = list(reader(("bar", "bar_correction"), limit=1, newest_first=True))
    else:
        try:
            bars = [row for row in log.tail(since=0) if row.kind in {"bar", "bar_correction"}][-1:]
        except (AttributeError, TypeError):
            bars = []
    last_bar_at = _bar_time(bars[0]) if bars else None
    bar_age = _age(last_bar_at, local)
    tick_age = _age(receiver.get("kite_last_tick_at"), local)
    kite_value = str(receiver.get("kite", receiver.get("kite_token", ""))).casefold()
    token_ok = kite_value in {"valid", "ok", "ready", "authenticated", "connected"}
    ws_ok = str(receiver.get("kite_ws", "")).casefold() in {"connected", "on", "running", "ok"}
    engine_running = str(engine.get("state", "")).casefold() == "running"
    try:
        cursor = int(engine.get("cursor", engine.get("last_seq", 0)) or 0)
        if callable(getattr(log, "max_seq", None)):
            maximum = log.max_seq()
        else:
            try:
                all_rows = log.tail(since=0)
            except TypeError:
                all_rows = log.tail()
            maximum = max((int(row.seq) for row in all_rows), default=0)
        lag = max(0, int(maximum) - cursor)
    except (TypeError, ValueError):
        lag = 0
    try:
        gap_reader = getattr(log, "gap_rows", None)
        fallback_gaps = len(gap_reader(status="open")) if callable(gap_reader) else 0
        gaps = int(receiver.get("gaps_open", fallback_gaps) or 0)
    except (TypeError, ValueError):
        gaps = 0
    worker_error = api.get("worker_last_error")
    worker_ok = not worker_error and str(api.get("state", "running")).casefold() == "running"
    if disk_free_gb is None:
        try:
            disk_free_gb = shutil.disk_usage(disk_root).free / (1024**3)
        except OSError:
            disk_free_gb = 0.0

    checks: list[tuple[str, str]] = []
    if market_hours and not token_ok:
        checks.append(("red", "Kite token is not valid"))
    if market_hours and (not ws_ok or tick_age is None or tick_age >= 60):
        checks.append(("red", "Kite live ticks are missing or stale"))
    if market_hours and (bar_age is None or bar_age >= 120):
        checks.append(("red", "No fresh 1-minute bars"))
    if not engine_running:
        checks.append(("red" if market_hours else "amber", "Engine is not running"))
    if lag > 500:
        checks.append(("amber", f"Engine cursor is {lag} events behind"))
    if str(receiver.get("source_active", "")).casefold() == "cloud":
        checks.append(("amber", "Receiver is using the cloud fallback instead of Kite"))
    if gaps:
        checks.append(("amber", f"{gaps} bar gaps are open"))
    if not worker_ok:
        checks.append(("amber", f"API worker failed: {worker_error or 'not running'}"))
    if disk_free_gb <= 20:
        checks.append(("red", f"H: free space is {disk_free_gb:.1f} GB"))
    if not checks:
        checks.append(("green", "All live readiness checks are green"))
    rank = {"green": 0, "amber": 1, "red": 2}
    worst = max(checks, key=lambda item: rank[item[0]])
    return {
        "status": worst[0],
        "state": "ready" if worst[0] == "green" else "degraded" if worst[0] == "amber" else "not_ready",
        "message": worst[1],
        "reasons": [{"status": colour, "message": message} for colour, message in checks],
        "updated_at": local.isoformat(),
        "facts": {"market_hours": market_hours, "bar_age_seconds": bar_age,
                  "kite_tick_age_seconds": tick_age, "engine_cursor_lag": lag,
                  "gaps_open": gaps, "disk_free_gb": round(disk_free_gb, 2),
                  "source_active": receiver.get("source_active", "none"),
                  "kite": receiver.get("kite", "unknown"), "kite_ws": receiver.get("kite_ws", "off")},
    }


def append_uptime(directory: Path, now: datetime, status: str) -> None:
    local = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{local.date().isoformat()}.log"
    with target.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"time": local.isoformat(), "status": status}, separators=(",", ":")) + "\n")


def uptime_availability(directory: Path, today: date) -> list[dict[str, Any]]:
    output = []
    for offset in range(7):
        day = today - timedelta(days=offset)
        samples = good = 0
        try:
            lines = (directory / f"{day.isoformat()}.log").read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                row = json.loads(line)
                stamp = datetime.fromisoformat(str(row["time"])).astimezone(IST)
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                continue
            if time(9, 0) <= stamp.time() <= time(15, 45):
                samples += 1
                good += str(row.get("status")) == "ok"
        output.append({"date": day.isoformat(), "samples": samples,
                       "availability_pct": None if not samples else round(100 * good / samples, 2)})
    return output


def _status_rows(log: Any) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    reader = getattr(log, "process_status_events", None)
    if callable(reader):
        events = reader()
    else:
        by_kind = getattr(log, "by_kind", None)
        if callable(by_kind):
            events = by_kind(("process_status",))
        else:
            try:
                source = log.tail(since=0)
            except TypeError:
                source = log.tail()
            events = [row for row in source if row.kind == "process_status"]
    for event in events:
        process = str(event.payload.get("process", ""))
        payload = event.payload.get("payload")
        if isinstance(payload, Mapping) and not process.startswith("supervisor:"):
            rows[process] = dict(payload)
    return rows


def _bar_time(event: Event) -> Any:
    payload = event.payload.get("after") if event.kind == "bar_correction" else event.payload.get("bar")
    return payload.get("minute_start") if isinstance(payload, Mapping) else event.created_at


def _age(value: Any, now: datetime) -> int | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        stamp = stamp.replace(tzinfo=IST) if stamp.tzinfo is None else stamp.astimezone(IST)
        return max(0, int((now - stamp).total_seconds()))
    except (TypeError, ValueError):
        return None


__all__ = ["HourlyStorageProbe", "SingleFlightCache", "append_uptime", "live_readiness", "uptime_availability"]

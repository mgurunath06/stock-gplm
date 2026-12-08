"""Oracle reconciled-bar receiver for the Phase 2 PC process split."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import threading
from typing import Any
from zoneinfo import ZoneInfo

from .cloud_link import HOST, SSH, Stream
from .eventlog import EventLog


IST = ZoneInfo("Asia/Kolkata")
AUTH_REFUSED_EXIT = 78
RESTART_REQUIRED_EXIT = 75


def _minute_start(value: str) -> str:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    local = parsed.replace(tzinfo=IST) if parsed.tzinfo is None else parsed.astimezone(IST)
    return local.replace(second=0, microsecond=0).isoformat()


def control_home() -> Path:
    appdata = os.environ.get("APPDATA")
    return (Path(appdata) if appdata else Path.home() / "AppData" / "Roaming") / "stock-gplm"


def event_log_path() -> Path:
    return control_home() / "supervisor-events.sqlite3"


def append_reconciled_line(log: EventLog, line: str, *, now: Callable[[], datetime] | None = None) -> int | None:
    """Validate one S16 JSON line and append its provider provenance to the ledger."""

    row = json.loads(line)
    required = ("s", "t", "o", "h", "l", "c", "v")
    missing = [name for name in required if name not in row]
    if missing:
        raise ValueError(f"reconciled bar missing: {', '.join(missing)}")
    source = str(row.get("source") or "legacy")
    if source not in {"stream", "rest", "kite", "legacy"}:
        raise ValueError(f"invalid reconciled source: {source}")
    clock = now or (lambda: datetime.now(IST))
    retrieved_at = str(row.get("retrieved_at") or row.get("built_at") or clock().isoformat())
    return log.append_bar(
        symbol=str(row["s"]), minute_start=_minute_start(str(row["t"])), timeframe="1m",
        open=float(row["o"]), high=float(row["h"]), low=float(row["l"]),
        close=float(row["c"]), volume=float(row["v"]), source=source,
        retrieved_at=retrieved_at, patch_reason=row.get("patch_reason"),
    )


def auth_refused(result: subprocess.CompletedProcess[Any]) -> bool:
    text = (result.stderr or b"") if isinstance(result.stderr, bytes) else str(result.stderr or "")
    if isinstance(text, bytes):
        text = text.decode(errors="replace")
    lowered = text.casefold()
    return result.returncode != 0 and any(
        marker in lowered for marker in ("permission denied", "authentication failed", "publickey")
    )


class ReceiverFeedManager:
    """Arbitrate completed bars in Kite, cloud, then REST priority order."""

    def __init__(
        self,
        log: EventLog,
        watchlist_path: Path,
        *,
        clock: Callable[[], datetime] | None = None,
        kite_feed: Any | None = None,
        rest_feed: Any | None = None,
        cfg: Mapping[str, Any] | None = None,
    ) -> None:
        from .kite_live import KiteLiveFeed
        from .kite_ticker import KiteCandleFeed

        self.log = log
        self.clock = clock or (lambda: datetime.now(IST))
        self.rest_feed = rest_feed or KiteLiveFeed(log, watchlist_path, cfg=cfg, clock=self.clock)
        self.kite_feed = kite_feed or KiteCandleFeed(
            watchlist_path, self.on_kite_candle, cfg=cfg, clock=self.clock,
        )
        if kite_feed is not None and hasattr(kite_feed, "on_candle"):
            kite_feed.on_candle = self.on_kite_candle
        self.cloud_last_line_at: datetime | None = None
        self.last_bar_at: datetime | None = None
        self._cloud_buffer: dict[tuple[str, str], tuple[datetime, str]] = {}
        self._lock = threading.RLock()

    def start(self) -> None:
        start = getattr(self.kite_feed, "start", None)
        if callable(start):
            start()

    def stop(self) -> None:
        stop = getattr(self.kite_feed, "stop", None)
        if callable(stop):
            stop()

    @property
    def restart_required(self) -> bool:
        return bool(getattr(self.kite_feed, "restart_required", False))

    def on_kite_candle(self, candle: Mapping[str, Any]) -> int | None:
        with self._lock:
            symbol, minute = str(candle["s"]), _minute_start(str(candle["t"]))
            if self.log.has_bar(symbol, "1m", minute):
                return None
            row = dict(candle)
            row["t"], row["source"] = minute, "kite"
            seq = append_reconciled_line(self.log, json.dumps(row), now=self.clock)
            if seq is not None:
                self.last_bar_at = self._now()
            return seq

    def on_cloud_line(self, line: str) -> int | None:
        with self._lock:
            now = self._now()
            row = json.loads(line)
            symbol, minute_text = str(row["s"]), _minute_start(str(row["t"]))
            self.cloud_last_line_at = now
            if self.log.has_bar(symbol, "1m", minute_text):
                return None
            if self.kite_feed.healthy(now):
                minute = self._parse(minute_text)
                self._cloud_buffer[(symbol, minute_text)] = (minute, line)
                self._flush_cloud(now)
                return None
            seq = append_reconciled_line(self.log, line, now=self.clock)
            if seq is not None:
                self.last_bar_at = now
            return seq

    def tick(self, cloud_last_line_at: datetime | None = None) -> dict[str, Any]:
        poll = getattr(self.kite_feed, "poll", None)
        if callable(poll):
            poll()
        with self._lock:
            now = self._now()
            self._flush_cloud(now)
            if cloud_last_line_at is not None:
                self.cloud_last_line_at = self._local(cloud_last_line_at)
            rest_cloud_at = self.cloud_last_line_at
        rest_status = self.rest_feed.tick(rest_cloud_at)
        with self._lock:
            now = self._now()
            kite_healthy = bool(self.kite_feed.healthy(now))
            cloud_healthy = bool(
                self.cloud_last_line_at and now - self.cloud_last_line_at <= timedelta(seconds=90)
            )
            latest = self.log.latest_of_kind("bar")
            if latest is not None:
                self.last_bar_at = self._parse(latest.created_at)
            return {
                "source_active": "kite" if kite_healthy else ("cloud" if cloud_healthy else "none"),
                "kite_ws": str(getattr(self.kite_feed, "ws_status", "off")),
                "kite_last_tick_at": getattr(self.kite_feed, "last_tick_iso", None),
                "cloud_last_line_at": self.cloud_last_line_at.isoformat() if self.cloud_last_line_at else None,
                "kite": rest_status.get("kite", "needs_login"),
                "gaps_open": rest_status.get("gaps_open", 0),
                "last_bar_at": self.last_bar_at.isoformat() if self.last_bar_at else None,
                "restart_required": self.restart_required,
            }

    def _flush_cloud(self, now: datetime) -> None:
        for key, (minute, line) in list(self._cloud_buffer.items()):
            close = minute + timedelta(minutes=1)
            if now - close > timedelta(minutes=5):
                self._cloud_buffer.pop(key, None)
            elif now >= close + timedelta(seconds=45):
                symbol = key[0]
                if not self.log.has_bar(symbol, "1m", minute.isoformat()):
                    seq = append_reconciled_line(self.log, line, now=self.clock)
                    if seq is not None:
                        self.last_bar_at = now
                self._cloud_buffer.pop(key, None)

    def _now(self) -> datetime:
        return self._local(self.clock())

    @staticmethod
    def _local(value: datetime) -> datetime:
        return value.replace(tzinfo=IST) if value.tzinfo is None else value.astimezone(IST)

    @classmethod
    def _parse(cls, value: str) -> datetime:
        return cls._local(datetime.fromisoformat(value.replace("Z", "+00:00")))


def run_receiver(
    log: EventLog,
    *,
    day: str | None = None,
    stream_factory: Callable[[str, Callable[[str], None]], Any] = Stream,
    clock: Callable[[], datetime] | None = None,
    poll_seconds: float = 10.0,
    rollover_time: str = "08:40",
    stop_event: threading.Event | None = None,
    feed_manager: Any | None = None,
) -> int:
    clock = clock or (lambda: datetime.now(IST))
    stop_event = stop_event or threading.Event()
    rollover_at = datetime.strptime(rollover_time, "%H:%M").time()

    def ist_now() -> datetime:
        current = clock()
        return current.replace(tzinfo=IST) if current.tzinfo is None else current.astimezone(IST)

    session = day or ist_now().date().isoformat()
    if feed_manager is None and isinstance(log, EventLog):
        feed_manager = ReceiverFeedManager(
            log, Path(__file__).resolve().parents[3] / "deploy" / "oracle" / "live" / "watchlist.txt",
            clock=ist_now,
        )
    cloud_last_line_at: datetime | None = None
    last_bar_at: datetime | None = None
    feed_status: dict[str, Any] = {
        "source_active": "none", "kite_ws": "off", "kite_last_tick_at": None,
        "cloud_last_line_at": None, "kite": "needs_login", "gaps_open": 0,
    }
    start_feed = getattr(feed_manager, "start", None)
    if callable(start_feed):
        start_feed()

    def start_stream(stream_session: str) -> tuple[Any, threading.Thread]:
        line_count = 0

        def on_line(line: str) -> None:
            nonlocal line_count, cloud_last_line_at, last_bar_at
            manager_line = getattr(feed_manager, "on_cloud_line", None)
            seq = manager_line(line) if callable(manager_line) else append_reconciled_line(log, line)
            line_count += 1
            cloud_last_line_at = ist_now()
            if seq is not None:
                last_bar_at = cloud_last_line_at
            if stream_session == session:
                kite_feed = getattr(feed_manager, "kite_feed", None)
                healthy = getattr(kite_feed, "healthy", None)
                source_active = "kite" if callable(healthy) and healthy(cloud_last_line_at) else "cloud"
                log.set_process_status("receiver", {
                    "state": "running", "session": stream_session, "lines": line_count, "last_bar_seq": seq,
                    **feed_status, "source_active": source_active,
                    "cloud_last_line_at": cloud_last_line_at.isoformat(), "last_bar_at": last_bar_at.isoformat(),
                })

        status = {"state": "connecting", "session": stream_session, "lines": 0}
        if feed_manager is not None:
            status.update(feed_status, last_bar_at=last_bar_at.isoformat() if last_bar_at else None)
        log.set_process_status("receiver", status)
        stream = stream_factory(f"~/gplm-live/data/{stream_session}/bars.jsonl", on_line)
        thread = threading.Thread(target=stream.run, daemon=True, name=f"receiver-{stream_session}")
        thread.start()
        return stream, thread

    stream, thread = start_stream(session)
    try:
        while not stop_event.wait(poll_seconds):
            current = ist_now()
            if feed_manager is not None:
                try:
                    feed_status = feed_manager.tick(cloud_last_line_at)
                except Exception:
                    feed_status = {**feed_status, "kite": "error"}
                latest = log.latest_of_kind("bar")
                if latest is not None:
                    last_bar_at = datetime.fromisoformat(latest.created_at)
                log.set_process_status("receiver", {
                    "state": "running", "session": session, **feed_status,
                    "last_bar_at": last_bar_at.isoformat() if last_bar_at else None,
                })
                if bool(feed_status.get("restart_required")) or bool(
                    getattr(feed_manager, "restart_required", False)
                ):
                    return RESTART_REQUIRED_EXIT
            new_session = current.date().isoformat()
            if day is not None or new_session <= session or current.time() < rollover_at:
                continue
            return RESTART_REQUIRED_EXIT
    finally:
        stream.stop()
        thread.join(timeout=5.0)
        stop_feed = getattr(feed_manager, "stop", None)
        if callable(stop_feed):
            stop_feed()
    return 0


def main() -> int:
    probe = subprocess.run(
        SSH + ["true"], stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=False,
    )
    with EventLog(event_log_path()) as log:
        if auth_refused(probe):
            log.set_process_status("receiver", {
                "state": "needs_owner", "host": HOST, "error": "Oracle SSH authentication refused",
            })
            return AUTH_REFUSED_EXIT
        return run_receiver(log)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "AUTH_REFUSED_EXIT", "RESTART_REQUIRED_EXIT", "ReceiverFeedManager", "append_reconciled_line", "auth_refused",
    "event_log_path", "run_receiver",
]

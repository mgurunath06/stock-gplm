"""Oracle reconciled-bar receiver for the Phase 2 PC process split."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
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
    if source not in {"stream", "rest", "legacy"}:
        raise ValueError(f"invalid reconciled source: {source}")
    clock = now or (lambda: datetime.now(IST))
    retrieved_at = str(row.get("retrieved_at") or row.get("built_at") or clock().isoformat())
    return log.append_bar(
        symbol=str(row["s"]), minute_start=str(row["t"]), timeframe="1m",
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


def run_receiver(
    log: EventLog,
    *,
    day: str | None = None,
    stream_factory: Callable[[str, Callable[[str], None]], Any] = Stream,
    clock: Callable[[], datetime] | None = None,
    poll_seconds: float = 30.0,
    rollover_time: str = "08:40",
    stop_event: threading.Event | None = None,
    feed_manager: Any | None = None,
) -> None:
    clock = clock or (lambda: datetime.now(IST))
    stop_event = stop_event or threading.Event()
    rollover_at = datetime.strptime(rollover_time, "%H:%M").time()

    def ist_now() -> datetime:
        current = clock()
        return current.replace(tzinfo=IST) if current.tzinfo is None else current.astimezone(IST)

    session = day or ist_now().date().isoformat()
    if feed_manager is None and isinstance(log, EventLog):
        from .kite_live import KiteLiveFeed

        feed_manager = KiteLiveFeed(
            log, Path(__file__).resolve().parents[3] / "deploy" / "oracle" / "live" / "watchlist.txt",
            clock=ist_now,
        )
    cloud_last_line_at: datetime | None = None
    last_bar_at: datetime | None = None
    feed_status: dict[str, Any] = {
        "source_active": "none", "cloud_last_line_at": None, "kite": "needs_login", "gaps_open": 0,
    }

    def start_stream(stream_session: str) -> tuple[Any, threading.Thread]:
        line_count = 0

        def on_line(line: str) -> None:
            nonlocal line_count, cloud_last_line_at, last_bar_at
            seq = append_reconciled_line(log, line)
            line_count += 1
            cloud_last_line_at = last_bar_at = ist_now()
            if stream_session == session:
                log.set_process_status("receiver", {
                    "state": "running", "session": stream_session, "lines": line_count, "last_bar_seq": seq,
                    **feed_status, "source_active": "cloud",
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
            new_session = current.date().isoformat()
            if day is not None or new_session <= session or current.time() < rollover_at:
                continue
            stream.stop()
            thread.join(timeout=5.0)
            session = new_session
            stream, thread = start_stream(session)
    finally:
        stream.stop()
        thread.join(timeout=5.0)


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
        run_receiver(log)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["AUTH_REFUSED_EXIT", "append_reconciled_line", "auth_refused", "event_log_path", "run_receiver"]

"""Oracle reconciled-bar receiver for the Phase 2 PC process split."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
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
) -> None:
    session = day or datetime.now(IST).date().isoformat()
    lines = 0

    def on_line(line: str) -> None:
        nonlocal lines
        seq = append_reconciled_line(log, line)
        lines += 1
        log.set_process_status("receiver", {
            "state": "running", "session": session, "lines": lines, "last_bar_seq": seq,
        })

    log.set_process_status("receiver", {"state": "connecting", "session": session, "lines": 0})
    stream_factory(f"~/gplm-live/data/{session}/bars.jsonl", on_line).run()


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

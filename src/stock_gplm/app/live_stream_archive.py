"""Durable minute sessions built from the reconciler's append-only output.

The archive journals ``bars.jsonl`` lines, applies corrections by keeping the
newest line for each symbol/minute, and publishes only after the session is
closed.  Incomplete sessions remain journal-only so the historical download is
still the fallback.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import threading
from datetime import datetime, time as datetime_time, timedelta, timezone
from pathlib import Path
from typing import Any

IST = timezone(timedelta(hours=5, minutes=30))
SYMBOL = re.compile(r"[A-Z0-9&_.-]{1,40}")
EXPECTED = tuple(f"{m // 60:02d}:{m % 60:02d}" for m in range(9 * 60 + 15, 15 * 60 + 30))


def _number(value: Any) -> str:
    number = float(value)
    if not (number == number and abs(number) != float("inf")):
        raise ValueError("non-finite live value")
    return f"{number:.10f}".rstrip("0").rstrip(".")


class LiveStreamArchive:
    """Journal reconciled bars and publish complete immutable derived sessions."""

    def __init__(self, root: Path, audit: Path, *, settle_seconds: float = 90.0):
        self.root, self.audit = Path(root), Path(audit)
        self.journal_root = self.root / "_journal"
        self.settle_seconds = max(0.0, float(settle_seconds))
        self.lock = threading.RLock()
        self.bars: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
        self.reported_incomplete: set[tuple[str, str]] = set()
        self.timers: dict[str, threading.Timer] = {}

    def _event(self, event: str, **detail: Any) -> None:
        self.audit.parent.mkdir(parents=True, exist_ok=True)
        row = {"event": event, "at": datetime.now(timezone.utc).isoformat(), **detail}
        with self.audit.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def accept(self, bar: dict[str, Any], *, schedule_close: bool = True) -> None:
        """Accept one reconciled line; the newest symbol/minute line wins."""

        symbol = str(bar.get("s", "")).strip().upper().removesuffix("-EQ")
        stamp = str(bar.get("t", ""))
        if not SYMBOL.fullmatch(symbol) or len(stamp) != 16:
            raise ValueError("invalid reconciled symbol or timestamp")
        session, clock = stamp[:10], stamp[11:]
        datetime.fromisoformat(session)
        if clock not in EXPECTED:
            return
        if "source" not in bar:
            # Switch-over (SPECS: raw vs reconciled): lines from the old REST-polling collector carry no
            # provenance; accept them as "legacy" until Oracle runs the S16 reconciler.
            bar = {**bar, "source": "legacy", "retrieved_at": None, "patch_reason": None}
        source = str(bar.get("source", ""))
        if source not in {"stream", "rest", "legacy"}:
            raise ValueError("reconciled bar requires stream/rest source")
        if "retrieved_at" not in bar or "patch_reason" not in bar:
            raise ValueError("reconciled bar requires retrieval and patch provenance")
        clean = {"s": symbol, "t": stamp, "o": float(bar["o"]), "h": float(bar["h"]),
                 "l": float(bar["l"]), "c": float(bar["c"]), "v": float(bar.get("v", 0)),
                 "vwap": float(bar.get("vwap", bar["c"])), "source": source,
                 "retrieved_at": str(bar["retrieved_at"]), "patch_reason": bar.get("patch_reason")}
        if bar.get("record_type") is not None:
            clean["record_type"] = str(bar["record_type"])
        if not clean["l"] <= min(clean["o"], clean["c"]) <= max(clean["o"], clean["c"]) <= clean["h"]:
            raise ValueError("reconciled OHLC inconsistency")
        key = (symbol, session)
        with self.lock:
            rows = self.bars.setdefault(key, {})
            rows[stamp] = clean
            path = self.journal_root / session / f"{symbol}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(clean, sort_keys=True, separators=(",", ":")) + "\n")
                stream.flush()
            if schedule_close and (clock == EXPECTED[-1] or session in self.timers):
                self._schedule_close(session)

    def _schedule_close(self, session: str) -> None:
        """Settle after market close and restart the quiet period on corrections."""

        old = self.timers.pop(session, None)
        if old is not None:
            old.cancel()
        now_ist = datetime.now(IST)
        close = datetime.combine(datetime.fromisoformat(session).date(), datetime_time(15, 30), IST)
        delay = max(self.settle_seconds, (close - now_ist).total_seconds() + self.settle_seconds)
        timer = threading.Timer(delay, self.close_session, args=(session,))
        timer.daemon = True
        self.timers[session] = timer
        timer.start()

    def load_reconciled(self, path: Path, *, close: bool = True) -> list[str]:
        """Replay a closed ``bars.jsonl`` and publish its complete sessions."""

        path = Path(path)
        if path.name != "bars.jsonl":
            raise ValueError("archive input must be reconciled bars.jsonl")
        sessions: set[str] = set()
        with path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                    sessions.add(str(row["t"])[:10])
                    self.accept(row, schedule_close=False)
                except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                    raise ValueError(f"invalid reconciled bar at {path}:{line_number}") from exc
        if close:
            for session in sorted(sessions):
                self.close_session(session)
        return sorted(sessions)

    def close_session(self, session: str) -> bool:
        """Publish complete symbol sessions after reconciliation has settled."""

        with self.lock:
            timer = self.timers.pop(session, None)
            if timer is not None and timer is not threading.current_thread():
                timer.cancel()
            keys = sorted(key for key in self.bars if key[1] == session)
            results = [self.publish(symbol, day) for symbol, day in keys]
            return bool(results) and all(results)

    def publish(self, symbol: str, session: str) -> bool:
        key = (symbol, session)
        rows = self.bars.get(key, {})
        clocks = tuple(sorted(stamp[11:] for stamp in rows))
        if clocks != EXPECTED:
            if key not in self.reported_incomplete:
                self.reported_incomplete.add(key)
                missing = sorted(set(EXPECTED) - set(clocks))
                self._event("LIVE_STREAM_SESSION_INCOMPLETE", symbol=symbol, session=session,
                            received=len(rows), missing=missing[:30])
            return False
        ordered = [rows[stamp] for stamp in sorted(rows)]
        volumes: list[int] = []
        running = 0
        minimum = 0
        for bar in ordered:
            volume = float(bar["v"])
            if not volume.is_integer():
                self._event("LIVE_STREAM_SESSION_REJECTED", symbol=symbol, session=session,
                            reason="non-integral interval volume", timestamp=bar["t"])
                return False
            volumes.append(int(volume))
            running += int(volume)
            minimum = min(minimum, running)
        # The reconciler carries interval volume, not the provider's pre-open
        # cumulative baseline.  Preserve every interval delta while choosing the
        # smallest baseline that keeps the strict Shoonya field unsigned.
        records, cumulative = [], -minimum
        for stamp, volume in zip(sorted(rows), volumes, strict=True):
            bar = rows[stamp]
            cumulative += volume
            local = datetime.fromisoformat(stamp).replace(tzinfo=IST)
            records.append({
                "stat": "Ok", "time": local.strftime("%d-%m-%Y %H:%M:%S"),
                "ssboe": str(int(local.timestamp())), "into": _number(bar["o"]),
                "inth": _number(bar["h"]), "intl": _number(bar["l"]), "intc": _number(bar["c"]),
                "intvwap": _number(bar["vwap"]), "intv": str(volume), "intoi": "0",
                "v": str(cumulative), "oi": "0",
            })
        records.reverse()
        payload = gzip.compress(json.dumps(records, separators=(",", ":")).encode(), mtime=0)
        digest = hashlib.sha256(payload).hexdigest()
        target = self.root / f"{symbol}-EQ" / f"{session}.json.gz"
        provenance_rows = [{"time": stamp, "source": rows[stamp]["source"],
                            "retrieved_at": rows[stamp]["retrieved_at"],
                            "patch_reason": rows[stamp].get("patch_reason"),
                            "record_type": rows[stamp].get("record_type", "bar")}
                           for stamp in sorted(rows)]
        provenance = gzip.compress(json.dumps(provenance_rows, separators=(",", ":")).encode(), mtime=0)
        meta = json.dumps({
            "source": "shoonya", "symbol": f"{symbol}-EQ", "token": "RECONCILED_LIVE_STREAM",
            "session_date": session, "session_type": "REGULAR",
            "quality_status": "DERIVED_RECONCILED_STREAM_COMPLETE", "expected_start": "09:15",
            "expected_end": "15:30", "sha256_compressed": digest, "records": len(records),
            "fetched_at_utc": f"{session}T10:00:00+00:00",
        }, sort_keys=True, separators=(",", ":")).encode()
        marker = json.dumps({
            "status": "COMPLETE", "file": target.name, "bytes": len(payload), "records": len(records),
            "sha256": digest, "quality_status": "DERIVED_RECONCILED_STREAM_COMPLETE",
            "published_at_utc": f"{session}T10:00:00+00:00",
        }, sort_keys=True, separators=(",", ":")).encode()
        components = [(target, payload), (target.with_name(f"{session}.provenance.json.gz"), provenance),
                      (target.with_name(f"{session}.meta.json"), meta),
                      (Path(f"{target}.done"), marker)]
        target.parent.mkdir(parents=True, exist_ok=True)
        for path, data in components:
            if path.exists():
                if path.read_bytes() != data:
                    self._event("LIVE_STREAM_PUBLICATION_CONFLICT", symbol=symbol, session=session, file=str(path))
                    return False
                continue
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            tmp.write_bytes(data)
            try:
                os.link(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
        self._event("LIVE_STREAM_SESSION_PUBLISHED", symbol=symbol, session=session, records=len(records),
                    payload=str(target), sha256=digest)
        return True

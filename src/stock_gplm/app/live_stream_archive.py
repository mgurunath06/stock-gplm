"""Durable, derived minute sessions built only from the received live stream.

The archive is deliberately separate from provider raw data.  A symbol/session is
published only when every regular NSE minute (09:15 through 15:29) was received
exactly once with consistent OHLCV.  Incomplete or conflicting streams remain an
audited journal and must fall back to the normal historical provider download.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import threading
from datetime import datetime, timedelta, timezone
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
    """Journal live bars and publish complete immutable derived session triplets."""

    def __init__(self, root: Path, audit: Path):
        self.root, self.audit = Path(root), Path(audit)
        self.journal_root = self.root / "_journal"
        self.lock = threading.RLock()
        self.bars: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
        self.conflicts: set[tuple[str, str]] = set()
        self.reported_incomplete: set[tuple[str, str]] = set()

    def _event(self, event: str, **detail: Any) -> None:
        self.audit.parent.mkdir(parents=True, exist_ok=True)
        row = {"event": event, "at": datetime.now(timezone.utc).isoformat(), **detail}
        with self.audit.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def accept(self, bar: dict[str, Any]) -> None:
        symbol = str(bar.get("s", "")).strip().upper().removesuffix("-EQ")
        stamp = str(bar.get("t", ""))
        if not SYMBOL.fullmatch(symbol) or len(stamp) != 16:
            raise ValueError("invalid live symbol or timestamp")
        session, clock = stamp[:10], stamp[11:]
        datetime.fromisoformat(session)
        if clock not in EXPECTED:
            return
        clean = {"s": symbol, "t": stamp, "o": float(bar["o"]), "h": float(bar["h"]),
                 "l": float(bar["l"]), "c": float(bar["c"]), "v": float(bar.get("v", 0)),
                 "vwap": float(bar.get("vwap", 0))}
        if not clean["l"] <= min(clean["o"], clean["c"]) <= max(clean["o"], clean["c"]) <= clean["h"]:
            raise ValueError("live OHLC inconsistency")
        key = (symbol, session)
        with self.lock:
            rows = self.bars.setdefault(key, {})
            old = rows.get(stamp)
            if old is not None:
                if old != clean:
                    self.conflicts.add(key)
                    self._event("LIVE_STREAM_CONFLICT", symbol=symbol, session=session, timestamp=stamp)
                return
            rows[stamp] = clean
            path = self.journal_root / session / f"{symbol}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(clean, sort_keys=True, separators=(",", ":")) + "\n")
                stream.flush()
            if clock == EXPECTED[-1]:
                self.publish(symbol, session)

    def publish(self, symbol: str, session: str) -> bool:
        key = (symbol, session)
        rows = self.bars.get(key, {})
        clocks = tuple(sorted(stamp[11:] for stamp in rows))
        if key in self.conflicts or clocks != EXPECTED:
            if key not in self.reported_incomplete:
                self.reported_incomplete.add(key)
                missing = sorted(set(EXPECTED) - set(clocks))
                self._event("LIVE_STREAM_SESSION_INCOMPLETE", symbol=symbol, session=session,
                            received=len(rows), missing=missing[:30], conflicts=key in self.conflicts)
            return False
        records, cumulative = [], 0
        for stamp in sorted(rows):
            bar = rows[stamp]
            volume = float(bar["v"])
            if not volume.is_integer():
                self._event("LIVE_STREAM_SESSION_REJECTED", symbol=symbol, session=session,
                            reason="non-integral interval volume", timestamp=stamp)
                return False
            cumulative += int(volume)
            local = datetime.fromisoformat(stamp).replace(tzinfo=IST)
            records.append({
                "stat": "Ok", "time": local.strftime("%d-%m-%Y %H:%M:%S"),
                "ssboe": str(int(local.timestamp())), "into": _number(bar["o"]),
                "inth": _number(bar["h"]), "intl": _number(bar["l"]), "intc": _number(bar["c"]),
                "intvwap": _number(bar["vwap"]), "intv": str(int(volume)), "intoi": "0",
                "v": str(cumulative), "oi": "0",
            })
        records.reverse()
        payload = gzip.compress(json.dumps(records, separators=(",", ":")).encode(), mtime=0)
        digest = hashlib.sha256(payload).hexdigest()
        target = self.root / f"{symbol}-EQ" / f"{session}.json.gz"
        meta = json.dumps({
            "source": "shoonya", "symbol": f"{symbol}-EQ", "token": "LIVE_STREAM",
            "session_date": session, "session_type": "REGULAR",
            "quality_status": "DERIVED_LIVE_STREAM_COMPLETE", "expected_start": "09:15",
            "expected_end": "15:30", "sha256_compressed": digest, "records": len(records),
            "fetched_at_utc": f"{session}T10:00:00+00:00",
        }, sort_keys=True, separators=(",", ":")).encode()
        marker = json.dumps({
            "status": "COMPLETE", "file": target.name, "bytes": len(payload), "records": len(records),
            "sha256": digest, "quality_status": "DERIVED_LIVE_STREAM_COMPLETE",
            "published_at_utc": f"{session}T10:00:00+00:00",
        }, sort_keys=True, separators=(",", ":")).encode()
        components = [(target, payload), (target.with_name(f"{session}.meta.json"), meta),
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

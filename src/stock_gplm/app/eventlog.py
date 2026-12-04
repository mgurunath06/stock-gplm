"""Shared SQLite event ledger for the Stock GPLM PC processes.

The ledger is deliberately small and uses only the Python standard library.  A
process owns one :class:`EventLog` connection; SQLite WAL mode coordinates that
writer with the other process writers and readers.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, time
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, TypeVar
from zoneinfo import ZoneInfo


_IST = ZoneInfo("Asia/Kolkata")
_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class Bar:
    symbol: str
    minute_start: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    source: str
    retrieved_at: str
    timeframe: str = "1m"
    patch_reason: str | None = None


@dataclass(frozen=True, slots=True)
class Signal:
    strategy: str
    version: str
    symbol: str
    timeframe: str
    bar_time: str
    payload: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class Event:
    seq: int
    kind: str
    created_at: str
    payload: Mapping[str, Any]

    @property
    def event_type(self) -> str:
        """Compatibility name for callers that prefer ``event_type``."""

        return self.kind

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)


class EventLog:
    """A connection to the shared operational ledger.

    Create one instance per process.  The connection may be used as a context
    manager and is safe to open concurrently with instances in other processes.
    """

    def __init__(self, path: str | Path, *, busy_timeout_ms: int = 5_000) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # The API serves requests on several threads (ThreadingHTTPServer); one
        # connection is shared and every public method holds this lock, so a
        # multi-statement write is never interleaved with another thread's call.
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(
            self.path,
            timeout=busy_timeout_ms / 1_000,
            isolation_level=None,
            check_same_thread=False,
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._connection.execute("PRAGMA synchronous = NORMAL")
        self._create_schema()

    def __enter__(self) -> EventLog:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._connection.close()

    def _create_schema(self) -> None:
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS bars (
                id INTEGER PRIMARY KEY,
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                minute_start TEXT NOT NULL,
                source TEXT NOT NULL,
                version INTEGER NOT NULL,
                is_current INTEGER NOT NULL CHECK (is_current IN (0, 1)),
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL NOT NULL,
                retrieved_at TEXT NOT NULL,
                patch_reason TEXT,
                UNIQUE (symbol, timeframe, minute_start, source, version)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS bars_one_current
                ON bars(symbol, timeframe, minute_start, source)
                WHERE is_current = 1;

            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY,
                strategy TEXT NOT NULL,
                version TEXT NOT NULL,
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                bar_time TEXT NOT NULL,
                payload TEXT NOT NULL,
                UNIQUE (strategy, version, symbol, timeframe, bar_time)
            );
            CREATE TABLE IF NOT EXISTS traces (
                trace_key TEXT PRIMARY KEY,
                signal_id INTEGER,
                payload TEXT NOT NULL,
                FOREIGN KEY (signal_id) REFERENCES signals(id)
            );
            CREATE TABLE IF NOT EXISTS outcomes (
                outcome_key TEXT PRIMARY KEY,
                signal_id INTEGER,
                payload TEXT NOT NULL,
                FOREIGN KEY (signal_id) REFERENCES signals(id)
            );
            CREATE TABLE IF NOT EXISTS notes (
                note_key TEXT PRIMARY KEY,
                payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS alerts (
                alert_key TEXT PRIMARY KEY,
                payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS process_status (
                process TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                created_at TEXT NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_events_kind_created_at
                ON events(kind, created_at);
            CREATE INDEX IF NOT EXISTS idx_events_created_at
                ON events(created_at);
            """
        )

    def append_bar(self, bar: Bar | Mapping[str, Any] | None = None, /, **values: Any) -> int | None:
        """Append a bar and return its event sequence, or ``None`` for a duplicate.

        The frozen event-log key includes source.  An ordinary conflicting row
        keeps the current version and emits ``bar_conflict``.  A row explicitly
        marked ``patch_reason='correction'`` becomes the new current version and
        emits ``bar_correction``.
        """

        item = _coerce_bar(bar, values)
        payload = _bar_payload(item)
        key = (item.symbol, item.timeframe, item.minute_start, item.source)
        with self._write_transaction():
            current = self._connection.execute(
                """
                SELECT * FROM bars
                WHERE symbol = ? AND timeframe = ? AND minute_start = ?
                  AND source = ? AND is_current = 1
                """,
                key,
            ).fetchone()
            if current is None:
                self._insert_bar(item, version=1)
                return self._append_event("bar", {"bar": payload})

            existing = _bar_row_payload(current)
            if existing == payload:
                return None

            if _is_correction(item.patch_reason):
                next_version = int(current["version"]) + 1
                self._connection.execute("UPDATE bars SET is_current = 0 WHERE id = ?", (current["id"],))
                self._insert_bar(item, version=next_version)
                return self._append_event(
                    "bar_correction",
                    {"before": existing, "after": payload, "version": next_version},
                )

            return self._append_event(
                "bar_conflict",
                {"first": existing, "conflicting": payload},
            )

    def _insert_bar(self, bar: Bar, *, version: int) -> None:
        self._connection.execute(
            """
            INSERT INTO bars (
                symbol, timeframe, minute_start, source, version, is_current,
                open, high, low, close, volume, retrieved_at, patch_reason
            ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                bar.symbol,
                bar.timeframe,
                bar.minute_start,
                bar.source,
                version,
                bar.open,
                bar.high,
                bar.low,
                bar.close,
                bar.volume,
                bar.retrieved_at,
                bar.patch_reason,
            ),
        )

    def append_signal(
        self,
        signal: Signal | Mapping[str, Any] | None = None,
        /,
        **values: Any,
    ) -> int | None:
        """Append an idempotent signal; conflicting duplicates keep the first."""

        item = _coerce_signal(signal, values)
        payload_json = _json(dict(item.payload))
        key = (item.strategy, item.version, item.symbol, item.timeframe, item.bar_time)
        full_payload = {**_signal_key_payload(item), "payload": dict(item.payload)}
        with self._write_transaction():
            existing = self._connection.execute(
                """
                SELECT id, payload FROM signals
                WHERE strategy = ? AND version = ? AND symbol = ?
                  AND timeframe = ? AND bar_time = ?
                """,
                key,
            ).fetchone()
            if existing is not None:
                if existing["payload"] == payload_json:
                    return None
                first = {**_signal_key_payload(item), "payload": json.loads(existing["payload"])}
                return self._append_event(
                    "signal_conflict",
                    {"first": first, "conflicting": full_payload},
                )
            self._connection.execute(
                """
                INSERT INTO signals(strategy, version, symbol, timeframe, bar_time, payload)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (*key, payload_json),
            )
            return self._append_event("signal", full_payload)

    def append_trace(self, trace_key: str, payload: Mapping[str, Any], *, signal_id: int | None = None) -> int | None:
        return self._append_keyed("traces", "trace_key", trace_key, payload, "trace", signal_id=signal_id)

    def append_outcome(
        self,
        outcome_key: str,
        payload: Mapping[str, Any],
        *,
        signal_id: int | None = None,
    ) -> int | None:
        return self._append_keyed("outcomes", "outcome_key", outcome_key, payload, "outcome", signal_id=signal_id)

    def append_note(self, note_key: str, payload: Mapping[str, Any]) -> int | None:
        return self._append_keyed("notes", "note_key", note_key, payload, "note")

    def append_alert(self, alert_key: str, payload: Mapping[str, Any]) -> int | None:
        return self._append_keyed("alerts", "alert_key", alert_key, payload, "alert")

    def set_process_status(self, process: str, payload: Mapping[str, Any], *, now: datetime | None = None) -> int | None:
        """Record a changed process status and retain the change in events."""

        payload_json = _json(dict(payload))
        updated_at = _iso(now or datetime.now(tz=_IST))
        with self._write_transaction():
            row = self._connection.execute(
                "SELECT payload FROM process_status WHERE process = ?", (process,)
            ).fetchone()
            if row is not None and row["payload"] == payload_json:
                return None
            self._connection.execute(
                """
                INSERT INTO process_status(process, payload, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(process) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at
                """,
                (process, payload_json, updated_at),
            )
            return self._append_event(
                "process_status", {"process": process, "payload": dict(payload), "updated_at": updated_at}
            )

    def _append_keyed(
        self,
        table: str,
        key_column: str,
        key: str,
        payload: Mapping[str, Any],
        kind: str,
        *,
        signal_id: int | None = None,
    ) -> int | None:
        payload_json = _json(dict(payload))
        with self._write_transaction():
            row = self._connection.execute(
                f"SELECT payload FROM {table} WHERE {key_column} = ?", (key,)
            ).fetchone()
            if row is not None:
                if row["payload"] == payload_json:
                    return None
                return self._append_event(
                    f"{kind}_conflict",
                    {"key": key, "first": json.loads(row["payload"]), "conflicting": dict(payload)},
                )
            if table in {"traces", "outcomes"}:
                self._connection.execute(
                    f"INSERT INTO {table}({key_column}, signal_id, payload) VALUES (?, ?, ?)",
                    (key, signal_id, payload_json),
                )
            else:
                self._connection.execute(
                    f"INSERT INTO {table}({key_column}, payload) VALUES (?, ?)", (key, payload_json)
                )
            return self._append_event(kind, {"key": key, "payload": dict(payload)})

    def tail(self, since: int = 0, *, limit: int | None = None) -> list[Event]:
        """Return events after ``since`` in monotonically increasing order."""

        sql = "SELECT seq, kind, created_at, payload FROM events WHERE seq > ? ORDER BY seq"
        parameters: list[Any] = [since]
        if limit is not None:
            if limit < 0:
                raise ValueError("limit must not be negative")
            sql += " LIMIT ?"
            parameters.append(limit)
        rows = self._connection.execute(sql, parameters).fetchall()
        return [
            Event(
                seq=int(row["seq"]),
                kind=str(row["kind"]),
                created_at=str(row["created_at"]),
                payload=json.loads(row["payload"]),
            )
            for row in rows
        ]

    def by_kind(
        self,
        kinds: Sequence[str],
        *,
        created_at_min: str | None = None,
        limit: int | None = None,
    ) -> list[Event]:
        """Events of the selected kinds, ordered by sequence, optionally bounded by creation time."""

        if limit is not None and limit < 0:
            raise ValueError("limit must not be negative")
        if not kinds:
            return []
        placeholders = ", ".join("?" for _ in kinds)
        sql = f"SELECT seq, kind, created_at, payload FROM events WHERE kind IN ({placeholders})"
        parameters: list[Any] = list(kinds)
        if created_at_min is not None:
            sql += " AND created_at >= ?"
            parameters.append(created_at_min)
        sql += " ORDER BY seq"
        if limit is not None:
            sql += " LIMIT ?"
            parameters.append(limit)
        rows = self._connection.execute(sql, parameters).fetchall()
        return [
            Event(
                seq=int(row["seq"]),
                kind=str(row["kind"]),
                created_at=str(row["created_at"]),
                payload=json.loads(row["payload"]),
            )
            for row in rows
        ]

    def max_seq(self) -> int:
        """Return the largest event sequence, or zero for an empty log."""

        row = self._connection.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()
        return int(row[0])

    def compact(self, now: datetime) -> int:
        """Delete bar versions older than the newest 30 represented trading days.

        Compaction is deliberately a no-op before 15:35 IST.  Only bar rows and their plain ``bar`` events are
        touched; signals, outcomes, traces, alerts, notes, corrections, conflicts and audit events are permanent.
        """

        local_now = now.replace(tzinfo=_IST) if now.tzinfo is None else now.astimezone(_IST)
        if local_now.time() < time(15, 35):
            return 0
        days = [
            str(row["day"])
            for row in self._connection.execute(
                "SELECT DISTINCT substr(minute_start, 1, 10) AS day FROM bars ORDER BY day DESC"
            ).fetchall()
        ]
        if len(days) <= 30:
            return 0
        cutoff = days[29]
        with self._write_transaction():
            cursor = self._connection.execute(
                "DELETE FROM bars WHERE substr(minute_start, 1, 10) < ?", (cutoff,)
            )
            removed = int(cursor.rowcount)
            # The plain "bar" events duplicate the bar rows; trim them on the same 30-day horizon so the ledger
            # does not grow by every minute of every stock forever. Corrections, conflicts, signals, traces,
            # alerts, notes and audit events stay permanent.
            self._connection.execute(
                "DELETE FROM events WHERE kind = 'bar' "
                "AND substr(json_extract(payload, '$.bar.minute_start'), 1, 10) < ?",
                (cutoff,),
            )
            if removed:
                self._append_event("compaction", {"bar_rows_removed": removed, "oldest_kept_day": cutoff})
            return removed

    def _append_event(self, kind: str, payload: Mapping[str, Any]) -> int:
        cursor = self._connection.execute(
            "INSERT INTO events(kind, created_at, payload) VALUES (?, ?, ?)",
            (kind, _iso(datetime.now(tz=_IST)), _json(dict(payload))),
        )
        return int(cursor.lastrowid)

    def _write_transaction(self) -> _Transaction:
        return _Transaction(self._connection)



import inspect


def _serialized(method: Any) -> Any:
    import functools

    @functools.wraps(method)
    def locked(self: Any, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            return method(self, *args, **kwargs)

    return locked


for _name, _value in list(vars(EventLog).items()):
    if inspect.isfunction(_value) and not _name.startswith("_"):
        setattr(EventLog, _name, _serialized(_value))
del _name, _value

class _Transaction:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def __enter__(self) -> None:
        self._connection.execute("BEGIN IMMEDIATE")

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self._connection.execute("ROLLBACK" if exc_type is not None else "COMMIT")


def _coerce_bar(bar: Bar | Mapping[str, Any] | None, values: Mapping[str, Any]) -> Bar:
    if isinstance(bar, Bar):
        if values:
            raise TypeError("keyword values cannot accompany a Bar")
        return bar
    raw = dict(bar or {})
    raw.update(values)
    if "bar_time" in raw and "minute_start" not in raw:
        raw["minute_start"] = raw.pop("bar_time")
    for name in ("minute_start", "retrieved_at"):
        if name in raw:
            raw[name] = _iso(raw[name])
    return Bar(**raw)


def _coerce_signal(signal: Signal | Mapping[str, Any] | None, values: Mapping[str, Any]) -> Signal:
    if isinstance(signal, Signal):
        if values:
            raise TypeError("keyword values cannot accompany a Signal")
        return signal
    raw = dict(signal or {})
    raw.update(values)
    if "strategy_id" in raw and "strategy" not in raw:
        raw["strategy"] = raw.pop("strategy_id")
    if "strategy_version" in raw and "version" not in raw:
        raw["version"] = raw.pop("strategy_version")
    if "minute_start" in raw and "bar_time" not in raw:
        raw["bar_time"] = raw.pop("minute_start")
    if "bar_time" in raw:
        raw["bar_time"] = _iso(raw["bar_time"])
    return Signal(**raw)


def _bar_payload(bar: Bar) -> dict[str, Any]:
    return asdict(bar)


def _bar_row_payload(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "symbol": row["symbol"],
        "minute_start": row["minute_start"],
        "open": row["open"],
        "high": row["high"],
        "low": row["low"],
        "close": row["close"],
        "volume": row["volume"],
        "source": row["source"],
        "retrieved_at": row["retrieved_at"],
        "timeframe": row["timeframe"],
        "patch_reason": row["patch_reason"],
    }


def _signal_key_payload(signal: Signal) -> dict[str, str]:
    return {
        "strategy": signal.strategy,
        "version": signal.version,
        "symbol": signal.symbol,
        "timeframe": signal.timeframe,
        "bar_time": signal.bar_time,
    }


def _is_correction(patch_reason: str | None) -> bool:
    return patch_reason is not None and patch_reason.strip().casefold() == "correction"


def _iso(value: datetime | str) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


__all__ = ["Bar", "Event", "EventLog", "Signal"]

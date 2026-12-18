"""Shared SQLite event ledger for the Stock GPLM PC processes.

The ledger is deliberately small and uses only the Python standard library.  A
process owns one :class:`EventLog` connection; SQLite WAL mode coordinates that
writer with the other process writers and readers.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, time, timedelta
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

    def __init__(
        self, path: str | Path, *, busy_timeout_ms: int = 5_000, read_only: bool = False,
    ) -> None:
        self.path = Path(path)
        self.read_only = read_only
        if not read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        # The API serves requests on several threads (ThreadingHTTPServer); one
        # connection is shared and every public method holds this lock, so a
        # multi-statement write is never interleaved with another thread's call.
        self._lock = threading.RLock()
        target = f"file:{self.path.resolve().as_posix()}?mode=ro" if read_only else str(self.path)
        self._connection = sqlite3.connect(
            target,
            timeout=busy_timeout_ms / 1_000,
            isolation_level=None,
            check_same_thread=False,
            uri=read_only,
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        if read_only:
            self._connection.execute("PRAGMA query_only = ON")
        else:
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
            CREATE INDEX IF NOT EXISTS idx_bars_current_symbol_time
                ON bars(symbol, timeframe, minute_start)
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
                updated_at TEXT NOT NULL,
                event_at TEXT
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
            CREATE INDEX IF NOT EXISTS idx_events_kind_seq
                ON events(kind, seq);
            CREATE TABLE IF NOT EXISTS bar_gaps (
                symbol TEXT NOT NULL,
                day TEXT NOT NULL,
                minute_start TEXT NOT NULL,
                first_seen TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_attempt TEXT,
                status TEXT NOT NULL CHECK (status IN ('open', 'filled', 'abandoned')),
                PRIMARY KEY(symbol, day, minute_start)
            );
            CREATE INDEX IF NOT EXISTS idx_bar_gaps_status_attempt
                ON bar_gaps(status, last_attempt);
            CREATE TABLE IF NOT EXISTS feed_reconciliations (
                day TEXT PRIMARY KEY,
                completed_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS feed_symbol_reconciliations (
                symbol TEXT NOT NULL,
                day TEXT NOT NULL,
                completed_at TEXT NOT NULL,
                PRIMARY KEY(symbol, day)
            );
            """
        )
        columns = {str(row[1]) for row in self._connection.execute("PRAGMA table_info(process_status)")}
        if "event_at" not in columns:
            self._connection.execute("ALTER TABLE process_status ADD COLUMN event_at TEXT")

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
            if current is None and str(item.patch_reason or "").casefold() == "kite_eod":
                current = self._connection.execute(
                    "SELECT * FROM bars WHERE symbol = ? AND timeframe = ? AND minute_start = ? "
                    "AND is_current = 1 ORDER BY id DESC LIMIT 1",
                    key[:3],
                ).fetchone()
            if current is None:
                self._insert_bar(item, version=1)
                return self._append_event("bar", {"bar": payload})

            existing = _bar_row_payload(current)
            if _same_bar_value(existing, payload):
                return None

            partial_then_final = (
                item.source == str(current["source"])
                and _parse_iso(str(current["retrieved_at"])) < _minute_close(str(current["minute_start"]))
                and _parse_iso(item.retrieved_at) >= _minute_close(item.minute_start)
            )
            if _is_correction(item.patch_reason) or partial_then_final:
                latest_source = self._connection.execute(
                    "SELECT COALESCE(MAX(version), 0) FROM bars WHERE symbol = ? AND timeframe = ? "
                    "AND minute_start = ? AND source = ?", key,
                ).fetchone()
                next_version = int(latest_source[0]) + 1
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

    def has_bar(self, symbol: str, timeframe: str, minute_start: str) -> bool:
        """Return whether any provider has a current version of this candle."""

        row = self._connection.execute(
            "SELECT 1 FROM bars WHERE symbol = ? AND timeframe = ? AND minute_start = ? "
            "AND is_current = 1 LIMIT 1",
            (symbol, timeframe, canonical_minute(minute_start)),
        ).fetchone()
        return row is not None

    def present_minutes(self, symbol: str, day: str | date) -> set[str]:
        """Return HH:MM values with a current 1m candle from any source."""

        day_text = day.isoformat() if isinstance(day, date) else canonical_minute(str(day))[:10]
        rows = self._connection.execute(
            "SELECT DISTINCT substr(minute_start, 12, 5) AS minute FROM bars "
            "WHERE symbol = ? AND timeframe = '1m' AND is_current = 1 "
            "AND minute_start >= ? AND minute_start < ?",
            (symbol, day_text, (date.fromisoformat(day_text) + timedelta(days=1)).isoformat()),
        ).fetchall()
        return {str(row["minute"]) for row in rows if row["minute"]}

    def current_bars(
        self, *, symbol: str | None = None, timeframe: str | None = None,
        minute_start_min: str | None = None, minute_start_max: str | None = None,
    ) -> list[Mapping[str, Any]]:
        """Return current bar-table rows in chronological order for bounded engine warm-up."""

        sql = "SELECT * FROM bars WHERE is_current = 1"
        parameters: list[Any] = []
        if symbol is not None:
            sql += " AND (symbol = ? OR symbol = ? OR symbol = ?)"
            canonical = symbol.upper().removesuffix("-EQ")
            parameters.extend((canonical, f"{canonical}-EQ", symbol))
        if timeframe is not None:
            sql += " AND timeframe = ?"
            parameters.append(timeframe)
        if minute_start_min is not None:
            sql += " AND minute_start >= ?"
            parameters.append(canonical_minute(minute_start_min))
        if minute_start_max is not None:
            sql += " AND minute_start <= ?"
            parameters.append(canonical_minute(minute_start_max))
        sql += " ORDER BY minute_start, id"
        return [_bar_row_payload(row) for row in self._connection.execute(sql, parameters).fetchall()]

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

    def append_trade_open(self, outcome_key: str, payload: Mapping[str, Any]) -> int | None:
        """Record an idempotent paper entry before its eventual outcome exists."""

        return self._append_keyed("notes", "note_key", f"trade-open:{outcome_key}", payload, "trade_open")

    def append_note(self, note_key: str, payload: Mapping[str, Any]) -> int | None:
        return self._append_keyed("notes", "note_key", note_key, payload, "note")

    def append_alert(self, alert_key: str, payload: Mapping[str, Any]) -> int | None:
        return self._append_keyed("alerts", "alert_key", alert_key, payload, "alert")

    def set_process_status(self, process: str, payload: Mapping[str, Any], *, now: datetime | None = None) -> int | None:
        """Always refresh the status row; journal state changes and one heartbeat/minute."""

        payload_json = _json(dict(payload))
        updated_at = _iso(now or datetime.now(tz=_IST))
        with self._write_transaction():
            row = self._connection.execute(
                "SELECT payload, updated_at, event_at FROM process_status WHERE process = ?", (process,)
            ).fetchone()
            self._connection.execute(
                """
                INSERT INTO process_status(process, payload, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(process) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at
                """,
                (process, payload_json, updated_at),
            )
            previous = json.loads(row["payload"]) if row is not None else {}
            state_changed = row is None or previous.get("state") != payload.get("state")
            event_at = None if row is None else row["event_at"]
            due = event_at is None or (
                _parse_iso(updated_at) - _parse_iso(str(event_at)) >= timedelta(seconds=60)
            )
            if not state_changed and not due:
                return None
            seq = self._append_event(
                "process_status", {"process": process, "payload": dict(payload), "updated_at": updated_at,
                                   "state_changed": state_changed},
                created_at=updated_at,
            )
            self._connection.execute(
                "UPDATE process_status SET event_at = ? WHERE process = ?", (updated_at, process)
            )
            return seq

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
        seq_min: int | None = None,
        seq_max: int | None = None,
        limit: int | None = None,
        newest_first: bool = False,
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
        if seq_min is not None:
            sql += " AND seq >= ?"
            parameters.append(seq_min)
        if seq_max is not None:
            sql += " AND seq <= ?"
            parameters.append(seq_max)
        sql += " ORDER BY seq " + ("DESC" if newest_first else "ASC")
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

    def latest_of_kind(self, kind: str) -> Event | None:
        rows = self.by_kind((kind,), limit=1, newest_first=True)
        return rows[0] if rows else None

    def process_status_events(self) -> list[Event]:
        """Materialise the one-row-per-process status table without scanning status history."""

        rows = self._connection.execute(
            "SELECT process, payload, updated_at FROM process_status ORDER BY process"
        ).fetchall()
        return [Event(
            seq=0, kind="process_status", created_at=str(row["updated_at"]),
            payload={"process": str(row["process"]), "payload": json.loads(row["payload"]),
                     "updated_at": str(row["updated_at"])},
        ) for row in rows]

    def event_created_at(self, seq: int) -> str | None:
        row = self._connection.execute("SELECT created_at FROM events WHERE seq = ?", (seq,)).fetchone()
        return None if row is None else str(row["created_at"])

    def gap_rows(self, *, status: str | None = None) -> list[Mapping[str, Any]]:
        sql = "SELECT * FROM bar_gaps"
        parameters: list[Any] = []
        if status is not None:
            sql += " WHERE status = ?"
            parameters.append(status)
        sql += " ORDER BY day, minute_start, symbol"
        return [dict(row) for row in self._connection.execute(sql, parameters).fetchall()]

    def record_gap(
        self, symbol: str, minute_start: str, *, now: datetime, attempted: bool = False,
    ) -> None:
        stamp = _iso(now)
        minute = canonical_minute(minute_start)
        self._connection.execute(
            "INSERT INTO bar_gaps(symbol, day, minute_start, first_seen, attempts, last_attempt, status) "
            "VALUES (?, ?, ?, ?, ?, ?, 'open') ON CONFLICT(symbol, day, minute_start) DO UPDATE SET "
            "attempts = bar_gaps.attempts + excluded.attempts, "
            "last_attempt = COALESCE(excluded.last_attempt, bar_gaps.last_attempt), "
            "status = CASE WHEN bar_gaps.status = 'filled' THEN 'filled' ELSE 'open' END",
            (symbol, minute[:10], minute, stamp, int(attempted), stamp if attempted else None),
        )

    def refresh_gaps(self, now: datetime) -> None:
        now_text = _iso(now)
        abandon_before = (now.date() - timedelta(days=3)).isoformat()
        with self._write_transaction():
            self._connection.execute(
                "UPDATE bar_gaps SET status = 'filled' WHERE status = 'open' AND EXISTS ("
                "SELECT 1 FROM bars WHERE bars.symbol = bar_gaps.symbol AND bars.timeframe = '1m' "
                "AND bars.minute_start = bar_gaps.minute_start AND bars.is_current = 1)"
            )
            self._connection.execute(
                "UPDATE bar_gaps SET status = 'abandoned', last_attempt = COALESCE(last_attempt, ?) "
                "WHERE status = 'open' AND day <= ?",
                (now_text, abandon_before),
            )

    def reconciliation_done(self, day: str) -> bool:
        return self._connection.execute(
            "SELECT 1 FROM feed_reconciliations WHERE day = ?", (day,)
        ).fetchone() is not None

    def mark_reconciliation_done(self, day: str, now: datetime) -> None:
        self._connection.execute(
            "INSERT OR IGNORE INTO feed_reconciliations(day, completed_at) VALUES (?, ?)",
            (day, _iso(now)),
        )

    def symbol_reconciliation_done(self, symbol: str, day: str) -> bool:
        return self._connection.execute(
            "SELECT 1 FROM feed_symbol_reconciliations WHERE symbol = ? AND day = ?", (symbol, day)
        ).fetchone() is not None

    def mark_symbol_reconciliation_done(self, symbol: str, day: str, now: datetime) -> None:
        self._connection.execute(
            "INSERT OR IGNORE INTO feed_symbol_reconciliations(symbol, day, completed_at) VALUES (?, ?, ?)",
            (symbol, day, _iso(now)),
        )

    def max_seq(self) -> int:
        """Return the largest event sequence, or zero for an empty log."""

        row = self._connection.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()
        return int(row[0])

    def compact(self, now: datetime) -> int:
        """Delete bar versions older than the newest 30 represented trading days.

        Compaction is deliberately a no-op before 15:35 IST.  Only bar rows and their plain ``bar`` events are
        touched; signals, outcomes, traces, alerts, notes, conflicts and audit events are permanent.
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
        cutoff = days[29] if len(days) > 30 else None
        with self._write_transaction():
            removed = 0
            if cutoff is not None:
                cursor = self._connection.execute(
                    "DELETE FROM bars WHERE substr(minute_start, 1, 10) < ?", (cutoff,)
                )
                removed = int(cursor.rowcount)
            # The plain "bar" events duplicate the bar rows; trim them on the same 30-day horizon so the ledger
            # does not grow by every minute of every stock forever. Official EOD reconciliation can also add
            # many correction events, so those use the same horizon. Conflicts, signals, traces, alerts, notes
            # and audit events stay permanent.
                self._connection.execute(
                    "DELETE FROM events WHERE kind = 'bar' "
                    "AND substr(json_extract(payload, '$.bar.minute_start'), 1, 10) < ?",
                    (cutoff,),
                )
                self._connection.execute(
                    "DELETE FROM events WHERE kind = 'bar_correction' "
                    "AND substr(json_extract(payload, '$.after.minute_start'), 1, 10) < ?",
                    (cutoff,),
                )
            all_status_days = [str(row[0]) for row in self._connection.execute(
                "SELECT DISTINCT substr(created_at, 1, 10) FROM events "
                "WHERE kind = 'process_status' ORDER BY 1 DESC"
            ).fetchall()]
            status_days = [day for day in all_status_days if date.fromisoformat(day).weekday() < 5]
            if len(status_days) > 3:
                self._connection.execute(
                    "DELETE FROM events WHERE kind = 'process_status' AND substr(created_at, 1, 10) < ?",
                    (status_days[2],),
                )
            if removed:
                self._append_event("compaction", {"bar_rows_removed": removed, "oldest_kept_day": cutoff})
            return removed

    def _append_event(
        self, kind: str, payload: Mapping[str, Any], *, created_at: str | None = None,
    ) -> int:
        cursor = self._connection.execute(
            "INSERT INTO events(kind, created_at, payload) VALUES (?, ?, ?)",
            (kind, created_at or _iso(datetime.now(tz=_IST)), _json(dict(payload))),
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
        return replace(bar, minute_start=canonical_minute(bar.minute_start))
    raw = dict(bar or {})
    raw.update(values)
    if "bar_time" in raw and "minute_start" not in raw:
        raw["minute_start"] = raw.pop("bar_time")
    if "minute_start" in raw:
        raw["minute_start"] = canonical_minute(raw["minute_start"])
    if "retrieved_at" in raw:
        raw["retrieved_at"] = _iso(raw["retrieved_at"])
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
    return patch_reason is not None and patch_reason.strip().casefold() in {"correction", "kite_eod"}


def _same_bar_value(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    fields = ("symbol", "timeframe", "minute_start", "open", "high", "low", "close", "volume")
    return all(left.get(field) == right.get(field) for field in fields)


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.replace(tzinfo=_IST) if parsed.tzinfo is None else parsed.astimezone(_IST)


def _minute_close(value: str) -> datetime:
    return _parse_iso(value) + timedelta(minutes=1)


def canonical_minute(value: datetime | str) -> str:
    """Return one IST minute key for all bar identity and lookup paths."""

    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    local = parsed.replace(tzinfo=_IST) if parsed.tzinfo is None else parsed.astimezone(_IST)
    return local.strftime("%Y-%m-%dT%H:%M")


def _iso(value: datetime | str) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


class ThreadLocalEventLog:
    """Route reads to one read-only SQLite connection per request thread.

    Mutations continue through the process writer.  WAL readers therefore do
    not queue behind that writer's Python lock or an unrelated slow read.
    """

    _WRITE_METHODS = frozenset({
        "append_bar", "append_signal", "append_trace", "append_outcome", "append_trade_open", "append_note",
        "append_alert", "set_process_status", "record_gap", "refresh_gaps",
        "mark_reconciliation_done", "mark_symbol_reconciliation_done", "compact", "_append_event",
    })

    def __init__(self, writer: EventLog, *, busy_timeout_ms: int = 1_000) -> None:
        self.writer = writer
        self.path = writer.path
        self._busy_timeout_ms = busy_timeout_ms
        self._local = threading.local()

    def reader(self) -> EventLog:
        reader = getattr(self._local, "reader", None)
        if reader is None:
            reader = EventLog(self.path, busy_timeout_ms=self._busy_timeout_ms, read_only=True)
            self._local.reader = reader
        return reader

    def __getattr__(self, name: str) -> Any:
        target = self.writer if name in self._WRITE_METHODS else self.reader()
        return getattr(target, name)

    def close_thread(self) -> None:
        reader = getattr(self._local, "reader", None)
        if reader is not None:
            reader.close()
            del self._local.reader


__all__ = ["Bar", "Event", "EventLog", "Signal", "ThreadLocalEventLog", "canonical_minute"]

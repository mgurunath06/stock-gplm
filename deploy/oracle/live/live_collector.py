#!/usr/bin/env python3
"""GPLM raw Shoonya WebSocket collector.

Read-only market data only: no order, position or account-changing call is made.
The cached Shoonya session, watchlist/token loading, command-line interface and
``~/gplm-live/data/<YYYY-MM-DD>/`` layout are retained from the REST collector.

Output (UTF-8, append-only):
  raw-ticks.jsonl  every callback payload, unchanged inside a receive-time envelope
  raw-bars.jsonl   completed one-minute bars built from stream ticks
  events.jsonl     connection and gap events
  heartbeat.json   atomic status snapshot

This module never writes ``bars.jsonl``. The PC continues to consume the old
collector's reconciled file until S16 is deployed and accepted. Deploy S15 and
S16 together; deploying this collector alone would stop the PC's live input.

The Shoonya API import is deliberately inside :func:`session_api`, so the pure
tick-to-bar builder and its tests need neither Shoonya nor a network connection.
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import sys
import tempfile
import threading
import zipfile
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo


IST = ZoneInfo("Asia/Kolkata")
ROOT = Path.home() / "gplm-live"
OPEN_TIMEOUT_SECONDS = 60
HEARTBEAT_WRITE_SECONDS = 5
MASTER = Path.home() / "StockGPLMDownloads" / "config" / "NSE_symbols.txt.zip"
OPEN, CLOSE = dtime(9, 15), dtime(15, 30)
STOP_AFTER = dtime(15, 33)
CONTRACT = "stock-gplm.raw-live-collector.v2"
INDEX_TS = {
    "NIFTY": "NIFTY INDEX",
    "BANKNIFTY": "NIFTY BANK",
    "INDIAVIX": "INDIA VIX",
}


AUTH_EXIT_CODE = 78  # EX_CONFIG; systemd RestartPreventExitStatus=78


def now_ist() -> datetime:
    return datetime.now(IST)


def write_atomic(path: Path, obj: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".hb-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(obj, handle, ensure_ascii=False, indent=1)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def log(message: str) -> None:
    print(f"{now_ist():%H:%M:%S} {message}", flush=True)


def load_tokens(symbols: Iterable[str]) -> tuple[dict[str, str], list[str]]:
    with zipfile.ZipFile(MASTER) as archive:
        rows = archive.read(archive.namelist()[0]).decode("utf-8").splitlines()
    by_trading_symbol: dict[str, str] = {}
    by_symbol: dict[str, str] = {}
    for row in rows[1:]:
        parts = row.split(",")
        if len(parts) < 6 or parts[0] != "NSE":
            continue
        by_trading_symbol[parts[4]] = parts[1]
        if parts[5] == "EQ":
            by_symbol.setdefault(parts[3], parts[1])

    output: dict[str, str] = {}
    missing: list[str] = []
    for raw_symbol in symbols:
        symbol = raw_symbol.strip().upper()
        if not symbol:
            continue
        if symbol in INDEX_TS:
            token = by_trading_symbol.get(INDEX_TS[symbol])
        else:
            token = by_trading_symbol.get(f"{symbol}-EQ") or by_symbol.get(symbol)
        if token:
            output[symbol] = token
        else:
            missing.append(symbol)
    return output, missing


def session_api() -> Any:
    """Create and validate the existing cached-token Shoonya session lazily."""

    home = str(Path.home())
    if home not in sys.path:
        sys.path.insert(0, home)
    from shoonya_session import create_api, load_token  # type: ignore[import-not-found]

    cached = load_token()
    if not cached:
        raise SystemExit(
            "TOKEN_MISSING_OR_EXPIRED: run `python3 ~/shoonya_session.py` on Oracle first"
        )
    api = create_api()
    api.injectOAuthHeader(cached["token"], cached["uid"], cached["account_id"])
    # injectOAuthHeader only sets the REST header. NorenApi.start_websocket sends its
    # private access token in the {"t": "a"} login frame; without it the socket opens,
    # answers pings and never acknowledges, so no tick ever arrives (seen 30 Nov 2026).
    setattr(api, "_NorenApi__access_token", cached["token"])
    check = api.get_limits()
    if not (isinstance(check, dict) and check.get("stat") == "Ok"):
        raise SystemExit(
            "TOKEN_REJECTED: session not valid; log in again with ~/shoonya_session.py"
        )
    return api


def _as_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _feed_time(tick: Mapping[str, Any], received_at: datetime) -> datetime:
    feed_time = tick.get("ft")
    if feed_time not in (None, ""):
        try:
            return datetime.fromtimestamp(float(feed_time), tz=IST)
        except (TypeError, ValueError, OSError):
            pass
    for key in ("time", "timestamp"):
        raw = tick.get(key)
        if not isinstance(raw, str) or not raw:
            continue
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=IST)
        return parsed.astimezone(IST)
    return received_at.astimezone(IST)


def _minute(value: datetime) -> datetime:
    return value.astimezone(IST).replace(second=0, microsecond=0)


def _json_number(value: float) -> int | float:
    return int(value) if value.is_integer() else value


@dataclass
class _OpenBar:
    first_time: datetime
    last_time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    def add(self, tick_time: datetime, price: float, volume_delta: float) -> None:
        self.high = max(self.high, price)
        self.low = min(self.low, price)
        if tick_time < self.first_time:
            self.first_time = tick_time
            self.open = price
        if tick_time >= self.last_time:
            self.last_time = tick_time
            self.close = price
        self.volume += volume_delta


class TickBarBuilder:
    """Pure, thread-safe stream-tick to immutable one-minute bar builder."""

    def __init__(
        self,
        token_to_symbol: Mapping[str, str],
        written_minutes: Iterable[tuple[str, str]] = (),
    ) -> None:
        self._token_to_symbol = {str(token): symbol for token, symbol in token_to_symbol.items()}
        self._written: set[tuple[str, str]] = set(written_minutes)
        self._open: dict[tuple[str, datetime], _OpenBar] = {}
        self._last_cumulative: dict[str, tuple[datetime, float]] = {}
        self._closed_before: datetime | None = None
        self._lock = threading.Lock()

        for _symbol, minute_text in self._written:
            parsed = datetime.fromisoformat(minute_text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=IST)
            boundary = _minute(parsed) + timedelta(minutes=1)
            if self._closed_before is None or boundary > self._closed_before:
                self._closed_before = boundary

    def add_tick(
        self, tick: Mapping[str, Any], received_at: datetime
    ) -> list[dict[str, Any]]:
        """Consume one tick and return bars completed by its feed time."""

        token = tick.get("tk")
        symbol = self._token_to_symbol.get(str(token)) if token is not None else None
        if symbol is None:
            raw_symbol = tick.get("s") or tick.get("ts")
            if isinstance(raw_symbol, str) and raw_symbol:
                symbol = raw_symbol.removesuffix("-EQ")
        price = _as_float(tick.get("lp"))
        if symbol is None or price is None:
            return []

        tick_time = _feed_time(tick, received_at)
        tick_minute = _minute(tick_time)
        built_at = received_at.astimezone(IST)
        with self._lock:
            if self._closed_before is not None and tick_minute < self._closed_before:
                return []

            completed: list[dict[str, Any]] = []
            if self._closed_before is None or tick_minute > self._closed_before:
                completed = self._finalize_before(tick_minute, built_at)
                self._closed_before = tick_minute

            cumulative = _as_float(tick.get("v"))
            volume_delta = 0.0
            previous = self._last_cumulative.get(symbol)
            if cumulative is not None:
                if previous is not None and tick_time >= previous[0] and cumulative >= previous[1]:
                    volume_delta = cumulative - previous[1]
                if previous is None or tick_time >= previous[0]:
                    self._last_cumulative[symbol] = (tick_time, cumulative)

            key = (symbol, tick_minute)
            current = self._open.get(key)
            if current is None:
                self._open[key] = _OpenBar(
                    first_time=tick_time,
                    last_time=tick_time,
                    open=price,
                    high=price,
                    low=price,
                    close=price,
                    volume=volume_delta,
                )
            else:
                current.add(tick_time, price, volume_delta)
            return completed

    def flush_due(
        self, now: datetime, delay_seconds: float
    ) -> list[dict[str, Any]]:
        """Finalize bars whose minute ended at least ``delay_seconds`` ago."""

        cutoff = _minute(now.astimezone(IST) - timedelta(seconds=max(0.0, delay_seconds)))
        with self._lock:
            if self._closed_before is not None and cutoff <= self._closed_before:
                return []
            completed = self._finalize_before(cutoff, now.astimezone(IST))
            self._closed_before = cutoff
            return completed

    def reset_volume_baselines(self) -> None:
        """Prevent cumulative volume across a connection gap entering one bar."""

        with self._lock:
            self._last_cumulative.clear()

    def _finalize_before(
        self, cutoff: datetime, built_at: datetime
    ) -> list[dict[str, Any]]:
        completed: list[dict[str, Any]] = []
        keys = sorted(
            (key for key in self._open if key[1] < cutoff),
            key=lambda item: (item[1], item[0]),
        )
        for key in keys:
            symbol, bar_minute = key
            bar = self._open.pop(key)
            minute_text = bar_minute.strftime("%Y-%m-%dT%H:%M")
            written_key = (symbol, minute_text)
            if written_key in self._written:
                continue
            completed.append(
                {
                    "s": symbol,
                    "t": minute_text,
                    "o": _json_number(bar.open),
                    "h": _json_number(bar.high),
                    "l": _json_number(bar.low),
                    "c": _json_number(bar.close),
                    "v": _json_number(bar.volume),
                    "source": "stream",
                    "built_at": built_at.isoformat(timespec="microseconds"),
                }
            )
            self._written.add(written_key)
        return completed


class _JsonlAppender:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._handle = path.open("a", encoding="utf-8", newline="\n", buffering=1)
        self._lock = threading.Lock()

    def append(self, value: Mapping[str, Any]) -> None:
        line = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._handle.write(line + "\n")
            self._handle.flush()

    def close(self) -> None:
        with self._lock:
            if self._handle.closed:
                return
            self._handle.flush()
            os.fsync(self._handle.fileno())
            self._handle.close()


class RawStreamFiles:
    """Append-only file boundary around the pure builder."""

    def __init__(self, day_dir: Path) -> None:
        self.raw_ticks_path = day_dir / "raw-ticks.jsonl"
        self.raw_bars_path = day_dir / "raw-bars.jsonl"
        self.events_path = day_dir / "events.jsonl"
        self._ticks = _JsonlAppender(self.raw_ticks_path)
        self._bars = _JsonlAppender(self.raw_bars_path)
        self._events = _JsonlAppender(self.events_path)

    def write_tick(self, tick: Any, received_at: datetime) -> None:
        self._ticks.append(
            {
                "received_at": received_at.astimezone(IST).isoformat(timespec="microseconds"),
                "tick": tick,
            }
        )

    def write_bars(self, bars: Iterable[Mapping[str, Any]]) -> int:
        count = 0
        for bar in bars:
            self._bars.append(bar)
            count += 1
        return count

    def write_event(self, event: Mapping[str, Any]) -> None:
        self._events.append(event)

    def close(self) -> None:
        self._ticks.close()
        self._bars.close()
        self._events.close()

    def __enter__(self) -> "RawStreamFiles":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def record_stream_tick(
    files: RawStreamFiles,
    builder: TickBarBuilder,
    tick: Any,
    received_at: datetime,
) -> int:
    """Persist every raw callback, then derive a bar only from mapping ticks."""

    files.write_tick(tick, received_at)
    parsed = tick
    if isinstance(tick, str):
        try:
            parsed = json.loads(tick)
        except json.JSONDecodeError:
            return 0
    if not isinstance(parsed, Mapping):
        return 0
    return files.write_bars(builder.add_tick(parsed, received_at))


def load_written_minutes(path: Path) -> set[tuple[str, str]]:
    if not path.exists():
        return set()
    written: set[tuple[str, str]] = set()
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            row = json.loads(line)
            try:
                written.add((str(row["s"]), str(row["t"])))
            except (KeyError, TypeError) as exc:
                raise ValueError(f"invalid raw bar at {path}:{line_number}") from exc
    return written


def _event(kind: str, at: datetime, **details: Any) -> dict[str, Any]:
    return {"event": kind, "at": at.astimezone(IST).isoformat(timespec="microseconds"), **details}


def run_stream(
    api: Any,
    tokens: Mapping[str, str],
    day_dir: Path,
    heartbeat_path: Path,
    heartbeat: dict[str, Any],
    *,
    lag_seconds: float,
    reconnect_delay: float,
    once: bool,
) -> None:
    token_to_symbol = {str(token): symbol for symbol, token in tokens.items()}
    instruments = [f"NSE|{token}" for token in tokens.values()]
    raw_bars_path = day_dir / "raw-bars.jsonl"
    builder = TickBarBuilder(token_to_symbol, load_written_minutes(raw_bars_path))
    connected = threading.Event()
    reconnect_requested = threading.Event()
    first_tick = threading.Event()
    stopping = threading.Event()
    status_lock = threading.Lock()
    gap_lock = threading.Lock()
    gap_started: datetime | None = None
    ever_opened = False

    with RawStreamFiles(day_dir) as files:
        def update_heartbeat(**changes: Any) -> None:
            with status_lock:
                heartbeat.update(changes)
                write_atomic(heartbeat_path, heartbeat)

        def open_gap(reason: str) -> None:
            nonlocal gap_started
            at = now_ist()
            with gap_lock:
                if gap_started is None:
                    gap_started = at
                    files.write_event(_event("gap_open", at, reason=reason))
            builder.reset_volume_baselines()
            update_heartbeat(state="RECONNECTING", gap_reason=reason, updated=at.isoformat())

        def on_tick(payload: Any) -> None:
            if stopping.is_set():
                return
            received_at = now_ist()
            new_bars = record_stream_tick(files, builder, payload, received_at)
            first_tick.set()
            with status_lock:
                heartbeat["ticks"] = int(heartbeat.get("ticks", 0)) + 1
                heartbeat["raw_bars"] = int(heartbeat.get("raw_bars", 0)) + new_bars
                heartbeat["last_tick_at"] = received_at.isoformat(timespec="microseconds")

        def on_open() -> None:
            nonlocal ever_opened, gap_started
            at = now_ist()
            api.subscribe(instruments, feed_type="t")
            with gap_lock:
                previous_gap = gap_started
                gap_started = None
            if previous_gap is not None:
                files.write_event(
                    _event(
                        "gap_close",
                        at,
                        started_at=previous_gap.isoformat(timespec="microseconds"),
                        resubscribed=len(instruments),
                    )
                )
            else:
                files.write_event(_event("socket_open", at, subscribed=len(instruments)))
            ever_opened = True
            connected.set()
            update_heartbeat(
                state="SUBSCRIBED",
                subscribed=len(instruments),
                updated=at.isoformat(timespec="microseconds"),
            )

        def on_close(*details: Any) -> None:
            if stopping.is_set():
                return
            connected.clear()
            open_gap("socket_close" + (f": {details!r}" if details else ""))
            reconnect_requested.set()

        def on_error(error: Any) -> None:
            if stopping.is_set():
                return
            connected.clear()
            open_gap(f"socket_error: {error!s}"[:240])
            reconnect_requested.set()

        def on_order_update(_message: Any) -> None:
            return

        def start_socket() -> None:
            method = api.start_websocket
            supported = inspect.signature(method).parameters
            callbacks = {
                "order_update_callback": on_order_update,
                "subscribe_callback": on_tick,
                "socket_open_callback": on_open,
                "socket_close_callback": on_close,
                "socket_error_callback": on_error,
            }
            method(**{name: callback for name, callback in callbacks.items() if name in supported})

        files.write_event(_event("collector_start", now_ist(), instruments=len(instruments)))
        update_heartbeat(state="SUBSCRIBING", updated=now_ist().isoformat(timespec="microseconds"))
        start_socket()
        socket_started_at = now_ist()
        heartbeat_written_at = socket_started_at

        try:
            while True:
                current = now_ist()
                if current.time() >= STOP_AFTER:
                    update_heartbeat(state="STOPPED_AFTER_CLOSE", updated=current.isoformat())
                    log("market closed; stopping")
                    return

                flushed = files.write_bars(builder.flush_due(current, lag_seconds))
                if flushed:
                    with status_lock:
                        heartbeat["raw_bars"] = int(heartbeat.get("raw_bars", 0)) + flushed

                if once and first_tick.is_set():
                    update_heartbeat(state="STOPPED_ONCE", updated=current.isoformat())
                    return

                if reconnect_requested.wait(timeout=0.5):
                    reconnect_requested.clear()
                    delay = max(1.0, reconnect_delay)
                    if connected.wait(timeout=delay):
                        continue
                    log(f"WebSocket reconnect after {delay:.1f}s gap")
                    start_socket()
                elif ever_opened and connected.is_set():
                    # Persist the in-memory counters (ticks, raw_bars, last_tick_at) every
                    # few seconds; before 30 Nov 2026 heartbeat.json stayed at SUBSCRIBED
                    # with ticks 0 for the whole session.
                    if (current - heartbeat_written_at).total_seconds() >= HEARTBEAT_WRITE_SECONDS:
                        heartbeat_written_at = current
                        update_heartbeat(state="RUNNING", updated=current.isoformat(timespec="microseconds"))
                elif not ever_opened and (current - socket_started_at).total_seconds() >= OPEN_TIMEOUT_SECONDS:
                    # The broker never acknowledged the socket: say so and try again
                    # instead of waiting silently in SUBSCRIBING all day.
                    open_gap("socket_open_timeout")
                    log(f"WebSocket not open after {OPEN_TIMEOUT_SECONDS}s; reconnecting")
                    socket_started_at = current
                    start_socket()
        finally:
            stopping.set()
            files.write_event(_event("collector_stop", now_ist()))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--watchlist", default=str(ROOT / "watchlist.txt"))
    parser.add_argument(
        "--warmup-days",
        type=int,
        default=10,
        help="retained for CLI compatibility; S15 performs no REST candle warm-up",
    )
    parser.add_argument(
        "--pause",
        type=float,
        default=0.12,
        help="reconnect delay floor; retained from the previous collector CLI",
    )
    parser.add_argument(
        "--lag",
        type=float,
        default=4.0,
        help="seconds after minute close before timer finalization",
    )
    parser.add_argument("--once", action="store_true", help="stop after the first stream tick")
    args = parser.parse_args()

    watchlist = Path(args.watchlist)
    symbols = [
        symbol
        for line in watchlist.read_text(encoding="utf-8").splitlines()
        for symbol in line.split("#", 1)[0].split()
    ]
    tokens, missing = load_tokens(symbols)
    today = now_ist().date()
    day_dir = ROOT / "data" / today.isoformat()
    day_dir.mkdir(parents=True, exist_ok=True)
    heartbeat_path = day_dir / "heartbeat.json"
    heartbeat: dict[str, Any] = {
        "contract": CONTRACT,
        "date": today.isoformat(),
        "symbols": len(tokens),
        "missing": missing,
        "started": now_ist().isoformat(timespec="seconds"),
        "state": "STARTING",
        "pid": os.getpid(),
        "ticks": 0,
        "raw_bars": 0,
    }
    write_atomic(heartbeat_path, heartbeat)
    try:
        api = session_api()
    except SystemExit as exc:
        heartbeat.update(state="AUTH_FAILED", error=str(exc))
        write_atomic(heartbeat_path, heartbeat)
        log(str(exc))
        # A rejected or missing session is fixed by token renewal, never by a restart: exit with a distinct
        # code that gplm-collector.service lists in RestartPreventExitStatus, so systemd does not loop.
        raise SystemExit(AUTH_EXIT_CODE) from exc
    log(f"session OK; {len(tokens)} symbols, missing={missing}")
    run_stream(
        api,
        tokens,
        day_dir,
        heartbeat_path,
        heartbeat,
        lag_seconds=args.lag,
        reconnect_delay=args.pause,
        once=args.once,
    )


if __name__ == "__main__":
    main()

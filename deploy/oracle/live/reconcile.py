#!/usr/bin/env python3
"""Publish reconciled live bars without ever changing the raw feed files.

The collector owns ``raw-bars.jsonl``.  This process tails that file and is the
only process that appends to ``bars.jsonl``.  REST is an exception path for a
gap, a stale symbol, a suspicious stream bar, or a small end-of-day sample.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from zoneinfo import ZoneInfo


IST = ZoneInfo("Asia/Kolkata")
OPEN = dtime(9, 15)
CLOSE = dtime(15, 30)
LOG = logging.getLogger("gplm.reconcile")


def now_ist() -> datetime:
    return datetime.now(IST)


@dataclass
class RateBudget:
    """Small non-blocking token bucket shareable with another REST backfiller."""

    capacity: float = 12.0
    refill_per_second: float = 0.2
    clock: Callable[[], float] = time.monotonic

    def __post_init__(self) -> None:
        if self.capacity < 0 or self.refill_per_second < 0:
            raise ValueError("rate-budget values must be non-negative")
        self._tokens = float(self.capacity)
        self._updated = self.clock()

    @property
    def available(self) -> float:
        self._refill()
        return self._tokens

    def take(self, amount: float = 1.0) -> bool:
        if amount <= 0:
            raise ValueError("token amount must be positive")
        self._refill()
        if self._tokens + 1e-12 < amount:
            return False
        self._tokens -= amount
        return True

    def _refill(self) -> None:
        current = self.clock()
        elapsed = max(0.0, current - self._updated)
        self._tokens = min(self.capacity, self._tokens + elapsed * self.refill_per_second)
        self._updated = current


@dataclass(frozen=True)
class _Patch:
    symbol: str
    minute: datetime
    reason: str


def _minute(value: datetime) -> datetime:
    return value.astimezone(IST).replace(second=0, microsecond=0)


def _parse_minute(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    return _minute(parsed)


def _number(value: Any) -> int | float:
    number = float(value)
    return int(number) if number.is_integer() else number


def _bar_key(row: Mapping[str, Any]) -> tuple[str, datetime]:
    return str(row["s"]), _parse_minute(str(row["t"]))


def _is_suspicious(row: Mapping[str, Any], previous_close: float | None, jump_limit: float) -> bool:
    try:
        open_, high, low, close = (float(row[key]) for key in ("o", "h", "l", "c"))
    except (KeyError, TypeError, ValueError):
        return True
    values = (open_, high, low, close)
    if not all(math.isfinite(value) and value > 0 for value in values):
        return True
    if high < max(open_, low, close) or low > min(open_, high, close):
        return True
    return bool(
        previous_close
        and previous_close > 0
        and abs(close / previous_close - 1.0) > jump_limit
    )


class Reconciler:
    """Incremental raw-bar reconciler with an injectable REST exception path."""

    def __init__(
        self,
        day_dir: Path,
        tokens: Mapping[str, str],
        *,
        rest_client: Any | None = None,
        budget: RateBudget | None = None,
        grace_seconds: float = 20.0,
        stale_minutes: int = 3,
        jump_limit: float = 0.20,
        eod_sample_size: int = 3,
        clock: Callable[[], datetime] = now_ist,
    ) -> None:
        self.day_dir = Path(day_dir)
        self.raw_path = self.day_dir / "raw-bars.jsonl"
        self.output_path = self.day_dir / "bars.jsonl"
        self.tokens = {str(symbol): str(token) for symbol, token in tokens.items()}
        self.symbols = tuple(self.tokens)
        self._rest_client = rest_client
        self.budget = budget if budget is not None else RateBudget()
        self.grace_seconds = max(0.0, grace_seconds)
        self.stale_minutes = max(1, stale_minutes)
        self.jump_limit = max(0.0, jump_limit)
        self.eod_sample_size = max(0, eod_sample_size)
        self.clock = clock
        self._raw_offset = 0
        self._pending: dict[datetime, dict[str, dict[str, Any]]] = defaultdict(dict)
        self._deferred: deque[_Patch] = deque()
        self._deferred_keys: set[tuple[str, datetime, str]] = set()
        self._published: set[tuple[str, datetime]] = set()
        self._published_minutes: set[datetime] = set()
        self._previous_close: dict[str, float] = {}
        self._previous_close_minute: dict[str, datetime] = {}
        self._latest_rows: dict[tuple[str, datetime], dict[str, Any]] = {}
        self._last_stream_minute: dict[str, datetime] = {}
        self._latest_seen_minute: datetime | None = None
        self._eod_sampled = False
        self._load_output_state()

    def _load_output_state(self) -> None:
        if not self.output_path.exists():
            return
        with self.output_path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                    symbol, minute = _bar_key(row)
                    close = float(row["c"])
                except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                    raise ValueError(f"invalid reconciled bar at {self.output_path}:{line_number}") from exc
                self._published.add((symbol, minute))
                self._published_minutes.add(minute)
                self._latest_rows[(symbol, minute)] = dict(row)
                if minute >= self._previous_close_minute.get(symbol, minute):
                    self._previous_close[symbol] = close
                    self._previous_close_minute[symbol] = minute

    def _read_raw(self) -> int:
        if not self.raw_path.exists():
            return 0
        count = 0
        with self.raw_path.open("r", encoding="utf-8") as handle:
            handle.seek(self._raw_offset)
            while True:
                start = handle.tell()
                line = handle.readline()
                if not line:
                    break
                if not line.endswith("\n"):
                    handle.seek(start)
                    break
                self._raw_offset = handle.tell()
                if not line.strip():
                    continue
                row = json.loads(line)
                symbol, minute = _bar_key(row)
                if symbol not in self.tokens:
                    continue
                self._last_stream_minute[symbol] = max(
                    minute, self._last_stream_minute.get(symbol, minute)
                )
                self._latest_seen_minute = max(minute, self._latest_seen_minute or minute)
                if (symbol, minute) in self._published:
                    continue
                self._pending[minute][symbol] = dict(row)
                count += 1
        return count

    def _append(self, row: Mapping[str, Any]) -> None:
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        with self.output_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            handle.flush()

    def _published_row(
        self,
        row: Mapping[str, Any],
        *,
        source: str,
        reason: str | None,
        correction: bool = False,
    ) -> dict[str, Any]:
        output = {key: row[key] for key in ("s", "t", "o", "h", "l", "c", "v")}
        output.update(
            source=source,
            retrieved_at=self.clock().astimezone(IST).isoformat(timespec="microseconds"),
            patch_reason=reason,
        )
        if correction:
            output["record_type"] = "correction"
        return output

    def _api(self) -> Any:
        if self._rest_client is None:
            # Importing this also imports Shoonya only when session_api is invoked.
            from live_collector import session_api

            self._rest_client = session_api()
        return self._rest_client

    def _rest_bar(self, symbol: str, minute: datetime) -> dict[str, Any] | None:
        response = self._api().get_time_price_series(
            exchange="NSE",
            token=self.tokens[symbol],
            starttime=int(minute.timestamp()),
            endtime=int((minute + timedelta(minutes=1)).timestamp()),
            interval=1,
        )
        if not isinstance(response, list):
            return None
        for item in response:
            if not isinstance(item, Mapping):
                continue
            if all(key in item for key in ("s", "t", "o", "h", "l", "c")):
                try:
                    if _bar_key(item) != (symbol, minute):
                        continue
                    return {key: item.get(key, 0) for key in ("s", "t", "o", "h", "l", "c", "v")}
                except (KeyError, TypeError, ValueError):
                    continue
            raw_time = item.get("time") or item.get("ssboe")
            try:
                if isinstance(raw_time, str) and not raw_time.isdigit():
                    parsed = datetime.strptime(raw_time, "%d-%m-%Y %H:%M:%S").replace(tzinfo=IST)
                else:
                    parsed = datetime.fromtimestamp(float(raw_time), tz=IST)
                if _minute(parsed) != minute:
                    continue
                return {
                    "s": symbol,
                    "t": minute.strftime("%Y-%m-%dT%H:%M"),
                    "o": _number(item["into"]),
                    "h": _number(item["inth"]),
                    "l": _number(item["intl"]),
                    "c": _number(item["intc"]),
                    "v": _number(item.get("intv") or 0),
                }
            except (KeyError, TypeError, ValueError, OSError):
                continue
        return None

    def _queue(self, symbol: str, minute: datetime, reason: str) -> None:
        key = (symbol, minute, reason)
        if key not in self._deferred_keys:
            self._deferred.append(_Patch(symbol, minute, reason))
            self._deferred_keys.add(key)

    def _fetch(self, symbol: str, minute: datetime, reason: str) -> dict[str, Any] | None:
        if not self.budget.take():
            self._queue(symbol, minute, reason)
            LOG.warning("REST deferred: rate budget exhausted for %s %s (%s)", symbol, minute, reason)
            return None
        row = self._rest_bar(symbol, minute)
        if row is None:
            self._queue(symbol, minute, reason)
            LOG.warning("REST deferred: no bar for %s %s (%s)", symbol, minute, reason)
        return row

    def _reason_for_missing(self, symbol: str, minute: datetime) -> str:
        last = self._last_stream_minute.get(symbol)
        if last is not None and minute - last >= timedelta(minutes=self.stale_minutes):
            return "stale"
        return "gap"

    def _due_minutes(self, current: datetime) -> list[datetime]:
        due_before = _minute(current - timedelta(seconds=self.grace_seconds))
        complete = [minute for minute, rows in self._pending.items() if len(rows) == len(self.symbols)]
        due = [minute for minute in self._pending if minute < due_before]
        candidates = set(complete + due)
        anchors = [*self._published_minutes, *self._pending]
        if self._latest_seen_minute is not None and anchors:
            cursor = min(anchors)
            while cursor < self._latest_seen_minute:
                if OPEN <= cursor.time() < CLOSE and cursor not in self._published_minutes:
                    candidates.add(cursor)
                cursor += timedelta(minutes=1)
        return sorted(candidates)

    def _publish_minute(self, minute: datetime) -> int:
        rows = self._pending.pop(minute, {})
        written = 0
        for symbol in self.symbols:
            stream_row = rows.get(symbol)
            reason: str | None = None
            chosen = stream_row
            source = "stream"
            if stream_row is None:
                reason = self._reason_for_missing(symbol, minute)
                chosen = self._fetch(symbol, minute, reason)
                source = "rest"
            elif _is_suspicious(
                stream_row, self._previous_close.get(symbol), self.jump_limit
            ):
                reason = "suspicious"
                replacement = self._fetch(symbol, minute, reason)
                if replacement is not None:
                    chosen = replacement
                    source = "rest"
            if chosen is None:
                continue
            output = self._published_row(chosen, source=source, reason=reason)
            self._append(output)
            self._published.add((symbol, minute))
            self._latest_rows[(symbol, minute)] = output
            if minute >= self._previous_close_minute.get(symbol, minute):
                self._previous_close[symbol] = float(output["c"])
                self._previous_close_minute[symbol] = minute
            written += 1
        self._published_minutes.add(minute)
        return written

    def _retry_deferred(self) -> int:
        written = 0
        attempts = len(self._deferred)
        for _ in range(attempts):
            patch = self._deferred.popleft()
            self._deferred_keys.discard((patch.symbol, patch.minute, patch.reason))
            if not self.budget.take():
                self._queue(patch.symbol, patch.minute, patch.reason)
                break
            row = self._rest_bar(patch.symbol, patch.minute)
            if row is None:
                self._queue(patch.symbol, patch.minute, patch.reason)
                continue
            current = self._latest_rows.get((patch.symbol, patch.minute))
            if patch.reason == "eod_sample" and current is not None and all(
                float(current.get(key, 0)) == float(row.get(key, 0))
                for key in ("o", "h", "l", "c", "v")
            ):
                LOG.info("EOD sample matched for %s %s", patch.symbol, patch.minute)
                continue
            correction = (patch.symbol, patch.minute) in self._published
            output = self._published_row(
                row, source="rest", reason=patch.reason, correction=correction
            )
            self._append(output)
            self._published.add((patch.symbol, patch.minute))
            self._published_minutes.add(patch.minute)
            self._latest_rows[(patch.symbol, patch.minute)] = output
            if patch.minute >= self._previous_close_minute.get(patch.symbol, patch.minute):
                self._previous_close[patch.symbol] = float(output["c"])
                self._previous_close_minute[patch.symbol] = patch.minute
            written += 1
        return written

    def _sample_eod(self, current: datetime) -> int:
        if self._eod_sampled or current.time() < CLOSE or not self._published_minutes:
            return 0
        self._eod_sampled = True
        minute = max(self._published_minutes)
        for symbol in self.symbols[: self.eod_sample_size]:
            self._queue(symbol, minute, "eod_sample")
        return self._retry_deferred()

    def run_once(self, current: datetime | None = None) -> int:
        """Consume complete raw lines and publish all currently eligible output."""

        current = (current or self.clock()).astimezone(IST)
        self._read_raw()
        written = self._retry_deferred()
        for minute in self._due_minutes(current):
            written += self._publish_minute(minute)
        written += self._sample_eod(current)
        return written

    def run_forever(self, poll_seconds: float = 0.5) -> None:
        while True:
            self.run_once()
            time.sleep(max(0.05, poll_seconds))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--watchlist", default=str(Path.home() / "gplm-live" / "watchlist.txt"))
    parser.add_argument("--day", default=now_ist().date().isoformat())
    parser.add_argument("--grace", type=float, default=20.0)
    parser.add_argument("--stale-minutes", type=int, default=3)
    parser.add_argument("--jump-limit", type=float, default=0.20)
    parser.add_argument("--rate-capacity", type=float, default=12.0)
    parser.add_argument("--rate-per-second", type=float, default=0.2)
    parser.add_argument("--eod-sample", type=int, default=3)
    args = parser.parse_args()

    from live_collector import load_tokens

    symbols: Iterable[str] = (
        symbol
        for line in Path(args.watchlist).read_text(encoding="utf-8").splitlines()
        for symbol in line.split("#", 1)[0].split()
    )
    tokens, missing = load_tokens(symbols)
    if missing:
        LOG.warning("symbols without tokens: %s", ", ".join(missing))
    day_dir = Path.home() / "gplm-live" / "data" / args.day
    reconciler = Reconciler(
        day_dir,
        tokens,
        grace_seconds=args.grace,
        stale_minutes=args.stale_minutes,
        jump_limit=args.jump_limit,
        eod_sample_size=args.eod_sample,
        budget=RateBudget(args.rate_capacity, args.rate_per_second),
    )
    reconciler.run_forever()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()

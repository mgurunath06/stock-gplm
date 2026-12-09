"""Event-log driven strategy engine used by the Phase 2 child process."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta
import json
import os
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from .. import strategy_dsl as dsl
from ..eventlog import Event, EventLog, Signal
from ..live_lab import (INDEX_STORE, TFS, build_frame, daily_frame, evaluate_strategy_frame,
                        load_strats, signal_is_actionable)
from ..settings import live_settings
from ..trace import build_trace


IST = ZoneInfo("Asia/Kolkata")


class Engine:
    """Tail bars, evaluate the shared strategy path and persist idempotent decisions."""

    def __init__(
        self,
        event_log: EventLog,
        cursor_path: str | Path,
        strategies: Sequence[dict[str, Any]],
        *,
        day: str | None = None,
        history: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        daily_history: Mapping[str, pd.DataFrame] | None = None,
        calendar: Sequence[str] | None = None,
        live: Mapping[str, Any] | None = None,
        clock: Any = None,
    ) -> None:
        self.log = event_log
        self.cursor_path = Path(cursor_path)
        self.day = day or datetime.now(IST).date().isoformat()
        self.strategies = list(strategies)
        self.live = live_settings(live)
        self.clock = clock or (lambda: datetime.now(IST))
        self._daily = {str(symbol): frame.copy() for symbol, frame in (daily_history or {}).items()}
        self._calendar = tuple(sorted(str(item) for item in (calendar if calendar is not None else _nse_calendar())))
        self.cursor = self._read_cursor()
        self._bars: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        for symbol, rows in (history or {}).items():
            for row in rows:
                bar = _wire_bar(row)
                self._bars[symbol][bar["t"]] = bar
        self._evaluated: dict[tuple[str, str], str] = {}
        self._baseline_frames()
        if self.cursor:
            cursor_at = self.log.event_created_at(self.cursor)
            stale = bool(cursor_at and self._more_than_one_session_behind(str(cursor_at)[:10]))
            if stale:
                warm_from = (date.fromisoformat(self.day) - timedelta(days=90)).isoformat()
                for row in self.log.current_bars(minute_start_min=warm_from):
                    bar = _wire_bar(row)
                    self._bars[bar["s"]][bar["t"]] = bar
                self._baseline_frames()
                self._arm_latest_intraday()
                for symbol in sorted(self._bars):
                    self._evaluate_symbol(symbol)
                self._evaluate_settled_higher_timeframes()
                self.cursor = self.log.max_seq()
                self._write_cursor()
            else:
                for event in self.log.by_kind(("bar", "bar_correction"), seq_max=self.cursor):
                    self._apply_bar_event(event)
                self._baseline_frames()

    def _more_than_one_session_behind(self, cursor_day: str) -> bool:
        if self._calendar:
            return sum(cursor_day < item <= self.day for item in self._calendar) > 1
        start = date.fromisoformat(cursor_day) + timedelta(days=1)
        stop = date.fromisoformat(self.day)
        sessions = 0
        while start <= stop:
            sessions += start.weekday() < 5
            start += timedelta(days=1)
        return sessions > 1

    def process_once(self, *, limit: int | None = None) -> int:
        """Consume one bounded tail batch and return the number of input events observed."""

        # Freeze the upper bound before reading.  An event appended after this
        # snapshot must remain beyond the cursor for the next pass.
        top = self.log.max_seq()
        events = self.log.by_kind(
            ("bar", "bar_correction"), seq_min=self.cursor + 1, seq_max=top, limit=limit,
        )
        affected: set[str] = set()
        for event in events:
            symbol = self._apply_bar_event(event)
            if symbol is not None:
                affected.add(symbol)
            self.cursor = event.seq
        for symbol in sorted(affected):
            self._evaluate_symbol(symbol)
        self._evaluate_settled_higher_timeframes()
        if events:
            self._write_cursor()
            self.log.set_process_status("engine", {
                "state": "running", "cursor": self.cursor, "symbols": len(self._bars),
                "last_batch": len(events),
            })
        elif top > self.cursor:
            self.cursor = top
            self._write_cursor()
        return len(events)

    def _arm_latest_intraday(self) -> None:
        """Make only the latest completed candle eligible after a stale-cursor jump."""

        for symbol in self._bars:
            for timeframe, minutes in TFS.items():
                frame = self._frame(symbol, minutes)
                complete = frame[frame["complete"]] if not frame.empty else frame
                if len(complete) >= 2:
                    self._evaluated[(symbol, timeframe)] = str(complete["label"].iloc[-2])

    def _apply_bar_event(self, event: Event) -> str | None:
        if event.kind == "bar":
            payload = event.payload.get("bar")
        elif event.kind == "bar_correction":
            payload = event.payload.get("after")
        else:
            return None
        if not isinstance(payload, Mapping):
            return None
        bar = _wire_bar(payload)
        self._bars[bar["s"]][bar["t"]] = bar
        return bar["s"]

    def _baseline_frames(self) -> None:
        for symbol in self._bars:
            for timeframe, minutes in TFS.items():
                frame = self._frame(symbol, minutes)
                if not frame.empty:
                    complete = frame[frame["complete"]]
                    if not complete.empty:
                        self._evaluated[(symbol, timeframe)] = str(complete["label"].iloc[-1])
        now = _ist(self.clock())
        for symbol in self._daily:
            for timeframe in ("1d", "1w", "1mo"):
                frame = self._higher_frame(symbol, timeframe, now)
                # Reconsider the latest completed candle after a restart.  The event-log
                # idempotency key prevents a duplicate, while a signal completed while the
                # engine was down is still recovered exactly once.
                if len(frame) >= 2:
                    self._evaluated[(symbol, timeframe)] = str(frame["label"].iloc[-2])

    def _frame(self, symbol: str, minutes: int) -> pd.DataFrame:
        rows = sorted(self._bars[symbol].values(), key=lambda row: row["t"])
        return build_frame(rows, minutes, self.day)

    def _evaluate_symbol(self, symbol: str) -> None:
        for timeframe, minutes in TFS.items():
            frame = self._frame(symbol, minutes)
            if frame.empty:
                continue
            frame = frame[frame["complete"]].reset_index(drop=True)
            if len(frame) < 2:
                continue
            previous = self._evaluated.get((symbol, timeframe), "")
            newest = str(frame["label"].iloc[-1])
            if newest <= previous:
                continue
            ctx = dsl.Context.from_frame(frame, timeframe, True)
            for strategy in self.strategies:
                if timeframe not in strategy["tfs"] or not strategy["apply"](symbol, timeframe):
                    continue
                defaults = ({"entry_cutoff": self.live["short_entry_cutoff"],
                             "square_off": self.live["square_off"]}
                            if strategy["dir"] == "short" else None)
                evaluated = self._safe_evaluate(strategy, frame, ctx, symbol, timeframe, defaults)
                if evaluated is None:
                    continue
                self._record(strategy, symbol, timeframe, minutes, frame, ctx, evaluated, previous)
            self._evaluated[(symbol, timeframe)] = newest

    def _safe_evaluate(self, strategy: Mapping[str, Any], frame: pd.DataFrame, ctx: Any, symbol: str,
                       timeframe: str, defaults: Mapping[str, Any] | None) -> Any:
        """Evaluate one strategy; a strategy that cannot be evaluated (e.g. missing benchmark data) is skipped,
        logged once per strategy/timeframe, and never stops the other strategies."""

        try:
            if defaults is None:
                return evaluate_strategy_frame(strategy, frame, ctx, symbol, timeframe)
            return evaluate_strategy_frame(strategy, frame, ctx, symbol, timeframe, defaults)
        except Exception as exc:  # noqa: BLE001 - isolation is the point
            skipped = self.__dict__.setdefault("_skipped", set())
            key = (str(strategy.get("id")), timeframe)
            if key not in skipped:
                skipped.add(key)
                try:
                    self.log.append_note(f"engine-skip|{key[0]}|{timeframe}|{self.day}", {
                        "record_type": "engine_strategy_skipped", "strategy_id": key[0], "timeframe": timeframe,
                        "symbol": symbol, "day": self.day, "error": f"{type(exc).__name__}: {exc}"[:300]})
                except Exception:  # noqa: BLE001
                    pass
            return None

    def _evaluate_settled_higher_timeframes(self) -> None:
        """Evaluate full-history daily lanes only after their exchange candle is final."""

        now = _ist(self.clock())
        for symbol in sorted(self._daily):
            for timeframe in ("1d", "1w", "1mo"):
                frame = self._higher_frame(symbol, timeframe, now)
                if len(frame) < 2:
                    continue
                previous = self._evaluated.get((symbol, timeframe), "")
                newest = str(frame["label"].iloc[-1])
                if newest <= previous:
                    continue
                ctx = self._strategy_context(symbol, timeframe, frame, now)
                for strategy in self.strategies:
                    if timeframe not in strategy["tfs"] or not strategy["apply"](symbol, timeframe):
                        continue
                    evaluated = self._safe_evaluate(strategy, frame, ctx, symbol, timeframe, None)
                    if evaluated is None:
                        continue
                    self._record(strategy, symbol, timeframe, None, frame, ctx, evaluated, previous)
                self._evaluated[(symbol, timeframe)] = newest

    def _higher_frame(self, symbol: str, timeframe: str, now: datetime) -> pd.DataFrame:
        raw = self._daily.get(symbol)
        if raw is None:
            return pd.DataFrame()
        base = daily_frame(raw)
        current = self._current_minute_daily(symbol, now.date().isoformat())
        if current is not None and (base.empty or current["session"] not in set(base["session"].astype(str))):
            base = pd.concat([base, pd.DataFrame([current])], ignore_index=True).sort_values("session")
        if base.empty:
            return base
        settled = _settled_sessions(base, now, self._calendar)
        if timeframe == "1d":
            out = settled
        else:
            out = _completed_periods(settled, timeframe, now, self._calendar)
        if out.empty:
            return out
        out = out.copy()
        out["label"] = out["session"].astype(str)
        return out.reset_index(drop=True)

    def _current_minute_daily(self, symbol: str, session: str) -> dict[str, Any] | None:
        """Derive today's daily candle only from all 375 reconciled regular minutes."""

        key = next((item for item in (symbol, symbol.removesuffix("-EQ"), f"{symbol}-EQ")
                    if item in self._bars), None)
        if key is None:
            return None
        rows = [row for row in self._bars[key].values() if str(row["t"])[:10] == session]
        rows.sort(key=lambda row: row["t"])
        stamps = pd.to_datetime([row["t"] for row in rows]) if rows else pd.DatetimeIndex([])
        regular = [row for row, stamp in zip(rows, stamps, strict=True)
                   if time(9, 15) <= stamp.time() <= time(15, 29)]
        if len(regular) != 375 or len({row["t"] for row in regular}) != 375:
            return None
        end = pd.Timestamp(f"{session} 15:30", tz=IST).value
        return {
            "session": session, "open": regular[0]["o"],
            "high": max(row["h"] for row in regular), "low": min(row["l"] for row in regular),
            "close": regular[-1]["c"], "volume": sum(row["v"] for row in regular),
            "end_ns": end, "avail_ns": end,
        }

    def _strategy_context(
        self, symbol: str, timeframe: str, frame: pd.DataFrame, now: datetime,
    ) -> dsl.Context:
        def context_for(other: str, wanted: str) -> dsl.Context | None:
            key = self._daily_symbol(other)
            if key is None:
                return None
            other_frame = self._higher_frame(key, wanted, now)
            if other_frame.empty:
                return None
            return self._strategy_context(key, wanted, other_frame, now)

        return dsl.Context.from_frame(
            frame, timeframe, False,
            benchmark_loader=lambda benchmark, wanted: context_for(benchmark, wanted),
            htf_loader=lambda wanted: context_for(symbol, wanted),
        )

    def _daily_symbol(self, symbol: str) -> str | None:
        canonical = str(symbol).upper().removesuffix("-EQ")
        candidates = (canonical, f"{canonical}-EQ", INDEX_STORE.get(canonical, ""),
                      f"{INDEX_STORE.get(canonical, '')}-EQ")
        return next((item for item in candidates if item and item in self._daily), None)

    def _record(
        self,
        strategy: dict[str, Any],
        symbol: str,
        timeframe: str,
        minutes: int | None,
        frame: pd.DataFrame,
        ctx: dsl.Context,
        evaluated: Any,
        previous: str,
    ) -> None:
        signals = np.asarray(evaluated.signals, dtype=bool)
        trades = {int(row["signal_t"]): row for row in evaluated.trades}
        definition = strategy["definition"]
        version = str(definition.version)
        for index in range(1, len(signals)):
            bar_time = str(frame["label"].iloc[index])
            if bar_time <= previous or not signals[index] or signals[index - 1]:
                continue
            if strategy["dir"] == "short" and minutes is not None:
                cutoff = str((strategy.get("exit") or {}).get("entry_cutoff", self.live["short_entry_cutoff"]))
                close_time = (pd.Timestamp(bar_time) + pd.Timedelta(minutes=minutes)).strftime("%H:%M")
                if close_time > cutoff:
                    continue
            trade = trades.get(index)
            payload = {
                "direction": strategy["dir"], "strategy_state": strategy.get("state", "Active"),
                "signal_index": index,
                "catch_up": (not signal_is_actionable(bar_time, minutes, self.clock())
                             if minutes is not None else not self._higher_actionable(bar_time)),
            }
            if trade is not None:
                payload.update({
                    "entry": _number(trade.get("entry_price")), "reference_entry": _number(trade.get("reference_entry")),
                    "stop": _number(trade.get("stop")), "target": _number(trade.get("target")),
                    "state": "PENDING_ENTRY" if trade.get("exit_reason") == "PENDING_ENTRY" else "OPEN",
                })
            self.log.append_signal(Signal(definition.id, version, symbol, timeframe, bar_time, payload))
            key = f"{definition.id}|{version}|{symbol}|{timeframe}|{bar_time}"
            self.log.append_trace(key, build_trace(definition, ctx, index, bar_time))
            alert = {"key": key, "strategy": definition.id, "version": version, "symbol": symbol,
                     "timeframe": timeframe, "bar_time": bar_time, **payload}
            self.log.append_alert(key, alert)
            if strategy.get("state", "Active") == "Active":
                self.log.append_note(key, {
                    "kind": "SETUP", "key": key, "symbol": symbol, "timeframe": timeframe,
                    "strategy": definition.id, "version": version, "strategy_states": ["Active"],
                    "catch_up": payload["catch_up"],
                    # what the phone shows (notify_ntfy reads title and message)
                    "title": f"{symbol} {'BUY' if strategy['dir'] == 'long' else 'SELL'} {timeframe} · "
                             f"{definition.doc.get('name') or definition.id}",
                    "message": _note_message(payload, bar_time),
                })

    def _higher_actionable(self, bar_session: str) -> bool:
        now = _ist(self.clock())
        following = next((item for item in self._calendar if item > bar_session), None)
        return following is None or now < datetime.combine(date.fromisoformat(following), time(9, 15), IST)

    def _read_cursor(self) -> int:
        try:
            return max(0, int(json.loads(self.cursor_path.read_text(encoding="utf-8"))["seq"]))
        except (OSError, KeyError, TypeError, ValueError):
            return 0

    def _write_cursor(self) -> None:
        self.cursor_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cursor_path.with_name(f".{self.cursor_path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"seq": self.cursor}, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.cursor_path)


def _note_message(payload: Mapping[str, Any], bar_time: str) -> str:
    def price(name: str) -> str:
        value = payload.get(name)
        return f"{float(value):.2f}" if isinstance(value, (int, float)) else "-"

    entry = payload.get("entry") if payload.get("entry") is not None else payload.get("reference_entry")
    basis = "next open (reference: signal close)" if payload.get("entry") is None else "entry"
    entry_text = f"{float(entry):.2f}" if isinstance(entry, (int, float)) else "-"
    return (f"Signal candle {bar_time[11:16] or bar_time} · {basis} {entry_text} · stop {price('stop')} · "
            f"target {price('target')}")


def _wire_bar(row: Mapping[str, Any]) -> dict[str, Any]:
    raw_time = str(row.get("t", row.get("minute_start")))
    parsed_time = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
    if parsed_time.tzinfo is not None:
        parsed_time = parsed_time.astimezone(IST).replace(tzinfo=None)
    return {
        "s": str(row.get("s", row.get("symbol"))),
        "t": parsed_time.replace(second=0, microsecond=0).isoformat(timespec="minutes"),
        "o": float(row.get("o", row.get("open"))), "h": float(row.get("h", row.get("high"))),
        "l": float(row.get("l", row.get("low"))), "c": float(row.get("c", row.get("close"))),
        "v": float(row.get("v", row.get("volume"))),
    }


def _number(value: Any) -> float | None:
    if value is None:
        return None
    number = float(value)
    return number if np.isfinite(number) else None


def _ist(value: datetime) -> datetime:
    return value.replace(tzinfo=IST) if value.tzinfo is None else value.astimezone(IST)


def _nse_calendar() -> list[str]:
    from ..trading_calendar import load

    return load()


def _settled_sessions(frame: pd.DataFrame, now: datetime, calendar: Sequence[str]) -> pd.DataFrame:
    today = now.date().isoformat()
    trading_days = set(calendar)
    settled_today = today in trading_days and now.time() >= time(15, 35)
    sessions = frame["session"].astype(str)
    return frame[(sessions < today) | ((sessions == today) & settled_today)].reset_index(drop=True)


def _completed_periods(
    daily: pd.DataFrame, timeframe: str, now: datetime, calendar: Sequence[str],
) -> pd.DataFrame:
    if daily.empty:
        return pd.DataFrame()
    f = daily.copy()
    dates = pd.to_datetime(f["session"])
    period_freq = "W-FRI" if timeframe == "1w" else "M"
    f["period"] = dates.dt.to_period(period_freq)
    current = pd.Period(now.date(), freq=period_freq)
    calendar_by_period: dict[pd.Period, str] = {}
    for item in calendar:
        parsed = pd.Timestamp(item)
        calendar_by_period[parsed.to_period(period_freq)] = item
    completed: list[pd.Period] = []
    for period, rows in f.groupby("period", sort=True):
        last_session = str(rows["session"].iloc[-1])
        if period < current:
            completed.append(period)
            continue
        expected = calendar_by_period.get(period)
        if (period == current and expected == last_session
                and now >= datetime.combine(date.fromisoformat(expected), time(15, 35), IST)):
            completed.append(period)
    f = f[f["period"].isin(completed)]
    if f.empty:
        return pd.DataFrame()
    out = f.groupby("period", sort=True).agg(
        session=("session", "last"), open=("open", "first"), high=("high", "max"),
        low=("low", "min"), close=("close", "last"), volume=("volume", "sum"),
    ).reset_index(drop=True)
    end = pd.to_datetime(out["session"]) + pd.Timedelta(hours=15, minutes=30)
    out["end_ns"] = end.dt.tz_localize(IST).astype("int64")
    out["avail_ns"] = out["end_ns"]
    return out


def _default_engine(log: EventLog, cursor: Path) -> Engine:
    from ..live_lab import REPO
    from ..settings import load

    settings = load(REPO / "config" / "app" / "gplm.windows.json")
    research = settings.section("research")
    home = Path(research.get("strategy_library_home") or (settings.home / "strategy-library"))
    strategies, _inventory = load_strats([REPO / "config" / "strategies" / "library"], home)
    day = datetime.now(IST).date().isoformat()
    history, daily_history = _load_histories(settings, day)
    return Engine(log, cursor, strategies, day=day, history=history, daily_history=daily_history,
                  live=settings.section("live"))


def _load_warm_history(settings: Any, day: str) -> dict[str, list[dict[str, Any]]]:
    """Load only the configured 60-session minute baseline used by S14."""

    return _load_histories(settings, day)[0]


def _load_histories(
    settings: Any, day: str,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, pd.DataFrame]]:
    """Load bounded minute warm-up and unbounded canonical daily history in one ingest pass."""

    from ..context import App
    from ..ingest import Ingestor
    from ..live_lab import REPO

    watchlist = REPO / "deploy" / "oracle" / "live" / "watchlist.txt"
    symbols = sorted({
        item.upper().removesuffix("-EQ")
        for line in watchlist.read_text(encoding="utf-8").splitlines()
        for item in line.split("#", 1)[0].split()
    })
    app = App(settings.path, quiet=True)
    ingestor = Ingestor(app.s, app.db)
    keep = int(settings.section("live")["minute_history_sessions"])
    result: dict[str, list[dict[str, Any]]] = {}
    daily_result: dict[str, pd.DataFrame] = {}
    try:
        for symbol in symbols:
            try:
                data = ingestor.ingest(symbol)
            except Exception:
                continue
            daily_result[symbol] = data.daily[["date", "open", "high", "low", "close", "volume"]].copy()
            minute = data.minute.copy()
            if minute.empty:
                continue
            minute["session"] = minute["session"].astype(str)
            # ingest minute rows carry start_ns, not a ts column (live_lab derives ts the same way)
            minute["ts"] = pd.to_datetime(minute["start_ns"], utc=True).dt.tz_convert(IST)
            minute = minute[minute["session"] < day]
            sessions = sorted(minute["session"].unique())[-keep:]
            minute = minute[minute["session"].isin(sessions)]
            result[symbol] = [{
                "s": symbol, "t": row.ts.strftime("%Y-%m-%dT%H:%M"),
                "o": float(row.open), "h": float(row.high), "l": float(row.low),
                "c": float(row.close), "v": float(row.volume),
            } for row in minute.itertuples(index=False)]
    finally:
        app.close()
    return result, daily_result


def main() -> int:
    from ..receiver import control_home, event_log_path
    import time

    with EventLog(event_log_path()) as log:
        cursor = control_home() / "engine-cursor.json"
        log.set_process_status("engine", {"state": "starting"})
        engine = _default_engine(log, cursor)
        log.set_process_status("engine", {
            "state": "running", "cursor": engine.cursor, "symbols": len(engine._bars), "last_batch": 0,
        })
        while True:
            engine.process_once(limit=5_000)
            time.sleep(0.25)


__all__ = ["Engine", "main"]

"""Event-log driven strategy engine used by the Phase 2 child process."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime
import json
import os
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from .. import strategy_dsl as dsl
from ..eventlog import Event, EventLog, Signal
from ..live_lab import TFS, build_frame, evaluate_strategy_frame, load_strats, signal_is_actionable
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
        live: Mapping[str, Any] | None = None,
        clock: Any = None,
    ) -> None:
        self.log = event_log
        self.cursor_path = Path(cursor_path)
        self.day = day or datetime.now(IST).date().isoformat()
        self.strategies = list(strategies)
        self.live = live_settings(live)
        self.clock = clock or (lambda: datetime.now(IST))
        self.cursor = self._read_cursor()
        self._bars: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        for symbol, rows in (history or {}).items():
            for row in rows:
                bar = _wire_bar(row)
                self._bars[symbol][bar["t"]] = bar
        self._evaluated: dict[tuple[str, str], str] = {}
        self._baseline_frames()
        if self.cursor:
            for event in self.log.tail(0):
                if event.seq > self.cursor:
                    break
                self._apply_bar_event(event)
            self._baseline_frames()

    def process_once(self, *, limit: int | None = None) -> int:
        """Consume one bounded tail batch and return the number of input events observed."""

        events = self.log.tail(self.cursor, limit=limit)
        affected: set[str] = set()
        for event in events:
            symbol = self._apply_bar_event(event)
            if symbol is not None:
                affected.add(symbol)
            self.cursor = event.seq
        for symbol in sorted(affected):
            self._evaluate_symbol(symbol)
        if events:
            self._write_cursor()
            self.log.set_process_status("engine", {
                "state": "running", "cursor": self.cursor, "symbols": len(self._bars),
                "last_batch": len(events),
            })
        return len(events)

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
                evaluated = evaluate_strategy_frame(strategy, frame, ctx, symbol, timeframe, defaults)
                self._record(strategy, symbol, timeframe, minutes, frame, ctx, evaluated, previous)
            self._evaluated[(symbol, timeframe)] = newest

    def _record(
        self,
        strategy: dict[str, Any],
        symbol: str,
        timeframe: str,
        minutes: int,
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
            if strategy["dir"] == "short":
                cutoff = str((strategy.get("exit") or {}).get("entry_cutoff", self.live["short_entry_cutoff"]))
                close_time = (pd.Timestamp(bar_time) + pd.Timedelta(minutes=minutes)).strftime("%H:%M")
                if close_time > cutoff:
                    continue
            trade = trades.get(index)
            payload = {
                "direction": strategy["dir"], "strategy_state": strategy.get("state", "Active"),
                "signal_index": index, "catch_up": not signal_is_actionable(bar_time, minutes, self.clock()),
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
    return {
        "s": str(row.get("s", row.get("symbol"))),
        "t": str(row.get("t", row.get("minute_start"))),
        "o": float(row.get("o", row.get("open"))), "h": float(row.get("h", row.get("high"))),
        "l": float(row.get("l", row.get("low"))), "c": float(row.get("c", row.get("close"))),
        "v": float(row.get("v", row.get("volume"))),
    }


def _number(value: Any) -> float | None:
    if value is None:
        return None
    number = float(value)
    return number if np.isfinite(number) else None


def _default_engine(log: EventLog, cursor: Path) -> Engine:
    from ..live_lab import REPO
    from ..settings import load

    settings = load(REPO / "config" / "app" / "gplm.windows.json")
    research = settings.section("research")
    home = Path(research.get("strategy_library_home") or (settings.home / "strategy-library"))
    strategies, _inventory = load_strats([REPO / "config" / "strategies" / "library"], home)
    day = datetime.now(IST).date().isoformat()
    history = _load_warm_history(settings, day)
    return Engine(log, cursor, strategies, day=day, history=history, live=settings.section("live"))


def _load_warm_history(settings: Any, day: str) -> dict[str, list[dict[str, Any]]]:
    """Load only the configured 60-session minute baseline used by S14."""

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
    for symbol in symbols:
        try:
            minute = ingestor.ingest(symbol).minute.copy()
        except Exception:
            continue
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
    return result


def main() -> int:
    from ..receiver import control_home, event_log_path
    import time

    with EventLog(event_log_path()) as log:
        engine = _default_engine(log, control_home() / "engine-cursor.json")
        log.set_process_status("engine", {"state": "starting", "cursor": engine.cursor})
        while True:
            engine.process_once(limit=5_000)
            time.sleep(0.25)


__all__ = ["Engine", "main"]

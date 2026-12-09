"""API-process notifier and paper-tracker loop."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, time, timedelta
import json
import time as _clock
import os
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..drift import alerts_muted
from ..eventlog import Event, EventLog
from ..notify_ntfy import NtfyNotifier
from ..paper import run_paper_tracker


IST = ZoneInfo("Asia/Kolkata")


def _by_kind(log: Any, kinds: tuple[str, ...], *, seq_min: int | None = None) -> list[Event]:
    reader = getattr(log, "by_kind", None)
    if callable(reader):
        return list(reader(kinds, seq_min=seq_min) if seq_min is not None else reader(kinds))
    rows = [event for event in log.tail(since=0) if event.kind in kinds]
    return [event for event in rows if seq_min is None or event.seq >= seq_min]


def _max_seq(log: Any) -> int:
    reader = getattr(log, "max_seq", None)
    if callable(reader):
        return int(reader())
    rows = list(log.tail(since=0))
    return max((int(event.seq) for event in rows), default=0)


class ApiWorker:
    """Run bounded notifier and paper work; callers control the one-minute cadence."""

    def __init__(self, event_log: EventLog, cursor_path: str | Path, notifier: NtfyNotifier) -> None:
        self.event_log = event_log
        self.cursor_path = Path(cursor_path)
        self.notifier = notifier
        self.cursor = self._read_cursor()

    def process_once(self) -> dict[str, int]:
        published = 0
        events = _by_kind(self.event_log, ("note",), seq_min=self.cursor + 1)
        for event in events:
            if event.kind == "note":
                note = event.payload.get("payload")
                if isinstance(note, Mapping) and self._publishable(note, event.payload):
                    phone_note = _phone_note(note, event.payload, event.seq)
                    if self.notifier.publish(phone_note):
                        published += 1
                        self.event_log.append_note(
                            f"phone-push|{event.seq}",
                            {"record_type": "phone_push", "source_seq": event.seq,
                             "notification": phone_note},
                        )
        latest = _max_seq(self.event_log)
        if latest > self.cursor:
            self.cursor = latest
            self._write_cursor()
        return {"published": published, "paper_outcomes": run_open_paper_trackers(self.event_log)}

    def _publishable(self, note: Mapping[str, Any], envelope: Mapping[str, Any]) -> bool:
        raw_states = note.get("strategy_states", note.get("strategy_state", ()))
        if isinstance(raw_states, str):
            states = {raw_states}
        elif isinstance(raw_states, Mapping):
            states = {str(value) for value in raw_states.values()}
        else:
            try:
                states = {str(value.get("state") if isinstance(value, Mapping) else value) for value in raw_states}
            except TypeError:
                states = set()
        if "Active" not in states or bool(note.get("catch_up", False)):
            return False
        strategy = str(note.get("strategy", note.get("strategy_id", "")))
        version = str(note.get("version", note.get("strategy_version", "")))
        key = str(note.get("key", envelope.get("key", "")))
        if (not strategy or not version) and key:
            parts = key.split("|")
            if len(parts) >= 2:
                strategy = strategy or parts[0]
                version = version or parts[1]
        return not (strategy and version and (
            alerts_muted(self.event_log, strategy, version) or not self._push_enabled(strategy)
        ))

    def _push_enabled(self, strategy_id: str) -> bool:
        enabled = True
        for event in _by_kind(self.event_log, ("note",)):
            payload = event.payload.get("payload")
            if (event.kind == "note" and isinstance(payload, Mapping)
                    and payload.get("record_type") == "strategy_alert_setting"
                    and str(payload.get("strategy_id", "")) == strategy_id):
                enabled = bool(payload.get("enabled", False))
        return enabled

    def _read_cursor(self) -> int:
        try:
            return max(0, int(json.loads(self.cursor_path.read_text(encoding="utf-8"))["seq"]))
        except (FileNotFoundError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            return 0

    def _write_cursor(self) -> None:
        self.cursor_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.cursor_path.with_name(f".{self.cursor_path.name}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps({"seq": self.cursor}, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temporary, self.cursor_path)


def _phone_note(note: Mapping[str, Any], envelope: Mapping[str, Any], event_seq: int) -> dict[str, Any]:
    """Attach only the non-secret identifiers needed by Android notification actions."""

    result = dict(note)
    kind = str(result.get("kind", "system")).strip().lower().replace("-", "_")
    result["kind"] = kind
    if kind in {"setup", "signal"}:
        result["signal_id"] = str(result.get("signal_id", result.get("key", envelope.get("key", event_seq))))
        result["symbol"] = str(result.get("symbol", ""))
        result["strategy_id"] = str(result.get("strategy_id", result.get("strategy", "")))
        result["strategy_version"] = str(result.get("strategy_version", result.get("version", "")))
    if kind.startswith("drift"):
        result["drift_decision_id"] = str(
            result.get("drift_decision_id", result.get("decision_id", envelope.get("key", event_seq)))
        )
        result["strategy_id"] = str(result.get("strategy_id", result.get("strategy", "")))
        result["strategy_version"] = str(result.get("strategy_version", result.get("version", "")))
    for key in tuple(result):
        if "token" in str(key).casefold() or "secret" in str(key).casefold():
            result.pop(key, None)
    return result

PAPER_ERRORS: dict[str, int] = {}


def run_open_paper_trackers(event_log: EventLog) -> int:
    """Run S26 once per open alert with its own timeframe's completed EMA20."""

    decisions = _by_kind(event_log, ("alert", "outcome"))
    closed = {
        str(event.payload.get("key", ""))
        for event in decisions
        if event.kind == "outcome"
    }
    alerts = [
        event for event in decisions
        if event.kind == "alert" and str(event.payload.get("key", "")) not in closed
    ]
    if not alerts:
        return 0
    bars = _by_kind(event_log, ("bar", "bar_correction"), seq_min=min(event.seq for event in alerts))
    # Index bars by symbol ONCE per cycle and enrich each (symbol, timeframe) ONCE: scanning every event for every
    # open alert was O(alerts x events) and starved the API request threads of the GIL for 30-40 s per cycle.
    bars_by_symbol: dict[str, list[Event]] = {}
    for event in sorted(bars, key=lambda item: item.seq):
        field = "bar" if event.kind == "bar" else "after"
        payload = event.payload.get(field)
        if isinstance(payload, Mapping):
            bars_by_symbol.setdefault(str(payload.get("symbol", payload.get("s", ""))), []).append(event)
    enriched: dict[tuple[str, str], list[Event]] = {}
    written = 0
    for position, alert_event in enumerate(alerts):
        alert = alert_event.payload.get("payload")
        if not isinstance(alert, Mapping):
            continue
        if position % 10 == 0:
            _clock.sleep(0.005)  # let request threads run between alerts
        try:
            symbol = str(alert.get("symbol", ""))
            timeframe = str(alert.get("timeframe", "1m"))
            cache_key = (symbol, timeframe)
            if cache_key not in enriched:
                enriched[cache_key] = _enrich_events(bars_by_symbol.get(symbol, []), alert_event, timeframe)[1:]
            view = _PaperView.__new__(_PaperView)
            view.target = event_log
            view.events = [alert_event, *enriched[cache_key]]
            written += run_paper_tracker(view)  # type: ignore[arg-type]
        except Exception as exc:  # noqa: BLE001 - one bad alert must never take the API down, but never hide it
            PAPER_ERRORS[type(exc).__name__ + ": " + str(exc)[:160]] = PAPER_ERRORS.get(type(exc).__name__ + ": " + str(exc)[:160], 0) + 1
            continue
    return written


class _PaperView:
    """One-alert EventLog view, needed because S26 groups bars only by symbol."""

    def __init__(self, target: EventLog, events: list[Event], alert: Event, timeframe: str) -> None:
        self.target = target
        self.events = _enrich_events(events, alert, timeframe)

    def tail(self, since: int = 0, *, limit: int | None = None) -> list[Event]:
        rows = [event for event in self.events if event.seq > since]
        return rows if limit is None else rows[:limit]

    def append_outcome(self, key: str, payload: Mapping[str, Any], *, signal_id: int | None = None) -> int | None:
        return self.target.append_outcome(key, payload, signal_id=signal_id)

    def append_trade_open(self, key: str, payload: Mapping[str, Any]) -> int | None:
        return self.target.append_trade_open(key, payload)


def _enrich_events(events: list[Event], alert: Event, timeframe: str) -> list[Event]:
    alert_payload = alert.payload.get("payload")
    symbol = str(alert_payload.get("symbol", "")) if isinstance(alert_payload, Mapping) else ""
    bars: list[tuple[Event, Mapping[str, Any]]] = []
    for event in events:
        if event.kind not in {"bar", "bar_correction"}:
            continue
        field = "bar" if event.kind == "bar" else "after"
        payload = event.payload.get(field)
        if isinstance(payload, Mapping) and str(payload.get("symbol", payload.get("s", ""))) == symbol:
            bars.append((event, payload))
    ema = _completed_ema20([payload for _event, payload in bars], timeframe)
    result = [alert]
    for event, payload in bars:
        field = "bar" if event.kind == "bar" else "after"
        minute = str(payload.get("minute_start", payload.get("t", "")))
        updated = dict(payload)
        updated["ema20"] = ema.get(minute)
        envelope = dict(event.payload)
        envelope[field] = updated
        result.append(Event(event.seq, event.kind, event.created_at, envelope))
    return result


def _completed_ema20(rows: list[Mapping[str, Any]], timeframe: str) -> dict[str, float | None]:
    parsed = sorted(
        ((_timestamp(row.get("minute_start", row.get("t"))), row) for row in rows),
        key=lambda pair: pair[0],
    )
    groups: dict[tuple[Any, int], list[tuple[datetime, Mapping[str, Any]]]] = {}
    size = _timeframe_minutes(timeframe)
    if size is None:
        for stamp, row in parsed:
            groups.setdefault((stamp.date(), 0), []).append((stamp, row))
    else:
        for stamp, row in parsed:
            anchor = stamp.replace(hour=9, minute=15, second=0, microsecond=0)
            index = int((stamp - anchor).total_seconds() // 60) // size
            groups.setdefault((stamp.date(), index), []).append((stamp, row))
    answer: dict[str, float | None] = {}
    current: float | None = None
    alpha = 2.0 / 21.0
    for _key, group in sorted(groups.items()):
        group.sort(key=lambda pair: pair[0])
        complete = _complete_group(group, size)
        for stamp, row in group:
            minute = str(row.get("minute_start", row.get("t", stamp.isoformat())))
            answer[minute] = current
        if complete:
            close = float(group[-1][1].get("close", group[-1][1].get("c")))
            current = close if current is None else alpha * close + (1.0 - alpha) * current
            minute = str(group[-1][1].get("minute_start", group[-1][1].get("t", "")))
            answer[minute] = current
    return answer


def _complete_group(group: list[tuple[datetime, Mapping[str, Any]]], size: int | None) -> bool:
    if size is None:
        return bool(group) and group[-1][0].time() >= time(15, 29)
    if len(group) != size:
        return False
    return all(group[index][0] - group[index - 1][0] == timedelta(minutes=1) for index in range(1, len(group)))


def _timeframe_minutes(timeframe: str) -> int | None:
    value = timeframe.casefold()
    if value.endswith("m"):
        return int(value[:-1])
    if value.endswith("h"):
        return int(value[:-1]) * 60
    if value.endswith(("d", "w", "mo")):
        return None  # daily / weekly / monthly lanes: no intraday grouping
    raise ValueError(f"unsupported paper timeframe: {timeframe!r}")


def _timestamp(value: Any) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    local = parsed.replace(tzinfo=IST) if parsed.tzinfo is None else parsed.astimezone(IST)
    return local.replace(tzinfo=None)


__all__ = ["ApiWorker", "run_open_paper_trackers"]

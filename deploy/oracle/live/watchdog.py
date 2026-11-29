#!/usr/bin/env python3
"""Watch the private PC heartbeat and relay Oracle system alerts."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, time as clock_time
from pathlib import Path
from threading import Event
from typing import Any, Protocol
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen

import readiness


LOGGER = logging.getLogger(__name__)
IST = readiness.IST
ROOT = Path.home() / "gplm-live"
HEARTBEAT_TOPIC = "gplm-heartbeat"
SYSTEM_TOPIC = "gplm-system"
WATCH_START = clock_time(9, 0)
WATCH_END = clock_time(15, 40)
SILENT_AFTER_SECONDS = 3 * 60


class Poller(Protocol):
    def __call__(self, since: str) -> tuple[Sequence[Mapping[str, Any]], str]: ...


class Alerter(Protocol):
    def __call__(self, title: str, message: str) -> None: ...


class NtfyClient:
    """Authenticated client for the loopback-only ntfy listener."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 5.0,
        open_url: Callable[..., Any] = urlopen,
    ) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
            raise ValueError("watchdog ntfy URL must be loopback HTTP")
        if not token:
            raise ValueError("watchdog ntfy token is required")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._open_url = open_url

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def poll(self, since: str) -> tuple[list[dict[str, Any]], str]:
        query = urlencode({"poll": "1", "since": since})
        request = Request(
            f"{self.base_url}/{quote(HEARTBEAT_TOPIC)}/json?{query}",
            headers=self._headers,
            method="GET",
        )
        with self._open_url(request, timeout=self.timeout) as response:
            raw = response.read().decode("utf-8")
        messages: list[dict[str, Any]] = []
        next_since = since
        for line in raw.splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                LOGGER.warning("ignored malformed ntfy poll row")
                continue
            if not isinstance(row, dict):
                continue
            event_id = row.get("id")
            if event_id:
                next_since = str(event_id)
            if row.get("event", "message") == "message":
                messages.append(row)
        return messages, next_since

    def alert(self, title: str, message: str) -> None:
        body = json.dumps(
            {
                "topic": SYSTEM_TOPIC,
                "title": title,
                "message": message,
                "priority": 5 if title == "PC silent" else 4,
                "tags": ["rotating_light" if title == "PC silent" else "gear"],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        request = Request(
            self.base_url,
            data=body,
            headers={**self._headers, "Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with self._open_url(request, timeout=self.timeout) as response:
            response.read(1)


class ReadinessAlertSource:
    """Apply S18's alert hook to successive readiness snapshots."""

    def __init__(self, root: Path = ROOT) -> None:
        self.root = root
        self._day: str | None = None
        self._previous: Mapping[str, Any] | None = None

    def __call__(self, now: datetime) -> list[str]:
        day = now.astimezone(IST).date().isoformat()
        if day != self._day:
            self._day = day
            self._previous = None
        path = self.root / "data" / day / "readiness.json"
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return []
        if not isinstance(current, dict):
            return []
        alerts = readiness.new_alert_messages(self._previous, current)
        self._previous = current
        return alerts


class Watchdog:
    """State machine that alerts once on silence and once on recovery."""

    def __init__(
        self,
        poller: Poller,
        alerter: Alerter,
        readiness_alerts: Callable[[datetime], Sequence[str]],
        *,
        now: Callable[[], datetime] = readiness.now_ist,
        decide: Callable[[datetime, Path], Any] = readiness.calendar_decision,
        calendar_dir: Path = readiness.DEFAULT_CALENDAR_DIR,
    ) -> None:
        self._poller = poller
        self._alerter = alerter
        self._readiness_alerts = readiness_alerts
        self._now = now
        self._decide = decide
        self._calendar_dir = calendar_dir
        self._since = "10m"
        self._latest_beat: datetime | None = None
        self._watch_started: datetime | None = None
        self._silent = False
        self._forwarded_readiness: set[str] = set()

    def _in_watch_window(self, now: datetime) -> bool:
        decision = self._decide(now, self._calendar_dir)
        local_time = now.astimezone(IST).time().replace(tzinfo=None)
        return decision.start is not None and WATCH_START <= local_time <= WATCH_END

    def _poll(self) -> bool:
        previous = self._latest_beat
        messages, self._since = self._poller(self._since)
        for message in messages:
            try:
                received = datetime.fromtimestamp(float(message["time"]), tz=IST)
            except (KeyError, TypeError, ValueError, OSError):
                continue
            if self._latest_beat is None or received > self._latest_beat:
                self._latest_beat = received
        return self._latest_beat is not None and self._latest_beat != previous

    def step(self) -> None:
        current = self._now().astimezone(IST)
        try:
            new_beat = self._poll()
        except Exception:
            LOGGER.exception("ntfy heartbeat poll failed")
            new_beat = False

        try:
            readiness_messages = self._readiness_alerts(current)
        except Exception:
            LOGGER.exception("readiness alert check failed")
            readiness_messages = []
        for message in readiness_messages:
            if message in self._forwarded_readiness:
                continue
            try:
                self._alerter("Feed readiness", message)
            except Exception:
                LOGGER.exception("readiness alert publish failed")
                continue
            self._forwarded_readiness.add(message)

        if not self._in_watch_window(current):
            self._watch_started = None
            self._silent = False
            return
        if self._watch_started is None:
            self._watch_started = current

        if self._silent and new_beat:
            try:
                self._alerter("PC back", "Stock GPLM PC heartbeat resumed")
            except Exception:
                LOGGER.exception("PC recovery alert publish failed")
                return
            self._silent = False
            return

        baseline = max(
            value
            for value in (self._latest_beat, self._watch_started)
            if value is not None
        )
        if not self._silent and (current - baseline).total_seconds() >= SILENT_AFTER_SECONDS:
            try:
                self._alerter(
                    "PC silent", "No Stock GPLM PC heartbeat received for 3 minutes"
                )
            except Exception:
                LOGGER.exception("PC silence alert publish failed")
                return
            self._silent = True

    def run_forever(self, interval: float = 60.0) -> None:
        stopped = Event()
        while True:
            self.step()
            stopped.wait(interval)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    url = os.environ.get("GPLM_NTFY_URL", "http://127.0.0.1:2586")
    token = os.environ.get("GPLM_NTFY_TOKEN", "")
    client = NtfyClient(url, token)
    watchdog = Watchdog(client.poll, client.alert, ReadinessAlertSource())
    watchdog.run_forever()


if __name__ == "__main__":
    main()

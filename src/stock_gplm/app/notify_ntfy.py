"""Non-blocking ntfy publisher for live Stock GPLM notes."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version as package_version
import json
import logging
import os
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Thread
import time
from typing import Any, Protocol
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


LOGGER = logging.getLogger(__name__)

ALERT_TOPIC = "gplm-alerts"
SYSTEM_TOPIC = "gplm-system"
HEARTBEAT_TOPIC = "gplm-heartbeat"
_STOP = object()
_LOAD_CONFIG = object()


class Transport(Protocol):
    """Small transport seam used by the network-free tests."""

    def __call__(
        self, url: str, body: bytes, headers: Mapping[str, str], timeout: float
    ) -> None: ...


@dataclass(frozen=True)
class NtfyConfig:
    url: str
    token: str


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (FileNotFoundError, OSError):
        return values
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def load_config(
    environ: Mapping[str, str] | None = None, env_file: Path | None = None
) -> NtfyConfig | None:
    """Load secrets from process environment, then the external user env file."""

    env = os.environ if environ is None else environ
    if env_file is None:
        appdata = env.get("APPDATA")
        env_file = (
            Path(appdata) / "stock-gplm" / "ntfy.env" if appdata else Path("__missing__")
        )
    file_values = _read_env_file(env_file)
    url = env.get("GPLM_NTFY_URL") or file_values.get("GPLM_NTFY_URL")
    token = env.get("GPLM_NTFY_TOKEN") or file_values.get("GPLM_NTFY_TOKEN")
    if not url or not token:
        return None
    return NtfyConfig(url=url.rstrip("/"), token=token)


def _states(note: Mapping[str, Any]) -> set[str] | None:
    raw_states = note.get("strategy_states")
    if raw_states is None:
        return None
    if isinstance(raw_states, str):
        raw_states = [raw_states]
    elif isinstance(raw_states, Mapping):
        raw_states = raw_states.values()
    elif not isinstance(raw_states, Sequence):
        raw_states = [raw_states]
    states: set[str] = set()
    for value in raw_states:
        if isinstance(value, Mapping):
            value = value.get("state")
        if value is not None:
            states.add(str(value))
    return states


def _note_kind(note: Mapping[str, Any]) -> str:
    return str(note.get("kind", "SYSTEM")).strip().upper().replace("-", "_")


def build_payload(note: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a live-lab note to ntfy's JSON publish representation."""

    kind = _note_kind(note)
    direction = str(note.get("direction", "")).upper()
    readiness_auth_failure = kind in {"READINESS_AUTH_FAILURE", "AUTH_FAILURE"} or (
        kind == "READINESS" and str(note.get("status", "")).upper() == "AUTH_FAILURE"
    )
    topic = ALERT_TOPIC if kind in {"SETUP", "OUTCOME"} else SYSTEM_TOPIC
    if readiness_auth_failure:
        priority = 5
        default_tags = ["rotating_light", "lock"]
    elif kind == "SETUP":
        priority = 4
        default_tags = [
            "chart_with_downwards_trend"
            if direction == "SHORT"
            else "chart_with_upwards_trend"
        ]
    elif kind == "SYSTEM":
        priority = 4
        default_tags = ["gear"]
    else:
        priority = 3
        default_tags = ["white_check_mark"]

    payload: dict[str, Any] = {
        "topic": topic,
        "title": str(note.get("title") or kind.replace("_", " ").title()),
        "message": str(note.get("message", "")),
        "priority": priority,
        "tags": list(note.get("tags") or default_tags),
    }
    phone_fields = (
        "kind", "signal_id", "symbol", "strategy_id", "strategy_version", "drift_decision_id"
    )
    extras = {key: str(note[key]) for key in phone_fields if note.get(key) not in (None, "")}
    if extras:
        payload["extras"] = extras
    actions: list[dict[str, Any]] = []
    chart_url = note.get("chart_url")
    if chart_url:
        actions.append({"action": "view", "label": "Open chart", "url": str(chart_url)})
    snooze_url = note.get("snooze_url")
    if snooze_url:
        actions.append(
            {
                "action": "http",
                "label": "Snooze",
                "url": str(snooze_url),
                "method": "POST",
                "clear": True,
            }
        )
    confirm_url = note.get("confirm_url")
    if confirm_url:
        actions.append(
            {"action": "http", "label": "Confirm", "url": str(confirm_url),
             "method": "POST", "clear": True}
        )
    if actions:
        payload["actions"] = actions
    return payload


def _urlopen_transport(
    url: str, body: bytes, headers: Mapping[str, str], timeout: float
) -> None:
    request = Request(url, data=body, headers=dict(headers), method="POST")
    with urlopen(request, timeout=timeout) as response:  # noqa: S310 - configured HTTPS
        response.read(1)


class NtfyNotifier:
    """Queue live notes so network delays never block the live caller."""

    def __init__(
        self,
        config: NtfyConfig | None | object = _LOAD_CONFIG,
        *,
        transport: Transport | None = None,
        timeout: float = 3.0,
        retry_delays: Sequence[float] = (0.1, 0.25),
        queue_size: int = 256,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        loaded_config = load_config() if config is _LOAD_CONFIG else config
        self.config = loaded_config if isinstance(loaded_config, NtfyConfig) else None
        self._transport = transport or _urlopen_transport
        self._timeout = timeout
        self._retry_delays = tuple(retry_delays)
        self._sleep = sleep
        self._queue: Queue[object] = Queue(maxsize=queue_size)
        self._stopped = Event()
        self._worker: Thread | None = None
        if self.config is not None:
            self._worker = Thread(target=self._run, name="ntfy-publisher", daemon=True)
            self._worker.start()

    def publish(self, note: Mapping[str, Any]) -> bool:
        """Queue one note; return immediately and never raise into live processing."""

        if self.config is None:
            LOGGER.warning("ntfy configuration is missing; notification skipped")
            return False
        states = _states(note)
        is_strategy_note = _note_kind(note) in {"SETUP", "OUTCOME"}
        if "Active" not in (states or set()) and (states is not None or is_strategy_note):
            LOGGER.info("ntfy notification skipped because no strategy is Active")
            return False
        if self._stopped.is_set():
            LOGGER.warning("ntfy notifier is stopped; notification skipped")
            return False
        try:
            self._queue.put_nowait(dict(note))
        except Full:
            LOGGER.error("ntfy queue is full; notification skipped")
            return False
        return True

    enqueue = publish

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is _STOP:
                    return
                assert isinstance(item, Mapping)
                self._send(item)
            finally:
                self._queue.task_done()

    def _send(self, note: Mapping[str, Any]) -> None:
        assert self.config is not None
        body = json.dumps(
            build_payload(note), ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self.config.token}",
            "Content-Type": "application/json; charset=utf-8",
        }
        attempts = len(self._retry_delays) + 1
        for attempt in range(attempts):
            try:
                self._transport(self.config.url, body, headers, self._timeout)
                return
            except Exception:  # the notifier must never terminate live processing
                if attempt == attempts - 1:
                    LOGGER.exception("ntfy publish failed after %d attempts", attempts)
                    return
                LOGGER.warning("ntfy publish failed; retrying", exc_info=True)
                self._sleep(self._retry_delays[attempt])

    def wait(self, timeout: float = 2.0) -> bool:
        """Wait for test/shutdown drainage without affecting normal callers."""

        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.005)
        return self._queue.unfinished_tasks == 0

    def close(self, timeout: float = 2.0) -> None:
        if self._worker is None or self._stopped.is_set():
            return
        self.wait(timeout)
        self._stopped.set()
        try:
            self._queue.put_nowait(_STOP)
        except Full:
            LOGGER.error("ntfy worker could not be stopped because its queue is full")
            return
        self._worker.join(timeout)

    def __enter__(self) -> NtfyNotifier:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


def _installed_version() -> str:
    try:
        return package_version("stock-gplm")
    except PackageNotFoundError:
        return "unknown"


class HeartbeatPublisher:
    """Publish live-lab health once a minute without blocking its caller."""

    def __init__(
        self,
        state_summary: Callable[[], Any],
        config: NtfyConfig | None | object = _LOAD_CONFIG,
        *,
        version: str | None = None,
        transport: Transport | None = None,
        timeout: float = 3.0,
        interval: float = 60.0,
        now: Callable[[], datetime] | None = None,
        wait: Callable[[float], bool] | None = None,
        autostart: bool = True,
    ) -> None:
        loaded_config = load_config() if config is _LOAD_CONFIG else config
        self.config = loaded_config if isinstance(loaded_config, NtfyConfig) else None
        self._state_summary = state_summary
        self._version = version or _installed_version()
        self._transport = transport or _urlopen_transport
        self._timeout = timeout
        self._interval = interval
        self._now = now or (lambda: datetime.now().astimezone())
        self._stopped = Event()
        self._wait = wait or self._stopped.wait
        self._worker: Thread | None = None
        if autostart and self.config is not None:
            self.start()

    def start(self) -> None:
        """Start the daemon publisher once."""

        if self.config is None:
            LOGGER.warning("ntfy configuration is missing; heartbeat disabled")
            return
        if self._worker is not None:
            return
        if urlsplit(self.config.url).scheme.lower() != "https":
            LOGGER.error("heartbeat requires an HTTPS ntfy URL; heartbeat disabled")
            return
        self._worker = Thread(target=self._run, name="ntfy-heartbeat", daemon=True)
        self._worker.start()

    def publish_once(self) -> bool:
        """Send one heartbeat, logging every failure instead of raising it."""

        if self.config is None:
            LOGGER.warning("ntfy configuration is missing; heartbeat skipped")
            return False
        if urlsplit(self.config.url).scheme.lower() != "https":
            LOGGER.error("heartbeat requires an HTTPS ntfy URL; heartbeat skipped")
            return False
        try:
            heartbeat = {
                "pc_time": self._now().isoformat(timespec="seconds"),
                "live_lab": self._state_summary(),
                "version": self._version,
            }
            body = json.dumps(
                {
                    "topic": HEARTBEAT_TOPIC,
                    "title": "Stock GPLM PC heartbeat",
                    "message": json.dumps(
                        heartbeat, ensure_ascii=False, separators=(",", ":")
                    ),
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            self._transport(
                self.config.url,
                body,
                {
                    "Authorization": f"Bearer {self.config.token}",
                    "Content-Type": "application/json; charset=utf-8",
                },
                self._timeout,
            )
        except Exception:  # heartbeat failures must never reach live processing
            LOGGER.exception("ntfy heartbeat publish failed")
            return False
        return True

    def _run(self) -> None:
        while not self._stopped.is_set():
            self.publish_once()
            if self._wait(self._interval):
                return

    def close(self, timeout: float = 2.0) -> None:
        self._stopped.set()
        if self._worker is not None:
            self._worker.join(timeout)

    def __enter__(self) -> HeartbeatPublisher:
        self.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


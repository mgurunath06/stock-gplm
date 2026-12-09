"""Synchronous supervisor for the four Stock GPLM PC processes.

The supervisor is deliberately tick-driven.  S24 can put its control surface
behind IPC or a Windows service without this module owning a background thread.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from typing import Protocol

from stock_gplm.app.eventlog import EventLog


PROCESS_NAMES = ("receiver", "engine", "api", "research")
DEFAULT_COMMANDS: dict[str, tuple[str, ...]] = {
    # the same interpreter (the project venv) as the supervisor, not whichever "python" is first on PATH
    name: (sys.executable, "-m", f"stock_gplm.app.{module}")
    # research runs research_process: stock_gplm.app.research is the research library and has no entry point
    for name, module in (("receiver", "receiver"), ("engine", "engine"), ("api", "api"),
                         ("research", "research_process"))
}
DO_NOT_RESTART_EXIT_CODES = frozenset({78})


class SupervisorInstance:
    """Atomic single-instance lease plus recoverable child-PID inventory."""

    def __init__(self, home: Path, *, terminate: Callable[[int, int], None] = os.kill) -> None:
        self.home = Path(home)
        self.lock_path = self.home / "supervisor.lock"
        self.pid_path = self.home / "supervisor-pids.json"
        self._terminate = terminate
        self._owned = False

    def acquire(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        try:
            existing = json.loads(self.lock_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            existing = {}
        owner = int(existing.get("pid", 0) or 0)
        if owner and owner != os.getpid() and _pid_alive(owner):
            raise RuntimeError(f"supervisor is already running as PID {owner}")
        try:
            self.lock_path.unlink()
        except FileNotFoundError:
            pass
        descriptor = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"pid": os.getpid()}, stream)
        self._owned = True
        self.kill_recorded_children()

    def kill_recorded_children(self) -> None:
        try:
            record = json.loads(self.pid_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        children = record.get("children", {})
        if not isinstance(children, Mapping):
            return
        for name in PROCESS_NAMES:
            try:
                pid = int(children.get(name, 0) or 0)
            except (TypeError, ValueError):
                continue
            if pid > 0 and pid != os.getpid() and _pid_alive(pid):
                try:
                    self._terminate(pid, signal.SIGTERM)
                except (OSError, ProcessLookupError):
                    pass

    def write_children(self, snapshot: Mapping[str, Mapping[str, object]]) -> None:
        children = {name: snapshot.get(name, {}).get("pid") for name in PROCESS_NAMES}
        temporary = self.pid_path.with_name(f".{self.pid_path.name}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps({"supervisor_pid": os.getpid(), "children": children}) + "\n",
                             encoding="utf-8")
        os.replace(temporary, self.pid_path)

    def release(self) -> None:
        if not self._owned:
            return
        for path in (self.pid_path, self.lock_path):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        self._owned = False


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class ChildProcess(Protocol):
    """The small part of ``subprocess.Popen`` used by the supervisor."""

    pid: int

    def poll(self) -> int | None: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    def wait(self, timeout: float | None = None) -> int: ...


ProcessLauncher = Callable[[Sequence[str]], ChildProcess]
Clock = Callable[[], datetime]
Sleeper = Callable[[float], None]


@dataclass(slots=True)
class _Child:
    name: str
    command: tuple[str, ...]
    process: ChildProcess | None = None
    state: str = "stopped"
    started_at: datetime | None = None
    restarts: int = 0
    last_exit_code: int | None = None
    last_error: str | None = None
    next_restart_at: datetime | None = None
    consecutive_failures: int = 0
    backoff_reset: bool = False


class Supervisor:
    """Manage the fixed set of Stock GPLM child processes in-process."""

    def __init__(
        self,
        event_log: EventLog,
        *,
        commands: Mapping[str, Sequence[str]] | None = None,
        clock: Clock | None = None,
        sleep: Sleeper | None = None,
        launcher: ProcessLauncher | None = None,
        status_interval: float = 5.0,
        stop_timeout: float = 10.0,
        healthy_reset_after: float = 600.0,
        maximum_backoff: float = 60.0,
    ) -> None:
        configured = commands or DEFAULT_COMMANDS
        if set(configured) != set(PROCESS_NAMES):
            raise ValueError(f"commands must define exactly: {', '.join(PROCESS_NAMES)}")
        self._event_log = event_log
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._sleep = sleep or __import__("time").sleep
        self._launcher = launcher or _launch_process
        self._status_interval = status_interval
        self._stop_timeout = stop_timeout
        self._healthy_reset_after = healthy_reset_after
        self._maximum_backoff = maximum_backoff
        self._children = {
            name: _Child(name=name, command=tuple(configured[name])) for name in PROCESS_NAMES
        }
        self._next_status_at = self._clock() + timedelta(seconds=status_interval)
        self._stopping = False

    def start(self, names: Iterable[str] | None = None) -> None:
        """Start all four children, or only the chosen subset."""

        self._stopping = False
        for name in self._selected(names):
            self.start_process(name)

    def start_process(self, name: str) -> None:
        child = self._child(name)
        if child.process is not None and child.process.poll() is None:
            return
        child.next_restart_at = None
        self._launch(child)

    def stop(self, names: Iterable[str] | None = None) -> None:
        """Stop all children, or only the chosen subset."""

        selected = self._selected(names)
        if names is None:
            self._stopping = True
        for name in selected:
            self.stop_process(name)
        self._write_status(force=True)

    def stop_process(self, name: str) -> None:
        child = self._child(name)
        process = child.process
        child.next_restart_at = None
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=self._stop_timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=self._stop_timeout)
        child.process = None
        child.state = "stopped"
        child.started_at = None
        child.backoff_reset = False

    def restart_process(self, name: str) -> None:
        """Perform an owner-requested immediate restart of one child."""

        self.stop_process(name)
        child = self._child(name)
        child.restarts += 1
        self._launch(child)

    def tick(self) -> None:
        """Observe exits, perform due restarts and publish periodic status."""

        now = self._clock()
        for child in self._children.values():
            if child.state == "running" and child.process is not None:
                exit_code = child.process.poll()
                if exit_code is None:
                    if (
                        not child.backoff_reset
                        and child.started_at is not None
                        and (now - child.started_at).total_seconds() >= self._healthy_reset_after
                    ):
                        child.consecutive_failures = 0
                        child.backoff_reset = True
                    continue
                child.process = None
                child.last_exit_code = exit_code
                child.started_at = None
                child.backoff_reset = False
                if exit_code in DO_NOT_RESTART_EXIT_CODES:
                    child.state = "needs_owner"
                    child.last_error = f"exited with non-restartable code {exit_code}"
                    child.next_restart_at = None
                elif not self._stopping:
                    self._schedule_restart(child, now, f"exited with code {exit_code}")

            if (
                child.state == "backoff"
                and child.next_restart_at is not None
                and now >= child.next_restart_at
                and not self._stopping
            ):
                child.restarts += 1
                child.next_restart_at = None
                self._launch(child)

        self._write_status(now=now)

    def run(self, names: Iterable[str] | None = None) -> None:
        """Run until another in-process caller invokes :meth:`stop`."""

        self.start(names)
        while not self._stopping:
            self.tick()
            self._sleep(1.0)

    def status_snapshot(self) -> dict[str, dict[str, object]]:
        """Return a serialization-ready snapshot for the S24 control layer."""

        return {name: self._status(child) for name, child in self._children.items()}

    def _launch(self, child: _Child) -> None:
        now = self._clock()
        try:
            child.process = self._launcher(child.command)
        except Exception as exc:  # launch errors use the same bounded retry policy
            child.process = None
            self._schedule_restart(child, now, f"launch failed: {exc}")
            return
        child.state = "running"
        child.started_at = now
        child.last_exit_code = None
        child.last_error = None
        child.next_restart_at = None
        child.backoff_reset = False

    def _schedule_restart(self, child: _Child, now: datetime, error: str) -> None:
        delay = min(2**child.consecutive_failures, self._maximum_backoff)
        child.consecutive_failures += 1
        child.state = "backoff"
        child.last_error = error
        child.next_restart_at = now + timedelta(seconds=delay)

    def _write_status(self, *, now: datetime | None = None, force: bool = False) -> None:
        observed_at = now or self._clock()
        if not force and observed_at < self._next_status_at:
            return
        for name, child in self._children.items():
            self._event_log.set_process_status(f"supervisor:{name}", self._status(child), now=observed_at)
        self._next_status_at = observed_at + timedelta(seconds=self._status_interval)

    @staticmethod
    def _status(child: _Child) -> dict[str, object]:
        return {
            "state": child.state,
            "pid": child.process.pid if child.process is not None else None,
            "started_at": _iso(child.started_at),
            "restarts": child.restarts,
            "last_exit_code": child.last_exit_code,
            "last_error": child.last_error,
            "next_restart_at": _iso(child.next_restart_at),
        }

    def _selected(self, names: Iterable[str] | None) -> tuple[str, ...]:
        selected = PROCESS_NAMES if names is None else tuple(names)
        for name in selected:
            self._child(name)
        return selected

    def _child(self, name: str) -> _Child:
        try:
            return self._children[name]
        except KeyError as exc:
            raise ValueError(f"unknown process: {name}") from exc


def _launch_process(command: Sequence[str]) -> ChildProcess:
    return subprocess.Popen(list(command))


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


__all__ = ["DEFAULT_COMMANDS", "DO_NOT_RESTART_EXIT_CODES", "PROCESS_NAMES", "Supervisor", "SupervisorInstance"]

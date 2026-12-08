from __future__ import annotations

from datetime import datetime, timedelta, timezone
import subprocess

from stock_gplm.app.supervisor import PROCESS_NAMES, Supervisor


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 11, 29, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class FakeProcess:
    def __init__(self, pid: int, *, stops_on_terminate: bool = True) -> None:
        self.pid = pid
        self.exit_code: int | None = None
        self.terminated = False
        self.killed = False
        self.stops_on_terminate = stops_on_terminate

    def poll(self) -> int | None:
        return self.exit_code

    def terminate(self) -> None:
        self.terminated = True
        if self.stops_on_terminate:
            self.exit_code = 0

    def kill(self) -> None:
        self.killed = True
        self.exit_code = -9

    def wait(self, timeout: float | None = None) -> int:
        if self.exit_code is None:
            raise subprocess.TimeoutExpired("fake", timeout)
        return self.exit_code


class FakeLauncher:
    def __init__(self) -> None:
        self.processes: list[FakeProcess] = []
        self.commands: list[tuple[str, ...]] = []

    def __call__(self, command: object) -> FakeProcess:
        self.commands.append(tuple(command))  # type: ignore[arg-type]
        process = FakeProcess(100 + len(self.processes))
        self.processes.append(process)
        return process


class FakeEventLog:
    def __init__(self) -> None:
        self.rows: list[tuple[str, dict[str, object], datetime | None]] = []

    def set_process_status(
        self, process: str, payload: dict[str, object], *, now: datetime | None = None
    ) -> None:
        self.rows.append((process, payload, now))


def make_supervisor(*, maximum_backoff: float = 60.0) -> tuple[Supervisor, FakeClock, FakeLauncher, FakeEventLog]:
    clock = FakeClock()
    launcher = FakeLauncher()
    event_log = FakeEventLog()
    supervisor = Supervisor(
        event_log,  # type: ignore[arg-type]
        clock=clock,
        sleep=lambda _seconds: None,
        launcher=launcher,
        maximum_backoff=maximum_backoff,
    )
    return supervisor, clock, launcher, event_log


def test_crash_backoff_grows_caps_and_resets_after_healthy_run() -> None:
    supervisor, clock, launcher, _ = make_supervisor()
    supervisor.start(["receiver"])

    for expected_delay in (1, 2, 4, 8, 16, 32, 60, 60):
        launcher.processes[-1].exit_code = 1
        supervisor.tick()
        due = supervisor.status_snapshot()["receiver"]["next_restart_at"]
        assert due == (clock.now + timedelta(seconds=expected_delay)).isoformat()
        clock.advance(expected_delay)
        supervisor.tick()

    clock.advance(600)
    supervisor.tick()
    launcher.processes[-1].exit_code = 1
    supervisor.tick()
    assert supervisor.status_snapshot()["receiver"]["next_restart_at"] == (
        clock.now + timedelta(seconds=1)
    ).isoformat()


def test_exit_78_needs_owner_and_is_never_restarted() -> None:
    supervisor, clock, launcher, _ = make_supervisor()
    supervisor.start(["engine"])
    launcher.processes[0].exit_code = 78

    supervisor.tick()
    clock.advance(120)
    supervisor.tick()

    status = supervisor.status_snapshot()["engine"]
    assert status["state"] == "needs_owner"
    assert status["last_exit_code"] == 78
    assert status["next_restart_at"] is None
    assert len(launcher.processes) == 1


def test_status_rows_are_written_for_all_four_every_five_seconds() -> None:
    supervisor, clock, launcher, event_log = make_supervisor()
    supervisor.start()
    assert len(launcher.processes) == 4
    assert [command[-1] for command in launcher.commands] == [
        f"stock_gplm.app.{name}" if name != "research" else "stock_gplm.app.research_process" for name in PROCESS_NAMES
    ]

    clock.advance(4)
    supervisor.tick()
    assert event_log.rows == []
    clock.advance(1)
    supervisor.tick()
    clock.advance(5)
    supervisor.tick()

    assert [row[0] for row in event_log.rows] == [
        *(f"supervisor:{name}" for name in PROCESS_NAMES),
        *(f"supervisor:{name}" for name in PROCESS_NAMES),
    ]
    assert all(set(row[1]) == {
        "state", "pid", "started_at", "restarts", "last_exit_code", "last_error", "next_restart_at"
    } for row in event_log.rows)


def test_stop_terminates_all_and_kills_after_timeout() -> None:
    supervisor, _, launcher, _ = make_supervisor()
    supervisor.start()
    launcher.processes[-1].stops_on_terminate = False

    supervisor.stop()

    assert all(process.terminated for process in launcher.processes)
    assert launcher.processes[-1].killed
    assert all(row["state"] == "stopped" for row in supervisor.status_snapshot().values())

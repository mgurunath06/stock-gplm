from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from threading import Thread
from urllib import error as urlerror
from urllib import request as urlrequest

import pytest

from stock_gplm.app.cli import (
    SupervisorControlServer,
    SupervisorUnavailable,
    build_parser,
    format_supervisor_status,
    main,
)
from stock_gplm.app.supervisor import PROCESS_NAMES


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []

    def start(self, process: str | None = None) -> dict[str, dict[str, object]]:
        self.calls.append(("start", process))
        return _snapshot()

    def stop(self, process: str | None = None) -> dict[str, dict[str, object]]:
        self.calls.append(("stop", process))
        return _snapshot()

    def restart(self, process: str) -> dict[str, dict[str, object]]:
        self.calls.append(("restart", process))
        return _snapshot()

    def status(self) -> dict[str, dict[str, object]]:
        self.calls.append(("status", None))
        return _snapshot()


class FakeSupervisor:
    def start(self, names: tuple[str, ...] | None = None) -> None:
        pass

    def stop(self, names: tuple[str, ...] | None = None) -> None:
        pass

    def restart_process(self, name: str) -> None:
        pass

    def status_snapshot(self) -> dict[str, dict[str, object]]:
        return _snapshot()


def _snapshot() -> dict[str, dict[str, object]]:
    return {
        name: {
            "state": "running" if name == "receiver" else "stopped",
            "pid": 4321 if name == "receiver" else None,
            "started_at": "2026-11-29T10:00:00+00:00" if name == "receiver" else None,
            "restarts": 2 if name == "receiver" else 0,
            "last_error": "previous exit" if name == "receiver" else None,
        }
        for name in PROCESS_NAMES
    }


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["start"], ("start", None)),
        (["start", "receiver"], ("start", "receiver")),
        (["stop"], ("stop", None)),
        (["stop", "engine"], ("stop", "engine")),
        (["restart", "api"], ("restart", "api")),
        (["status"], ("status", None)),
    ],
)
def test_cli_dispatches_supervisor_commands(argv: list[str], expected: tuple[str, str | None]) -> None:
    client = FakeClient()

    assert main(argv, supervisor_client=client) == 0

    assert client.calls == [expected]


def test_cli_parser_has_supervise_and_fixed_process_choices() -> None:
    assert build_parser().parse_args(["supervise"]).command == "supervise"
    with pytest.raises(SystemExit):
        build_parser().parse_args(["restart", "not-a-process"])


def test_status_is_nonzero_when_supervisor_is_not_running() -> None:
    class MissingSupervisor(FakeClient):
        def status(self) -> dict[str, dict[str, object]]:
            raise SupervisorUnavailable("not running")

    assert main(["status"], supervisor_client=MissingSupervisor()) == 1


def test_control_server_rejects_wrong_token() -> None:
    server = SupervisorControlServer(FakeSupervisor(), "right-token", port=0)
    thread = Thread(target=server.handle_request)
    thread.start()
    try:
        req = urlrequest.Request(
            f"http://127.0.0.1:{server.server_port}/status",
            headers={"Authorization": "Bearer wrong-token"},
        )
        with pytest.raises(urlerror.HTTPError) as caught:
            urlrequest.urlopen(req, timeout=2.0)
        assert caught.value.code == 403
    finally:
        thread.join(timeout=2.0)
        server.server_close()


def test_status_output_has_one_complete_line_per_process() -> None:
    lines = format_supervisor_status(
        _snapshot(), now=datetime(2026, 11, 29, 10, 1, 5, tzinfo=timezone.utc)
    )

    assert lines == [
        "receiver: state=running pid=4321 uptime=65s restarts=2 last_error=previous exit",
        "engine: state=stopped pid=- uptime=- restarts=0 last_error=-",
        "api: state=stopped pid=- uptime=- restarts=0 last_error=-",
        "research: state=stopped pid=- uptime=- restarts=0 last_error=-",
    ]


def test_install_service_registers_expected_task_settings() -> None:
    script = (Path(__file__).parents[2] / "windows" / "install-service.ps1").read_text(encoding="utf-8")

    for expected in (
        'TaskName = "StockGPLM Supervisor"',
        "New-ScheduledTaskTrigger -AtStartup",
        "New-ScheduledTaskTrigger -AtLogOn",
        "-LogonType S4U",
        "-RestartCount 999",
        "-RestartInterval (New-TimeSpan -Minutes 1)",
        "-ExecutionTimeLimit ([TimeSpan]::Zero)",
        "-DisallowStartIfOnBatteries:$false",
        "-StopIfGoingOnBatteries:$false",
        "-WorkingDirectory $RepoRoot",
        "-m stock_gplm.app.cli supervise",
        "Register-ScheduledTask",
        "-Force",
        "[switch]$Uninstall",
        "[switch]$Status",
    ):
        assert expected in script

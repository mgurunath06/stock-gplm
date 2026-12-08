from __future__ import annotations

from datetime import datetime
import threading
from typing import Any, Callable
from zoneinfo import ZoneInfo

from stock_gplm.app import cloud_link
from stock_gplm.app.receiver import RESTART_REQUIRED_EXIT, run_receiver


IST = ZoneInfo("Asia/Kolkata")


class FakeLog:
    def __init__(self) -> None:
        self.statuses: list[dict[str, Any]] = []

    def set_process_status(self, _name: str, status: dict[str, Any]) -> None:
        self.statuses.append(status)


class FakeStream:
    def __init__(self, remote_file: str, on_line: Callable[[str], None]) -> None:
        self.remote_file = remote_file
        self.on_line = on_line
        self.stopped = False

    def run(self) -> None:
        return

    def stop(self) -> None:
        self.stopped = True


class ScriptedStopEvent:
    def __init__(self, steps: list[Callable[[], None]]) -> None:
        self.steps = iter(steps)
        self.stopped = False

    def wait(self, _timeout: float) -> bool:
        try:
            next(self.steps)()
        except StopIteration:
            self.stopped = True
        return self.stopped


def test_receiver_exits_for_process_restart_after_rollover_time() -> None:
    current = [datetime(2026, 12, 1, 9, 0, tzinfo=IST)]
    streams: list[FakeStream] = []
    log = FakeLog()

    def factory(remote_file: str, on_line: Callable[[str], None]) -> FakeStream:
        stream = FakeStream(remote_file, on_line)
        streams.append(stream)
        return stream

    def advance_to_rollover() -> None:
        assert [stream.remote_file for stream in streams] == [
            "~/gplm-live/data/2026-12-01/bars.jsonl",
        ]
        assert streams[0].stopped is False
        current[0] = datetime(2026, 12, 2, 8, 41, tzinfo=IST)

    stop_event = ScriptedStopEvent([
        lambda: current.__setitem__(0, datetime(2026, 12, 2, 7, 0, tzinfo=IST)),
        advance_to_rollover,
    ])
    result = run_receiver(
        log, stream_factory=factory, clock=lambda: current[0], poll_seconds=0, stop_event=stop_event,
    )  # type: ignore[arg-type]

    assert [stream.remote_file for stream in streams] == [
        "~/gplm-live/data/2026-12-01/bars.jsonl",
    ]
    assert result == RESTART_REQUIRED_EXIT
    assert streams[0].stopped is True
    assert log.statuses[-1] == {"state": "connecting", "session": "2026-12-01", "lines": 0}


def test_receiver_with_explicit_day_never_rolls_over() -> None:
    current = [datetime(2026, 12, 2, 9, 0, tzinfo=IST)]
    streams: list[FakeStream] = []

    def factory(remote_file: str, on_line: Callable[[str], None]) -> FakeStream:
        stream = FakeStream(remote_file, on_line)
        streams.append(stream)
        return stream

    stop_event = ScriptedStopEvent([
        lambda: current.__setitem__(0, datetime(2026, 12, 3, 9, 0, tzinfo=IST)),
    ])
    run_receiver(
        FakeLog(), day="2026-12-01", stream_factory=factory, clock=lambda: current[0],
        poll_seconds=0, stop_event=stop_event,  # type: ignore[arg-type]
    )

    assert [stream.remote_file for stream in streams] == ["~/gplm-live/data/2026-12-01/bars.jsonl"]


def test_stream_stop_terminates_blocked_process(monkeypatch: Any) -> None:
    process_created = threading.Event()
    terminated = threading.Event()

    class BlockingStdout:
        def read1(self, _size: int) -> bytes:
            terminated.wait(timeout=2)
            return b""

    class FakePopen:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            self.stdout = BlockingStdout()
            process_created.set()

        def terminate(self) -> None:
            terminated.set()

        def wait(self, timeout: float) -> int:
            assert timeout == 1
            return 0

    monkeypatch.setattr(cloud_link.subprocess, "Popen", FakePopen)
    stream = cloud_link.Stream("~/gplm-live/data/2026-12-01/bars.jsonl", lambda _line: None)
    thread = threading.Thread(target=stream.run)
    thread.start()
    assert process_created.wait(timeout=1)

    stream.stop()
    thread.join(timeout=1)

    assert terminated.is_set()
    assert not thread.is_alive()

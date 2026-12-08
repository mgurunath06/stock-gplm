from __future__ import annotations

from datetime import datetime, timedelta
import inspect
import json
from pathlib import Path
import threading
from typing import Any, Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

from stock_gplm.app.eventlog import EventLog
from stock_gplm.app.kite_ticker import KiteCandleFeed
from stock_gplm.app.receiver import RESTART_REQUIRED_EXIT, ReceiverFeedManager, run_receiver
from stock_gplm.app.supervisor import Supervisor


IST = ZoneInfo("Asia/Kolkata")


class FakeWs:
    MODE_FULL = "full"

    def subscribe(self, _tokens: list[int]) -> None:
        pass

    def set_mode(self, _mode: str, _tokens: list[int]) -> None:
        pass


def _tick(at: datetime, price: float, volume: float) -> dict[str, Any]:
    return {
        "instrument_token": 7,
        "exchange_timestamp": at,
        "last_price": price,
        "volume_traded": volume,
    }


def test_s66c_first_bucket_and_volume_baseline_are_dropped_on_start_and_reconnect(tmp_path: Path) -> None:
    now = [datetime(2026, 12, 8, 9, 15, 20, tzinfo=IST)]
    emitted: list[Mapping[str, Any]] = []
    feed = KiteCandleFeed(
        tmp_path / "watchlist", emitted.append, clock=lambda: now[0], timer_factory=None,
    )
    feed._tokens = {7: "ABC"}
    feed._on_connect(FakeWs(), None)

    feed._on_ticks(None, [_tick(now[0], 101, 100)])
    now[0] = datetime(2026, 12, 8, 9, 16, 1, tzinfo=IST)
    feed._on_ticks(None, [_tick(now[0], 102, 110)])
    assert emitted == []
    now[0] = datetime(2026, 12, 8, 9, 17, 1, tzinfo=IST)
    feed._on_ticks(None, [_tick(now[0], 103, 120)])
    assert [(row["t"], row["v"]) for row in emitted] == [
        ("2026-12-08T09:16:00+05:30", 10.0),
    ]

    feed._on_connect(FakeWs(), None)
    now[0] = datetime(2026, 12, 8, 9, 17, 30, tzinfo=IST)
    feed._on_ticks(None, [_tick(now[0], 200, 50_000)])
    now[0] = datetime(2026, 12, 8, 9, 18, 1, tzinfo=IST)
    feed._on_ticks(None, [_tick(now[0], 201, 50_005)])
    assert len(emitted) == 1
    now[0] = datetime(2026, 12, 8, 9, 19, 1, tzinfo=IST)
    feed._on_ticks(None, [_tick(now[0], 202, 50_009)])
    assert [(row["t"], row["v"]) for row in emitted] == [
        ("2026-12-08T09:16:00+05:30", 10.0),
        ("2026-12-08T09:18:00+05:30", 5.0),
    ]


def test_s66c_ticker_never_starts_a_second_reactor_after_connect(tmp_path: Path) -> None:
    now = [datetime(2026, 12, 8, 10, 0, tzinfo=IST)]
    created = 0

    class Ticker:
        def connect(self, *, threaded: bool) -> None:
            assert threaded

        def close(self) -> None:
            pass

    def ticker_factory(_key: str, _token: str) -> Ticker:
        nonlocal created
        created += 1
        return Ticker()

    feed = KiteCandleFeed(tmp_path / "watchlist", lambda _row: None, clock=lambda: now[0],
                          ticker_factory=ticker_factory, timer_factory=None)
    feed._ticker = Ticker()
    feed._connect_called = True
    feed._on_noreconnect(None)
    now[0] += timedelta(minutes=5)
    feed.poll()
    assert feed.restart_required is True
    assert created == 0

    feed.restart_required = False
    feed._ticker = Ticker()
    feed._on_error(None, 403, "token expired")
    assert feed.restart_required is True
    now[0] += timedelta(minutes=5)
    feed.poll()
    assert created == 0


class FakeStream:
    def __init__(self, _remote: str, _on_line: Callable[[str], None]) -> None:
        self.stopped = False

    def run(self) -> None:
        pass

    def stop(self) -> None:
        self.stopped = True


class FakeLog:
    def set_process_status(self, _name: str, _status: dict[str, Any]) -> None:
        pass

    def latest_of_kind(self, _kind: str) -> None:
        return None


class RestartingManager:
    restart_required = True

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def tick(self, _cloud_at: datetime | None) -> dict[str, Any]:
        return {"restart_required": True}


class OnePoll:
    def wait(self, _seconds: float) -> bool:
        return False


def test_s66c_receiver_exits_75_for_feed_restart_and_session_rollover() -> None:
    now = [datetime(2026, 12, 8, 10, 0, tzinfo=IST)]
    assert run_receiver(
        FakeLog(), stream_factory=FakeStream, clock=lambda: now[0], stop_event=OnePoll(),
        feed_manager=RestartingManager(),
    ) == RESTART_REQUIRED_EXIT  # type: ignore[arg-type]

    class RolloverPoll:
        def wait(self, _seconds: float) -> bool:
            now[0] = datetime(2026, 12, 9, 8, 41, tzinfo=IST)
            return False

    now[0] = datetime(2026, 12, 8, 10, 0, tzinfo=IST)
    assert run_receiver(
        FakeLog(), stream_factory=FakeStream, clock=lambda: now[0], stop_event=RolloverPoll(),
    ) == RESTART_REQUIRED_EXIT  # type: ignore[arg-type]


def test_s66c_supervisor_restarts_exit_75(tmp_path: Path) -> None:
    now = [datetime(2026, 12, 8, tzinfo=IST)]
    launched: list[FakeProcess] = []

    class FakeProcess:
        def __init__(self) -> None:
            self.pid = len(launched) + 1
            self.exit_code: int | None = None

        def poll(self) -> int | None:
            return self.exit_code

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return self.exit_code or 0

    def launch(_command: Sequence[str]) -> FakeProcess:
        process = FakeProcess()
        launched.append(process)
        return process

    commands = {name: (name,) for name in ("receiver", "engine", "api", "research")}
    with EventLog(tmp_path / "supervisor.sqlite3") as log:
        supervisor = Supervisor(log, commands=commands, clock=lambda: now[0], launcher=launch)
        supervisor.start(["receiver"])
        launched[0].exit_code = RESTART_REQUIRED_EXIT
        supervisor.tick()
        assert supervisor.status_snapshot()["receiver"]["state"] == "backoff"
        now[0] += timedelta(seconds=1)
        supervisor.tick()
        assert len(launched) == 2
        assert supervisor.status_snapshot()["receiver"]["state"] == "running"


class HealthyFeed:
    ws_status = "connected"
    last_tick_iso = None
    restart_required = False

    def healthy(self, _now: datetime | None = None) -> bool:
        return True

    def poll(self) -> None:
        pass


def test_s66c_rest_tick_does_not_block_kite_callback(tmp_path: Path) -> None:
    entered = threading.Event()
    release = threading.Event()

    class SlowRest:
        def tick(self, _cloud_at: datetime | None) -> dict[str, Any]:
            entered.set()
            assert release.wait(timeout=2)
            return {"kite": "ok", "gaps_open": 0}

    now = datetime(2026, 12, 8, 9, 16, tzinfo=IST)
    candle = json.loads(json.dumps({
        "s": "ABC", "t": "2026-12-08T09:15:00+05:30", "o": 100,
        "h": 101, "l": 99, "c": 100.5, "v": 10, "source": "kite",
    }))
    with EventLog(tmp_path / "events.sqlite3") as log:
        manager = ReceiverFeedManager(log, tmp_path / "watchlist", clock=lambda: now,
                                      kite_feed=HealthyFeed(), rest_feed=SlowRest())
        tick_thread = threading.Thread(target=manager.tick)
        tick_thread.start()
        assert entered.wait(timeout=1)
        appended = threading.Event()
        candle_thread = threading.Thread(target=lambda: (manager.on_kite_candle(candle), appended.set()))
        candle_thread.start()
        try:
            assert appended.wait(timeout=1), "Kite callback was blocked by the REST reconciliation"
            assert log.has_bar("ABC", "1m", "2026-12-08T09:15:00+05:30")
        finally:
            release.set()
            candle_thread.join(timeout=1)
            tick_thread.join(timeout=1)


def test_s66c_receiver_poll_default_is_ten_seconds() -> None:
    assert inspect.signature(run_receiver).parameters["poll_seconds"].default == 10.0

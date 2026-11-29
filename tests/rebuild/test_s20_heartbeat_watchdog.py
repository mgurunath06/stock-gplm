from __future__ import annotations

from datetime import datetime, timedelta
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import sys

from stock_gplm.app.notify_ntfy import HeartbeatPublisher, NtfyConfig


ROOT = Path(__file__).resolve().parents[2]
LIVE_DIR = ROOT / "deploy" / "oracle" / "live"
sys.path.insert(0, str(LIVE_DIR))
SPEC = importlib.util.spec_from_file_location("s20_watchdog", LIVE_DIR / "watchdog.py")
assert SPEC is not None and SPEC.loader is not None
watchdog_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(watchdog_module)
IST = watchdog_module.IST


class FakeClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: int) -> None:
        self.value += timedelta(seconds=seconds)


def trading_day(_now: datetime, _calendar_dir: Path) -> Any:
    return SimpleNamespace(start=datetime.min.time())


def holiday(_now: datetime, _calendar_dir: Path) -> Any:
    return SimpleNamespace(start=None)


def test_heartbeat_every_60_seconds_with_bearer_header() -> None:
    clock = FakeClock(datetime(2026, 11, 30, 9, 0, tzinfo=IST))
    sent: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    def transport(
        url: str, body: bytes, headers: dict[str, str], _timeout: float
    ) -> None:
        sent.append((url, json.loads(body), headers))

    def wait(seconds: float) -> bool:
        assert seconds == 60
        clock.advance(60)
        return len(sent) == 3

    publisher = HeartbeatPublisher(
        lambda: {"state": "ready", "symbols": 200},
        NtfyConfig("https://ntfy.example", "pc-secret"),
        version="s20-test",
        transport=transport,
        now=clock,
        wait=wait,
        autostart=False,
    )
    publisher._run()

    assert len(sent) == 3
    assert all(item[0] == "https://ntfy.example" for item in sent)
    assert all(item[2]["Authorization"] == "Bearer pc-secret" for item in sent)
    heartbeats = [json.loads(item[1]["message"]) for item in sent]
    assert [item["pc_time"] for item in heartbeats] == [
        "2026-11-30T09:00:00+05:30",
        "2026-11-30T09:01:00+05:30",
        "2026-11-30T09:02:00+05:30",
    ]
    assert heartbeats[0]["live_lab"] == {"state": "ready", "symbols": 200}
    assert heartbeats[0]["version"] == "s20-test"


class FakePoller:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.seen_since: list[str] = []

    def __call__(self, since: str) -> tuple[list[dict[str, Any]], str]:
        self.seen_since.append(since)
        rows, self.messages = self.messages, []
        return rows, str(len(self.seen_since))


def test_watchdog_alerts_on_third_miss_once_and_once_on_resume() -> None:
    clock = FakeClock(datetime(2026, 11, 30, 9, 0, tzinfo=IST))
    poller = FakePoller()
    alerts: list[tuple[str, str]] = []
    watchdog = watchdog_module.Watchdog(
        poller,
        lambda title, message: alerts.append((title, message)),
        lambda _now: [],
        now=clock,
        decide=trading_day,
    )

    watchdog.step()
    clock.advance(60)
    watchdog.step()
    clock.advance(60)
    watchdog.step()
    assert alerts == []

    clock.advance(60)
    watchdog.step()
    assert [title for title, _message in alerts] == ["PC silent"]
    clock.advance(60)
    watchdog.step()
    assert [title for title, _message in alerts] == ["PC silent"]

    clock.advance(60)
    poller.messages = [{"id": "beat-1", "event": "message", "time": clock().timestamp()}]
    watchdog.step()
    assert [title for title, _message in alerts] == ["PC silent", "PC back"]
    assert poller.seen_since == ["10m", "1", "2", "3", "4", "5"]


def test_watchdog_does_not_alert_outside_hours_or_on_holiday() -> None:
    outside_clock = FakeClock(datetime(2026, 11, 30, 8, 55, tzinfo=IST))
    outside_alerts: list[tuple[str, str]] = []
    outside = watchdog_module.Watchdog(
        FakePoller(),
        lambda title, message: outside_alerts.append((title, message)),
        lambda _now: [],
        now=outside_clock,
        decide=trading_day,
    )
    for _ in range(4):
        outside.step()
        outside_clock.advance(60)
    assert outside_alerts == []

    holiday_clock = FakeClock(datetime(2026, 12, 25, 9, 0, tzinfo=IST))
    holiday_alerts: list[tuple[str, str]] = []
    closed = watchdog_module.Watchdog(
        FakePoller(),
        lambda title, message: holiday_alerts.append((title, message)),
        lambda _now: [],
        now=holiday_clock,
        decide=holiday,
    )
    for _ in range(5):
        closed.step()
        holiday_clock.advance(60)
    assert holiday_alerts == []


def test_readiness_alert_is_forwarded_once() -> None:
    clock = FakeClock(datetime(2026, 11, 30, 8, 0, tzinfo=IST))
    alerts: list[tuple[str, str]] = []
    watchdog = watchdog_module.Watchdog(
        FakePoller(),
        lambda title, message: alerts.append((title, message)),
        lambda _now: ["Shoonya authentication failed"],
        now=clock,
        decide=trading_day,
    )
    watchdog.step()
    watchdog.step()
    assert alerts == [("Feed readiness", "Shoonya authentication failed")]


class FakeResponse:
    def __init__(self, body: bytes = b"") -> None:
        self.body = body

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, _size: int = -1) -> bytes:
        return self.body


def test_deny_all_config_and_every_client_request_is_authenticated() -> None:
    server_config = (ROOT / "deploy" / "oracle" / "ntfy" / "server.yml").read_text(
        encoding="utf-8"
    )
    assert 'auth-default-access: "deny-all"' in server_config

    requests: list[Any] = []

    def open_url(request: Any, *, timeout: float) -> FakeResponse:
        assert timeout == 5
        requests.append(request)
        if request.method == "GET":
            return FakeResponse(b'{"id":"x1","event":"message","time":1}\n')
        return FakeResponse()

    client = watchdog_module.NtfyClient(
        "http://127.0.0.1:2586", "watchdog-secret", open_url=open_url
    )
    client.poll("10m")
    client.alert("PC silent", "test")

    assert len(requests) == 2
    assert all(
        request.get_header("Authorization") == "Bearer watchdog-secret"
        for request in requests
    )
    assert "since=10m" in requests[0].full_url
    assert json.loads(requests[1].data)["topic"] == "gplm-system"

    installer = (ROOT / "deploy" / "oracle" / "ntfy" / "install.sh").read_text(
        encoding="utf-8"
    )
    assert "access pc gplm-heartbeat write-only" in installer
    assert "access watchdog gplm-heartbeat read-only" in installer
    assert "access watchdog gplm-system write-only" in installer
    assert 'chown ubuntu:ubuntu "${WATCHDOG_ENV}"' in installer
    assert 'chmod 0600 "${WATCHDOG_ENV}"' in installer

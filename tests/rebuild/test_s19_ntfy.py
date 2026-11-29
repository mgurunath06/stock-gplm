from __future__ import annotations

import json
from threading import Lock

from stock_gplm.app.notify_ntfy import NtfyConfig, NtfyNotifier


class FakeTransport:
    def __init__(self, failures: int = 0) -> None:
        self.failures = failures
        self.calls: list[tuple[str, bytes, dict[str, str], float]] = []
        self._lock = Lock()

    def __call__(self, url, body, headers, timeout) -> None:
        with self._lock:
            self.calls.append((url, body, dict(headers), timeout))
            if len(self.calls) <= self.failures:
                raise OSError("offline")


def notifier(fake: FakeTransport) -> NtfyNotifier:
    return NtfyNotifier(
        NtfyConfig("https://130-210-5-183.sslip.io", "tk_secret"),
        transport=fake,
        timeout=1.5,
        retry_delays=(0.0, 0.0),
        sleep=lambda _delay: None,
    )


def one_request(note):
    fake = FakeTransport()
    client = notifier(fake)
    assert client.publish(note)
    assert client.wait()
    client.close()
    assert len(fake.calls) == 1
    url, body, headers, timeout = fake.calls[0]
    return url, json.loads(body), headers, timeout


def test_long_setup_exact_json_and_headers() -> None:
    request = one_request(
        {
            "kind": "SETUP",
            "strategy_states": ["Shadow", "Active"],
            "direction": "LONG",
            "title": "RELIANCE owner EMA13x20",
            "message": "Long setup above 1,540.25; stop 1,521.00",
            "chart_url": "https://pc.example/chart/RELIANCE",
            "snooze_url": "https://pc.example/api/notes/42/snooze",
        }
    )
    assert request == (
        "https://130-210-5-183.sslip.io",
        {
            "topic": "gplm-alerts",
            "title": "RELIANCE owner EMA13x20",
            "message": "Long setup above 1,540.25; stop 1,521.00",
            "priority": 4,
            "tags": ["chart_with_upwards_trend"],
            "extras": {"kind": "SETUP"},
            "actions": [
                {
                    "action": "view",
                    "label": "Open chart",
                    "url": "https://pc.example/chart/RELIANCE",
                },
                {
                    "action": "http",
                    "label": "Snooze",
                    "url": "https://pc.example/api/notes/42/snooze",
                    "method": "POST",
                    "clear": True,
                },
            ],
        },
        {
            "Authorization": "Bearer tk_secret",
            "Content-Type": "application/json; charset=utf-8",
        },
        1.5,
    )


def test_short_setup_exact_json_and_headers() -> None:
    _, payload, headers, _ = one_request(
        {
            "kind": "SETUP",
            "strategy_states": ["Active"],
            "direction": "SHORT",
            "title": "SBIN short",
            "message": "Short setup",
        }
    )
    assert payload == {
        "topic": "gplm-alerts",
        "title": "SBIN short",
        "message": "Short setup",
        "priority": 4,
        "tags": ["chart_with_downwards_trend"],
        "extras": {"kind": "SETUP"},
    }
    assert headers == {
        "Authorization": "Bearer tk_secret",
        "Content-Type": "application/json; charset=utf-8",
    }


def test_readiness_auth_failure_exact_json_and_headers() -> None:
    _, payload, headers, _ = one_request(
        {
            "kind": "READINESS",
            "status": "AUTH_FAILURE",
            "title": "Shoonya authentication failed",
            "message": "Owner action required",
        }
    )
    assert payload == {
        "topic": "gplm-system",
        "title": "Shoonya authentication failed",
        "message": "Owner action required",
        "priority": 5,
        "tags": ["rotating_light", "lock"],
        "extras": {"kind": "READINESS"},
    }
    assert headers == {
        "Authorization": "Bearer tk_secret",
        "Content-Type": "application/json; charset=utf-8",
    }


def test_shadow_only_note_never_calls_transport() -> None:
    fake = FakeTransport()
    client = notifier(fake)
    assert not client.publish(
        {"kind": "SETUP", "strategy_states": ["Shadow"], "message": "hidden"}
    )
    client.close()
    assert fake.calls == []


def test_setup_without_strategy_state_never_calls_transport() -> None:
    fake = FakeTransport()
    client = notifier(fake)
    assert not client.publish({"kind": "SETUP", "message": "state omitted"})
    client.close()
    assert fake.calls == []


def test_missing_configuration_skips_without_raising() -> None:
    fake = FakeTransport()
    client = NtfyNotifier(None, transport=fake)
    assert not client.publish({"kind": "SYSTEM", "message": "not sent"})
    client.close()
    assert fake.calls == []


def test_failing_transport_retries_then_gives_up_without_raising() -> None:
    fake = FakeTransport(failures=99)
    client = notifier(fake)
    assert client.publish({"kind": "SYSTEM", "message": "offline"})
    assert client.wait()
    client.close()
    assert len(fake.calls) == 3



def test_lab_add_note_pushes_active_notes_only(tmp_path) -> None:
    from stock_gplm.app.live_lab import Lab

    class Recorder:
        def __init__(self) -> None:
            self.notes: list[dict] = []

        def publish(self, note) -> bool:
            self.notes.append(dict(note))
            return True

    lab = Lab("2026-12-01", tmp_path / "out", 150, [tmp_path / "empty"], ["TEST"])
    lab.ntfy = Recorder()
    base = {"kind": "SETUP", "symbol": "TEST", "title": "t", "body": "b", "action": "a"}
    lab.add_note(dict(base, key="active-1", data={"strategy_states": ["Active"]}))
    lab.add_note(dict(base, key="shadow-1", data={"strategy_states": ["Shadow"]}))
    lab.add_note(dict(base, key="catchup-1", data={"strategy_states": ["Active"], "catch_up": True}))
    assert [note["key"] for note in lab.ntfy.notes] == ["active-1"]

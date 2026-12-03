from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from stock_gplm.app.api.auth import TokenStore, set_password
from stock_gplm.app.api.handlers import ApiContext, handle


class _Events:
    def __init__(self) -> None:
        self.rows: list[SimpleNamespace] = []

    def tail(self, _since: int = 0) -> list[SimpleNamespace]:
        return list(self.rows)

    def _append_event(self, kind: str, payload: dict[str, object]) -> None:
        self.rows.append(
            SimpleNamespace(
                seq=len(self.rows) + 1,
                kind=kind,
                payload=payload,
                created_at="2026-12-03T10:00:00+00:00",
            )
        )


class _Library:
    def load(self, *, record: bool = False) -> SimpleNamespace:
        assert record is False
        return SimpleNamespace(strategies={})

    def state(self) -> dict[str, object]:
        return {"strategies": {}}


def _context(tmp_path: Path) -> ApiContext:
    return ApiContext(
        event_log=_Events(),  # type: ignore[arg-type]
        strategy_library=_Library(),  # type: ignore[arg-type]
        token_store=TokenStore(tmp_path / "api-device-tokens.json"),
        users_path=tmp_path / "web-users.json",
        today=date(2026, 12, 3),
        clock=lambda: datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc),
        recommendation_provider=lambda: [],
    )


def _request(
    context: ApiContext,
    token: str,
    method: str,
    path: str,
    body: dict[str, object] | None = None,
) -> tuple[int, dict[str, object]]:
    status, _headers, raw = handle(
        {
            "method": method,
            "path": path,
            "headers": {"Authorization": f"Bearer {token}"},
            "body": body or {},
        },
        context,
    )
    assert isinstance(raw, bytes)
    return status, json.loads(raw)


def _viewer_login(context: ApiContext) -> tuple[str, dict[str, object]]:
    assert context.users_path is not None
    set_password(context.users_path, "reader", "read-only-password", role="viewer")
    status, _headers, raw = handle(
        {
            "method": "POST",
            "path": "/api/v1/login",
            "headers": {"Content-Type": "application/json", "User-Agent": "viewer test"},
            "body": {"username": "reader", "password": "read-only-password"},
        },
        context,
    )
    assert status == 201
    payload = json.loads(raw)
    return str(payload["token"]), payload


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/strategies/ema/state",
        "/api/v1/recommendations/ema/apply",
        "/api/v1/processes/engine/restart",
        "/api/v1/confirmations/pending-id/confirm",
    ],
)
def test_viewer_login_token_is_forbidden_on_writes(tmp_path: Path, path: str) -> None:
    context = _context(tmp_path)
    token, payload = _viewer_login(context)

    assert payload["role"] == "viewer"
    assert payload["device"]["role"] == "viewer"
    assert _request(context, token, "POST", path, {"reason": "viewer cannot write"}) == (
        403,
        {"error": "forbidden_viewer"},
    )


@pytest.mark.parametrize("path", ["/api/v1/today", "/api/v1/signals", "/api/v1/strategies"])
def test_viewer_login_token_can_read_api(tmp_path: Path, path: str) -> None:
    context = _context(tmp_path)
    token, _payload = _viewer_login(context)

    assert _request(context, token, "GET", path)[0] == 200
    status, devices = _request(context, token, "GET", "/api/v1/devices")
    assert status == 200
    assert devices["devices"][0]["role"] == "viewer"


def test_owner_token_still_requests_strategy_state_change(tmp_path: Path) -> None:
    context = _context(tmp_path)
    token, device = context.token_store.create("owner browser")

    status, body = _request(
        context,
        token,
        "POST",
        "/api/v1/strategies/ema/state",
        {"to_state": "Paused", "reason": "owner requested"},
    )

    assert device["role"] == "owner"
    assert status == 202
    assert body["action"] == "strategy_state"

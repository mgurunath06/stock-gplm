from __future__ import annotations

import json
from datetime import datetime, timezone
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
        self.rows.append(SimpleNamespace(kind=kind, payload=payload))


def _context(tmp_path: Path) -> ApiContext:
    return ApiContext(
        event_log=_Events(),  # type: ignore[arg-type]
        strategy_library=SimpleNamespace(),
        token_store=TokenStore(tmp_path / "api-device-tokens.json"),
        users_path=tmp_path / "web-users.json",
        clock=lambda: datetime(2026, 12, 2, 17, 0, tzinfo=timezone.utc),
    )


def _request(
    context: ApiContext,
    username: str = "gurunath",
    password: str = "gurunath@123",
) -> tuple[int, dict[str, object]]:
    status, _headers, raw = handle(
        {
            "method": "POST",
            "path": "/api/v1/login",
            "headers": {"Content-Type": "application/json", "User-Agent": "S64b test browser"},
            "body": {"username": username, "password": password},
        },
        context,
    )
    assert isinstance(raw, bytes)
    return status, json.loads(raw)


def test_login_creates_token_that_works_as_bearer(tmp_path: Path) -> None:
    context = _context(tmp_path)

    status, payload = _request(context)

    assert status == 201
    assert payload["device"]["name"] == "login:gurunath S64b test browser"  # type: ignore[index]
    auth_status, _headers, _raw = handle(
        {
            "method": "GET",
            "path": "/api/v1/csrf",
            "headers": {"Authorization": f"Bearer {payload['token']}"},
        },
        context,
    )
    assert auth_status == 200


def test_wrong_password_is_rejected_and_username_is_case_insensitive(tmp_path: Path) -> None:
    context = _context(tmp_path)

    assert _request(context, password="wrong") == (401, {"error": "invalid_login"})
    audit = context.event_log.rows[-1].payload  # type: ignore[attr-defined]
    assert audit["args"] == {"username": "gurunath"}
    assert "password" not in json.dumps(audit)
    assert _request(context, username="GuRuNaTh")[0] == 201


def test_sixth_failure_within_window_is_rate_limited(tmp_path: Path) -> None:
    context = _context(tmp_path)

    for _ in range(5):
        assert _request(context, password="wrong")[0] == 401
    status, payload = _request(context, password="wrong")

    assert status == 429
    assert payload == {"error": "too_many_attempts", "retry_after_seconds": 900}


def test_users_file_is_created_with_only_hashed_default_password(tmp_path: Path) -> None:
    context = _context(tmp_path)

    assert _request(context)[0] == 201

    raw = (tmp_path / "web-users.json").read_text(encoding="utf-8")
    document = json.loads(raw)
    assert document["version"] == 1
    assert document["users"][0]["username"] == "gurunath"
    assert document["users"][0]["iterations"] == 600_000
    assert "gurunath@123" not in raw


def test_set_password_replaces_a_user_case_insensitively(tmp_path: Path) -> None:
    users_path = tmp_path / "web-users.json"
    set_password(users_path, "GURUNATH", "replacement")
    context = _context(tmp_path)

    assert _request(context, password="gurunath@123")[0] == 401
    assert _request(context, username="Gurunath", password="replacement")[0] == 201
    assert len(json.loads(users_path.read_text(encoding="utf-8"))["users"]) == 1


def test_login_requires_post_and_json(tmp_path: Path) -> None:
    context = _context(tmp_path)
    status, headers, _raw = handle({"method": "GET", "path": "/api/v1/login"}, context)
    assert status == 405
    assert headers["Allow"] == "POST"

    status, _headers, raw = handle(
        {"method": "POST", "path": "/api/v1/login", "headers": {}, "body": {}}, context
    )
    assert status == 415
    assert json.loads(raw) == {"error": "unsupported_media_type"}


@pytest.mark.parametrize("page", ["today.html", "stock.html", "strategies.html", "health.html"])
def test_pages_have_login_modal_and_local_token_storage(page: str) -> None:
    source = (Path(__file__).parents[2] / "src" / "stock_gplm" / "app" / "static" / page).read_text(
        encoding="utf-8"
    )

    assert 'id="loginModal"' in source
    assert ">Sign in<" in source
    assert ">User ID<" in source
    assert 'type="password"' in source
    assert "localStorage.getItem('gplmApiToken')" in source
    assert "sessionStorage.getItem(k)" in source
    assert "window.prompt" not in source
    assert "Wrong user ID or password" in source
    assert "Too many attempts - try again in" in source

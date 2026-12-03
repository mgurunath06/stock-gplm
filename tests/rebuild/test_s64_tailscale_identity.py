from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from stock_gplm.app.api.__main__ import _trusted_tailscale_logins
from stock_gplm.app.api.handlers import ApiContext, handle


TRUSTED_LOGIN = "m.gurunath@gmail.com"
AUTH_MESSAGE = (
    "Not authorised - open this page over Tailscale on your own device, "
    "or add #token=... to the address."
)


class _Tokens:
    def verify_identity(self, token: str) -> str | None:
        return "bearer-device" if token == "valid-token" else None


def _context(*, trusted: list[str] | None = None) -> ApiContext:
    kwargs = {} if trusted is None else {"trusted_tailscale_logins": trusted}
    return ApiContext(
        event_log=SimpleNamespace(),
        strategy_library=SimpleNamespace(),
        token_store=_Tokens(),  # type: ignore[arg-type]
        **kwargs,
    )


def _status(
    context: ApiContext,
    *,
    headers: dict[str, str] | None = None,
    remote_addr: str | None = "127.0.0.1",
) -> tuple[int, dict[str, object]]:
    request: dict[str, object] = {
        "method": "GET",
        "path": "/api/v1/csrf",
        "headers": headers or {},
    }
    if remote_addr is not None:
        request["remote_addr"] = remote_addr
    status, _headers, raw = handle(request, context)
    assert isinstance(raw, bytes)
    return status, json.loads(raw)


def test_tailscale_login_matches_header_and_value_case_insensitively() -> None:
    status, payload = _status(
        _context(),
        headers={"TaIlScAlE-UsEr-LoGiN": TRUSTED_LOGIN.upper()},
    )

    assert status == 200
    assert payload["csrf_token"]


@pytest.mark.parametrize(
    "headers",
    [
        {"Tailscale-User-Login": "someone@example.com"},
        {},
    ],
)
def test_wrong_or_missing_tailscale_login_is_unauthorised(headers: dict[str, str]) -> None:
    assert _status(_context(), headers=headers)[0] == 401


def test_valid_bearer_token_still_works() -> None:
    assert _status(
        _context(trusted=[]),
        headers={"Authorization": "Bearer valid-token"},
        remote_addr="192.0.2.10",
    )[0] == 200


def test_empty_trusted_login_list_disables_tailscale_identity() -> None:
    assert _status(
        _context(trusted=[]),
        headers={"Tailscale-User-Login": TRUSTED_LOGIN},
    )[0] == 401


def test_tailscale_identity_requires_loopback_when_peer_is_exposed() -> None:
    assert _status(
        _context(),
        headers={"Tailscale-User-Login": TRUSTED_LOGIN},
        remote_addr="100.64.0.10",
    )[0] == 401


def test_missing_peer_mapping_relies_on_loopback_api_binding() -> None:
    assert _status(
        _context(),
        headers={"Tailscale-User-Login": TRUSTED_LOGIN},
        remote_addr=None,
    )[0] == 200


def test_invalid_bearer_can_fall_back_to_trusted_tailscale_identity() -> None:
    assert _status(
        _context(),
        headers={
            "Authorization": "Bearer invalid-token",
            "Tailscale-User-Login": TRUSTED_LOGIN,
        },
    )[0] == 200


def test_environment_override_replaces_configured_logins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GPLM_TRUSTED_TAILSCALE_LOGINS", " owner@example.com,SECOND@example.com ")
    trusted = _trusted_tailscale_logins({"trusted_tailscale_logins": [TRUSTED_LOGIN]})

    assert trusted == ["owner@example.com", "SECOND@example.com"]
    assert _status(
        _context(trusted=trusted),
        headers={"Tailscale-User-Login": "second@EXAMPLE.com"},
    )[0] == 200
    assert _status(
        _context(trusted=trusted),
        headers={"Tailscale-User-Login": TRUSTED_LOGIN},
    )[0] == 401


def test_empty_environment_override_disables_tailscale_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GPLM_TRUSTED_TAILSCALE_LOGINS", "")
    assert _trusted_tailscale_logins({"trusted_tailscale_logins": [TRUSTED_LOGIN]}) == []


def test_owner_login_is_the_default_when_config_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GPLM_TRUSTED_TAILSCALE_LOGINS", raising=False)
    assert _trusted_tailscale_logins({}) == [TRUSTED_LOGIN]


@pytest.mark.parametrize("page", ["today.html", "stock.html", "strategies.html", "health.html"])
def test_app_pages_keep_hash_tokens_without_prompt_and_show_401_guidance(page: str) -> None:
    source = (Path(__file__).parents[2] / "src" / "stock_gplm" / "app" / "static" / page).read_text(
        encoding="utf-8"
    )

    assert "window.prompt('Stock GPLM access token" not in source
    assert "h.get('token')" in source
    assert "localStorage.setItem(k,t)" in source
    assert "sessionStorage.getItem(k)" in source
    assert 'id="loginModal"' in source

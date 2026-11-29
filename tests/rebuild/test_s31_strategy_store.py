from __future__ import annotations

import json
from pathlib import Path

import pytest

from stock_gplm.app.api.auth import TokenStore
from stock_gplm.app.api.handlers import ApiContext, handle
from stock_gplm.app.eventlog import EventLog
from stock_gplm.app.live_lab import load_strats
from stock_gplm.app.strategy_library import StrategyConfigError, StrategyLibrary


def strategy_doc(strategy_id: str, *, entry: str = "close > open") -> dict:
    return {
        "id": strategy_id,
        "name": strategy_id,
        "origin": "USER_DEFINED",
        "direction": "long",
        "entry": entry,
        "exit": {"max_hold_bars": 10},
        "applicability": {"symbols": "*", "timeframes": ["5m"]},
    }


def promote_active(library: StrategyLibrary, strategy_id: str) -> None:
    for state in ("Backtested", "Shadow", "Active"):
        library.transition(strategy_id, state, effective_from_bar="2026-11-29T09:15",
                           actor="owner", reason=f"promote to {state}")


def test_create_and_edit_keep_immutable_running_version_and_shipped_bytes(tmp_path: Path) -> None:
    shipped = tmp_path / "config" / "strategies" / "library"
    shipped.mkdir(parents=True)
    shipped_file = shipped / "alpha.json"
    shipped_file.write_text(json.dumps(strategy_doc("alpha"), indent=2) + "\n", encoding="utf-8")
    before = shipped_file.read_bytes()
    home = tmp_path / "strategy-home"
    library = StrategyLibrary([shipped], home)
    promote_active(library, "alpha")

    edited = library.edit("alpha", {"name": "Alpha version 2"})
    versions = library.versions_of("alpha")

    assert edited.version == 2 and edited.state == "Draft"
    assert [(item.version, item.state) for item in versions] == [(1, "Active"), (2, "Draft")]
    assert len(list((home / "user" / "alpha").glob("v2-*.json"))) == 1
    loaded, _inventory = load_strats([shipped], home)
    assert [(item["id"], item["definition"].version, item["state"]) for item in loaded] == [
        ("alpha", 1, "Active")
    ]
    assert shipped_file.read_bytes() == before

    created = library.create(strategy_doc("new-rule"))
    assert created.version == 1 and created.state == "Draft"
    state = library.state()["strategies"]
    assert any(key.startswith("1:") for key in state["new-rule"]["versions"])


def test_validation_rejects_future_bar_missing_exit_and_unknown_field(tmp_path: Path) -> None:
    library = StrategyLibrary([], tmp_path / "strategy-home")
    with pytest.raises(StrategyConfigError, match=r"entry: negative lag -1 reads a future bar"):
        library.create(strategy_doc("future", entry="close[-1] > open"))

    missing_exit = strategy_doc("no-exit")
    missing_exit.pop("exit")
    with pytest.raises(StrategyConfigError, match=r"^exit:"):
        library.create(missing_exit)

    unknown = strategy_doc("unknown")
    unknown["mystery"] = True
    with pytest.raises(StrategyConfigError, match=r"unknown field mystery"):
        library.create(unknown)


class Tokens:
    def verify_identity(self, token: str) -> str | None:
        return "phone-1" if token == "good" else None


def request(context: ApiContext, method: str, path: str, body: dict | None = None,
            headers: dict[str, str] | None = None) -> tuple[int, dict]:
    request_headers = {"Authorization": "Bearer good"}
    request_headers.update(headers or {})
    status, _response_headers, raw = handle({
        "method": method,
        "path": path,
        "headers": request_headers,
        "body": body or {},
    }, context)
    return status, json.loads(raw.decode("utf-8"))


def test_api_create_edit_list_versions_are_protected_audited_and_idempotent(tmp_path: Path) -> None:
    event_log = EventLog(tmp_path / "events.sqlite3")
    library = StrategyLibrary([], tmp_path / "strategy-home")
    context = ApiContext(event_log, library, Tokens())  # type: ignore[arg-type]
    try:
        unauthorized, _headers, _raw = handle({
            "method": "POST", "path": "/api/v1/strategies", "body": strategy_doc("api-rule")
        }, context)
        assert unauthorized == 401

        create_headers = {"Idempotency-Key": "create-api-rule"}
        first = request(context, "POST", "/api/v1/strategies", strategy_doc("api-rule"), create_headers)
        replay = request(context, "POST", "/api/v1/strategies", strategy_doc("different"), create_headers)
        assert first == replay
        assert first[0] == 201
        assert first[1]["strategy"]["version"] == 1
        assert first[1]["strategy"]["state"] == "Draft"

        edit_headers = {"Idempotency-Key": "edit-api-rule"}
        edited = request(context, "POST", "/api/v1/strategies/api-rule/versions",
                         {"changes": {"name": "API rule v2"}}, edit_headers)
        edit_replay = request(context, "POST", "/api/v1/strategies/api-rule/versions",
                              {"changes": {"name": "ignored"}}, edit_headers)
        assert edited == edit_replay
        assert edited[0] == 201
        assert edited[1]["strategy"]["version"] == 2
        assert edited[1]["strategy"]["state"] == "Draft"

        status, detail = request(context, "GET", "/api/v1/strategies/api-rule")
        assert status == 200
        assert [(row["version"], row["state"]) for row in detail["versions"]] == [
            (1, "Draft"), (2, "Draft")
        ]
        actions = [event.payload.get("action") for event in event_log.tail(0) if event.kind == "audit"]
        assert "strategy_create" in actions and "strategy_edit" in actions
    finally:
        event_log.close()


def test_openapi_contains_s31_contract() -> None:
    path = Path(__file__).parents[2] / "src" / "stock_gplm" / "app" / "api" / "openapi.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    assert {"get", "post"} <= set(document["paths"]["/api/v1/strategies"])
    assert "get" in document["paths"]["/api/v1/strategies/{id}"]
    assert "post" in document["paths"]["/api/v1/strategies/{id}/versions"]

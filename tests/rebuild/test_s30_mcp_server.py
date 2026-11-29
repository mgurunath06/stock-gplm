from __future__ import annotations

from io import StringIO
import json
from typing import Any
from urllib.parse import urlsplit

from stock_gplm.app.mcp_server import ApiClient, McpServer, TOOLS, serve


EXPECTED_TOOLS = {
    "get_signals", "get_stock", "get_strategies", "get_processes", "why_not",
    "get_paper_results", "get_health", "request_strategy_state",
    "request_process_action", "mark_took", "mark_skip",
}


class FakeTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, str], Any]] = []
        self.status = 200
        self.payload: Any = {"status": "ok", "last_event_seq": 7}

    def __call__(self, method: str, url: str, headers: Any, body: bytes | None) -> tuple[int, bytes]:
        parsed = json.loads(body.decode("utf-8")) if body is not None else None
        self.calls.append((method, url, dict(headers), parsed))
        return self.status, json.dumps(self.payload).encode("utf-8")


def rpc(server: McpServer, method: str, params: dict[str, Any] | None = None, request_id: int = 1) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    response = server.dispatch(message)
    assert response is not None
    return response


def make_server() -> tuple[McpServer, FakeTransport]:
    transport = FakeTransport()
    return McpServer(ApiClient("device.secret", transport=transport)), transport


def test_initialize_handshake_and_initialized_notification() -> None:
    server, _transport = make_server()
    response = rpc(server, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {}})
    result = response["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["serverInfo"]["name"] == "stock-gplm"
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert server.dispatch({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert rpc(server, "ping")["result"] == {}


def test_tools_list_is_exact_and_has_object_json_schemas() -> None:
    server, _transport = make_server()
    listed = rpc(server, "tools/list")["result"]["tools"]
    assert {tool["name"] for tool in listed} == EXPECTED_TOOLS
    assert len(listed) == len(EXPECTED_TOOLS) == len(TOOLS)
    for tool in listed:
        assert isinstance(tool["description"], str) and tool["description"]
        schema = tool["inputSchema"]
        assert schema["type"] == "object"
        assert isinstance(schema["properties"], dict)
        assert schema["additionalProperties"] is False
        assert set(schema.get("required", ())) <= set(schema["properties"])
        for rule in schema["properties"].values():
            assert rule["type"] == "string"


def test_read_tool_returns_api_data_as_text_and_sends_bearer_token() -> None:
    server, transport = make_server()
    response = rpc(server, "tools/call", {"name": "get_health", "arguments": {}})
    result = response["result"]
    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"]) == {"status": "ok", "last_event_seq": 7}
    method, url, headers, body = transport.calls[-1]
    assert (method, urlsplit(url).path, body) == ("GET", "/api/v1/health", None)
    assert headers["Authorization"] == "Bearer device.secret"


def test_write_tools_request_confirmation_but_no_tool_can_confirm() -> None:
    server, transport = make_server()
    transport.status = 202
    transport.payload = {"confirmation_id": "pending-123", "expires": "soon"}
    response = rpc(server, "tools/call", {
        "name": "request_strategy_state",
        "arguments": {"strategy": "owner-ema", "to_state": "Active", "reason": "owner request"},
    })
    text = response["result"]["content"][0]["text"]
    assert response["result"]["isError"] is False
    assert text == (
        "waiting for confirmation pending-123: approve in the app, with "
        "`gplm approve pending-123`, or the phone button within 2 minutes"
    )
    assert "/confirmations/" not in transport.calls[-1][1]
    assert not any("confirm" in name or "approve" in name for name in EXPECTED_TOOLS)

    transport.payload = {"confirmation_id": "pending-456"}
    response = rpc(server, "tools/call", {
        "name": "request_process_action", "arguments": {"name": "engine", "action": "restart"},
    })
    assert "waiting for confirmation pending-456" in response["result"]["content"][0]["text"]
    assert urlsplit(transport.calls[-1][1]).path == "/api/v1/processes/engine/restart"


def test_mark_tools_use_immediate_journal_endpoints() -> None:
    server, transport = make_server()
    transport.payload = {"ok": True, "result": "recorded"}
    response = rpc(server, "tools/call", {
        "name": "mark_took", "arguments": {"signal_key": "a/b", "note": "filled"},
    })
    assert response["result"]["isError"] is False
    assert urlsplit(transport.calls[-1][1]).path == "/api/v1/signals/a%2Fb/took"
    assert transport.calls[-1][3] == {"note": "filled"}


def test_api_401_is_a_tool_error() -> None:
    server, transport = make_server()
    transport.status = 401
    transport.payload = {"error": "unauthorized"}
    result = rpc(server, "tools/call", {"name": "get_health", "arguments": {}})["result"]
    assert result["isError"] is True
    assert "HTTP 401" in result["content"][0]["text"]
    assert "unauthorized" in result["content"][0]["text"]


def test_unknown_method_is_json_rpc_method_not_found() -> None:
    server, _transport = make_server()
    response = rpc(server, "can/approve", {})
    assert response["error"] == {"code": -32601, "message": "Method not found"}


def test_stdio_contains_only_json_rpc_messages(capsys: Any) -> None:
    server, _transport = make_server()
    source = StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n" +
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n" +
        "not-json\n"
    )
    output = StringIO()
    serve(server, instream=source, outstream=output)
    lines = output.getvalue().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0]) == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert json.loads(lines[1])["error"]["code"] == -32700
    assert capsys.readouterr().out == ""

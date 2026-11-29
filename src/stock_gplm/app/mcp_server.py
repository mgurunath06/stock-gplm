"""Stock GPLM Model Context Protocol server.

The server uses JSON-RPC 2.0 over newline-delimited JSON on standard input and
standard output. It is an authenticated client of the local Stock GPLM API;
it never reads the event ledger or changes application state directly.

README -- register with Claude in VS Code or Claude Desktop (the same command
works with any MCP client)::

    {
      "mcpServers": {
        "stock-gplm": {
          "command": "python",
          "args": ["-m", "stock_gplm.app.mcp_server"],
          "env": {"GPLM_API_TOKEN": "<revocable device token>",
                  "GPLM_API_PORT": "8766"}
        }
      }
    }

Instead of ``GPLM_API_TOKEN``, put the token (and only the token) in
``%APPDATA%\\stock-gplm\\mcp-token.txt``. Revoking that API device token cuts
the MCP client off immediately. Protocol logs are written to stderr only.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any, TextIO
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


LOGGER = logging.getLogger(__name__)
PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "stock-gplm", "version": "1.0.0"}
TOKEN_FILE_NAME = "mcp-token.txt"

Transport = Callable[[str, str, Mapping[str, str], bytes | None], tuple[int, bytes]]


def _object_schema(properties: Mapping[str, Any], required: tuple[str, ...] = ()) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": dict(properties),
        "additionalProperties": False,
    }
    if required:
        schema["required"] = list(required)
    return schema


_TEXT = {"type": "string"}
TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "get_signals",
        "description": "Get today's signals, optionally filtered by timeframe, side, strategy, or state.",
        "inputSchema": _object_schema({
            "tf": _TEXT, "side": _TEXT, "strategy": _TEXT, "state": _TEXT,
        }),
    },
    {
        "name": "get_stock",
        "description": "Get the latest candles, signals, fires, and paper trades for one stock.",
        "inputSchema": _object_schema({"symbol": _TEXT}, ("symbol",)),
    },
    {
        "name": "get_strategies",
        "description": "Get strategy lifecycle state, drift status, and paper summary.",
        "inputSchema": _object_schema({}),
    },
    {
        "name": "get_processes",
        "description": "Get PC process status and Oracle readiness.",
        "inputSchema": _object_schema({}),
    },
    {
        "name": "why_not",
        "description": "Get the stored decision trace and first failing condition for a fired signal.",
        "inputSchema": _object_schema(
            {"symbol": _TEXT, "tf": _TEXT, "strategy": _TEXT, "bar": _TEXT},
            ("symbol", "tf", "strategy"),
        ),
    },
    {
        "name": "get_paper_results",
        "description": "Get paper-trading summaries for all strategies or one strategy.",
        "inputSchema": _object_schema({"strategy": _TEXT}),
    },
    {
        "name": "get_health",
        "description": "Get API and event-ledger health.",
        "inputSchema": _object_schema({}),
    },
    {
        "name": "request_strategy_state",
        "description": "Request a strategy state change; owner confirmation is always required.",
        "inputSchema": _object_schema(
            {"strategy": _TEXT, "to_state": _TEXT, "reason": _TEXT},
            ("strategy", "to_state", "reason"),
        ),
    },
    {
        "name": "request_process_action",
        "description": "Request start, stop, or restart of a process; owner confirmation is always required.",
        "inputSchema": _object_schema({
            "name": _TEXT,
            "action": {"type": "string", "enum": ["start", "stop", "restart"]},
        }, ("name", "action")),
    },
    {
        "name": "mark_took",
        "description": "Record once that the owner took a signal.",
        "inputSchema": _object_schema({"signal_key": _TEXT, "note": _TEXT}, ("signal_key",)),
    },
    {
        "name": "mark_skip",
        "description": "Record once that the owner skipped a signal.",
        "inputSchema": _object_schema({"signal_key": _TEXT, "note": _TEXT}, ("signal_key",)),
    },
)


def token_file(appdata: str | Path | None = None) -> Path:
    """Return the documented per-user token-file location."""

    root = Path(appdata) if appdata is not None else Path(os.environ.get("APPDATA", ""))
    if not str(root):
        raise RuntimeError("GPLM_API_TOKEN is unset and APPDATA is unavailable")
    return root / "stock-gplm" / TOKEN_FILE_NAME


def load_token(path: str | Path | None = None) -> str:
    """Load the clear device token from the environment or the token file."""

    value = os.environ.get("GPLM_API_TOKEN", "").strip()
    if value:
        return value
    location = Path(path) if path is not None else token_file()
    try:
        value = location.read_text(encoding="utf-8").strip()
    except FileNotFoundError as exc:
        raise RuntimeError(f"API token not found: set GPLM_API_TOKEN or create {location}") from exc
    if not value:
        raise RuntimeError(f"API token file is empty: {location}")
    return value


def _http_transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> tuple[int, bytes]:
    request = Request(url, data=body, headers=dict(headers), method=method)
    try:
        with urlopen(request, timeout=10.0) as response:  # noqa: S310 - fixed localhost base URL
            return int(response.status), response.read()
    except HTTPError as exc:
        return int(exc.code), exc.read()


class ApiClient:
    """Small authenticated client for the S28/S29 HTTP API."""

    def __init__(
        self,
        token: str,
        *,
        port: int = 8766,
        transport: Transport | None = None,
    ) -> None:
        if not token.strip():
            raise ValueError("API token is required")
        if not 1 <= port <= 65535:
            raise ValueError("API port must be between 1 and 65535")
        self.base_url = f"http://127.0.0.1:{port}"
        self.token = token.strip()
        self.transport = transport or _http_transport

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> tuple[int, Any]:
        pairs = {key: str(value) for key, value in (query or {}).items() if value not in (None, "")}
        url = self.base_url + path + (f"?{urlencode(pairs)}" if pairs else "")
        raw = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        if raw is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        status, response = self.transport(method, url, headers, raw)
        try:
            payload = json.loads(response.decode("utf-8")) if response else None
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"API returned invalid JSON (HTTP {status})") from exc
        return status, payload


class McpServer:
    """JSON-RPC dispatcher whose only application dependency is ``ApiClient``."""

    def __init__(self, api: ApiClient) -> None:
        self.api = api

    def dispatch(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, Mapping) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            return _error(message.get("id") if isinstance(message, Mapping) else None, -32600, "Invalid Request")
        request_id = message.get("id")
        notification = "id" not in message
        method = str(message["method"])
        params = message.get("params") or {}
        if not isinstance(params, Mapping):
            return None if notification else _error(request_id, -32602, "Invalid params")
        try:
            if method == "initialize":
                requested = params.get("protocolVersion")
                result = {
                    "protocolVersion": requested if isinstance(requested, str) and requested else PROTOCOL_VERSION,
                    "serverInfo": SERVER_INFO,
                    "capabilities": {"tools": {"listChanged": False}},
                }
            elif method == "notifications/initialized":
                return None
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": list(TOOLS)}
            elif method == "tools/call":
                result = self._call_tool(params)
            else:
                return None if notification else _error(request_id, -32601, "Method not found")
        except (KeyError, TypeError, ValueError) as exc:
            return None if notification else _error(request_id, -32602, "Invalid params", str(exc))
        except (OSError, RuntimeError, URLError) as exc:
            LOGGER.error("MCP request failed: %s", exc)
            return None if notification else _error(request_id, -32603, "Internal error", str(exc))
        return None if notification else {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _call_tool(self, params: Mapping[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str) or not isinstance(arguments, Mapping):
            raise ValueError("tools/call requires a name and object arguments")
        tool = next((item for item in TOOLS if item["name"] == name), None)
        if tool is None:
            return _tool_error(f"unknown tool: {name}")
        validation_error = _validate_arguments(tool["inputSchema"], arguments)
        if validation_error:
            return _tool_error(validation_error)

        method, path, query, body = _api_request(name, arguments)
        status, payload = self.api.request(method, path, query=query, body=body)
        if not 200 <= status < 300:
            detail = payload.get("error") if isinstance(payload, Mapping) else payload
            return _tool_error(f"API request failed (HTTP {status}): {detail or 'unknown error'}")
        if name in {"request_strategy_state", "request_process_action"}:
            confirmation_id = payload.get("confirmation_id") if isinstance(payload, Mapping) else None
            if not confirmation_id:
                return _tool_error("API did not create a pending confirmation")
            text = (
                f"waiting for confirmation {confirmation_id}: approve in the app, with "
                f"`gplm approve {confirmation_id}`, or the phone button within 2 minutes"
            )
            return _tool_text(text)
        if name == "get_paper_results":
            rows = payload.get("strategies", []) if isinstance(payload, Mapping) else []
            wanted = str(arguments.get("strategy", ""))
            if wanted:
                rows = [row for row in rows if isinstance(row, Mapping) and str(row.get("id")) == wanted]
            payload = {"paper_results": [
                {"strategy": row.get("id"), "state": row.get("state"), "version": row.get("version"),
                 "paper": row.get("paper")}
                for row in rows if isinstance(row, Mapping)
            ]}
        return _tool_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def _api_request(
    name: str, arguments: Mapping[str, Any]
) -> tuple[str, str, Mapping[str, Any] | None, Mapping[str, Any] | None]:
    if name == "get_signals":
        return "GET", "/api/v1/signals", arguments, None
    if name == "get_stock":
        return "GET", f"/api/v1/stocks/{quote(str(arguments['symbol']), safe='')}", None, None
    if name in {"get_strategies", "get_paper_results"}:
        return "GET", "/api/v1/strategies", None, None
    if name == "get_processes":
        return "GET", "/api/v1/processes", None, None
    if name == "why_not":
        return "GET", "/api/v1/why", arguments, None
    if name == "get_health":
        return "GET", "/api/v1/health", None, None
    if name == "request_strategy_state":
        strategy = quote(str(arguments["strategy"]), safe="")
        body = {"to_state": arguments["to_state"], "reason": arguments["reason"]}
        return "POST", f"/api/v1/strategies/{strategy}/state", None, body
    if name == "request_process_action":
        process = quote(str(arguments["name"]), safe="")
        action = quote(str(arguments["action"]), safe="")
        return "POST", f"/api/v1/processes/{process}/{action}", None, {}
    if name in {"mark_took", "mark_skip"}:
        signal = quote(str(arguments["signal_key"]), safe="")
        action = "took" if name == "mark_took" else "skip"
        return "POST", f"/api/v1/signals/{signal}/{action}", None, {"note": arguments.get("note", "")}
    raise ValueError(f"unknown tool: {name}")


def _validate_arguments(schema: Mapping[str, Any], arguments: Mapping[str, Any]) -> str | None:
    properties = schema.get("properties", {})
    unknown = sorted(set(arguments) - set(properties))
    if unknown:
        return f"unexpected argument: {unknown[0]}"
    for name in schema.get("required", []):
        if name not in arguments or arguments[name] == "":
            return f"missing required argument: {name}"
    for name, value in arguments.items():
        rule = properties[name]
        if rule.get("type") == "string" and not isinstance(value, str):
            return f"argument {name} must be a string"
        if "enum" in rule and value not in rule["enum"]:
            return f"argument {name} must be one of: {', '.join(rule['enum'])}"
    return None


def _tool_text(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": False}


def _tool_error(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": True}


def _error(request_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def serve(
    server: McpServer,
    *,
    instream: TextIO = sys.stdin,
    outstream: TextIO = sys.stdout,
) -> None:
    """Serve one newline-delimited JSON-RPC message per input line."""

    for line in instream:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            response = _error(None, -32700, "Parse error", str(exc))
        else:
            response = server.dispatch(message)
        if response is not None:
            outstream.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
            outstream.flush()


def main() -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        port = int(os.environ.get("GPLM_API_PORT", "8766"))
        server = McpServer(ApiClient(load_token(), port=port))
    except (OSError, RuntimeError, ValueError) as exc:
        LOGGER.error("cannot start Stock GPLM MCP server: %s", exc)
        return 2
    serve(server)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["ApiClient", "McpServer", "TOOLS", "load_token", "main", "serve", "token_file"]

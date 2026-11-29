"""Narrow chat-facing CLI for the S30 MCP tools."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import json
import os
from typing import Any

from .mcp_server import ApiClient, McpServer, TOOLS, load_token


WRITE_TOOLS = frozenset({
    "request_strategy_state",
    "request_process_action",
    "mark_took",
    "mark_skip",
})


def _content_text(result: Mapping[str, Any]) -> str:
    content = result.get("content", [])
    if not isinstance(content, list) or not content or not isinstance(content[0], Mapping):
        raise RuntimeError("MCP tool returned no text")
    text = content[0].get("text")
    if not isinstance(text, str):
        raise RuntimeError("MCP tool returned no text")
    return text


def _one_line(value: Any) -> str:
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (str, int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _plain(payload: Any) -> str:
    """Render API JSON as a short chat reply rather than a JSON dump."""

    if isinstance(payload, Mapping):
        lines: list[str] = []
        for key, value in payload.items():
            label = str(key).replace("_", " ")
            if isinstance(value, list):
                lines.append(f"{label}: {len(value)}")
                for row in value[:10]:
                    if isinstance(row, Mapping):
                        lines.append("- " + ", ".join(
                            f"{str(k).replace('_', ' ')}: {_one_line(v)}" for k, v in row.items()
                        ))
                    else:
                        lines.append(f"- {_one_line(row)}")
                if len(value) > 10:
                    lines.append(f"- and {len(value) - 10} more")
            elif isinstance(value, Mapping):
                lines.append(f"{label}: " + ", ".join(
                    f"{str(k).replace('_', ' ')}: {_one_line(v)}" for k, v in value.items()
                ))
            else:
                lines.append(f"{label}: {_one_line(value)}")
        return "\n".join(lines) if lines else "No results."
    if isinstance(payload, list):
        return _plain({"results": payload})
    return _one_line(payload)


def run_tool(
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    tool_table: Sequence[Mapping[str, Any]] = TOOLS,
    call_tool: Callable[[str, Mapping[str, Any]], Mapping[str, Any]] | None = None,
    as_json: bool = False,
) -> tuple[int, str]:
    """Dispatch one allowed MCP tool, with injectable dependencies for tests."""

    names = [str(tool["name"]) for tool in tool_table]
    if tool_name not in names:
        return 2, f"Unknown tool: {tool_name}\nAvailable tools: {', '.join(names)}"

    if call_tool is None:
        port = int(os.environ.get("GPLM_API_PORT", "8766"))
        server = McpServer(ApiClient(load_token(), port=port))
        call_tool = lambda name, args: server._call_tool({"name": name, "arguments": args})

    result = call_tool(tool_name, arguments)
    text = _content_text(result)
    if result.get("isError"):
        return 1, text

    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return 0, text

    if tool_name in WRITE_TOOLS and isinstance(payload, Mapping):
        confirmation_id = payload.get("confirmation_id")
        if confirmation_id:
            return 0, (
                f"waiting for confirmation {confirmation_id}: confirm in the app, with "
                f"gplm approve {confirmation_id}, or the phone button within 2 minutes"
            )
    if as_json:
        return 0, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    return 0, _plain(payload)


def main(
    argv: Sequence[str] | None = None,
    *,
    tool_table: Sequence[Mapping[str, Any]] = TOOLS,
    call_tool: Callable[[str, Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> int:
    """Run one tool. ``argv`` is ``TOOL [JSON] [--json]``."""

    import argparse

    parser = argparse.ArgumentParser(prog="gplm agent")
    parser.add_argument("tool")
    parser.add_argument("json_args", nargs="?", default="{}")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        arguments = json.loads(args.json_args)
        if not isinstance(arguments, Mapping):
            raise ValueError("JSON arguments must be an object")
        code, output = run_tool(
            args.tool, arguments, tool_table=tool_table, call_tool=call_tool, as_json=args.json
        )
    except (json.JSONDecodeError, OSError, RuntimeError, ValueError) as exc:
        code, output = 2, f"ERROR: {exc}"
    print(output, flush=True)
    return code


__all__ = ["WRITE_TOOLS", "main", "run_tool"]

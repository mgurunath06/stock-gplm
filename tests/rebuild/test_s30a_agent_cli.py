from __future__ import annotations

import json
from pathlib import Path
import shutil

from stock_gplm.app import agent_cli


FAKE_TOOLS = (
    {"name": "get_health"},
    {"name": "request_process_action"},
)


def _fake_call(name: str, arguments: dict[str, object]) -> dict[str, object]:
    if name == "get_health":
        text = json.dumps({"status": "healthy", "ledger_ok": True})
    else:
        text = json.dumps({"confirmation_id": "confirm-123"})
    return {"content": [{"type": "text", "text": text}], "isError": False}


def test_read_tool_prints_short_plain_text(capsys) -> None:
    code = agent_cli.main(["get_health", "{}"], tool_table=FAKE_TOOLS, call_tool=_fake_call)

    assert code == 0
    output = capsys.readouterr().out
    assert "status: healthy" in output
    assert "ledger ok: yes" in output
    assert '{"status"' not in output


def test_write_tool_only_requests_confirmation(capsys) -> None:
    code = agent_cli.main(
        ["request_process_action", '{"name":"engine","action":"restart"}'],
        tool_table=FAKE_TOOLS,
        call_tool=_fake_call,
    )

    assert code == 0
    assert "waiting for confirmation confirm-123" in capsys.readouterr().out


def test_unknown_tool_exits_two_and_lists_tools(capsys) -> None:
    code = agent_cli.main(["approve", "{}"], tool_table=FAKE_TOOLS, call_tool=_fake_call)

    assert code == 2
    output = capsys.readouterr().out
    assert "Unknown tool: approve" in output
    assert "get_health" in output
    assert all(tool["name"] != "approve" for tool in agent_cli.TOOLS)


def test_openclaw_files_are_narrow_and_installer_does_not_edit_config(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    skill = (root / "deploy/openclaw/skills/stock-gplm/SKILL.md").read_text(encoding="utf-8")
    installer = (root / "deploy/openclaw/install.ps1").read_text(encoding="utf-8")

    assert skill.startswith("---\nname: stock-gplm\ndescription:")
    assert "gplm agent" in skill
    assert "Never run any other shell command" in skill
    assert "Never confirm or approve" in skill
    assert "openclaw.json" not in installer.lower()
    assert "Copy-Item" in installer
    assert "gplm agent get_health" in installer

    destination = tmp_path / "skills" / "stock-gplm"
    source = root / "deploy/openclaw/skills/stock-gplm"
    shutil.copytree(source, destination, dirs_exist_ok=True)
    shutil.copytree(source, destination, dirs_exist_ok=True)
    assert (destination / "SKILL.md").read_text(encoding="utf-8") == skill

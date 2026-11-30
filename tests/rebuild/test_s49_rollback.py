from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

import pytest

from stock_gplm.app.compare_old_new import rollback_command


@pytest.mark.skipif(shutil.which("powershell.exe") is None, reason="Windows PowerShell script; Linux CI has no powershell.exe")
def test_rollback_script_dry_run_lists_steps_and_executes_nothing(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[2]
    audit = repo / "var" / "reports" / "burnin" / "rollback.log"
    before = audit.read_bytes() if audit.exists() else None
    command = rollback_command(script=repo / "windows" / "rollback.ps1", forward=False, dry_run=True)
    result = subprocess.run(command, check=False, capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    assert lines == [
        "[1] Stop the new app with gplm stop",
        "[2] Stop and disable scheduled task 'StockGPLM Supervisor'",
        "[3] Start the old Live Lab as Start_StockGLPM_Web.bat does",
        "DRY RUN: no commands were executed and no audit record was written.",
    ]
    after = audit.read_bytes() if audit.exists() else None
    assert after == before


def test_python_wrapper_builds_forward_dry_run_command() -> None:
    script = Path("windows/rollback.ps1")
    assert rollback_command(script=script, forward=True, dry_run=True) == [
        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
        "-Forward", "-DryRun",
    ]

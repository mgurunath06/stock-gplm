from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import sys

import pytest

from stock_gplm.app import backup, cloud_retention


DAY = "2026-11-27"


def _archive(root: Path, day: str = DAY) -> Path:
    archive = root / f"stock-gplm-{day}.7z"
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_bytes(b"verified archive")
    backup.manifest_path(archive).write_text(json.dumps({
        "schema": "stock-gplm.backup-manifest.v1",
        "archive": archive.name,
        "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "files": [],
    }) + "\n", encoding="utf-8")
    return archive


def _fake_rclone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, ...]:
    script = tmp_path / "fake_rclone.py"
    script.write_text(
        "import json, os, pathlib, sys\n"
        "p = pathlib.Path(os.environ['FAKE_RCLONE_LOG'])\n"
        "with p.open('a', encoding='utf-8') as f: f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if sys.argv[1] == 'about': print(os.environ.get('FAKE_RCLONE_ABOUT', '{}'))\n"
        "elif sys.argv[1] == 'lsjson': print(os.environ.get('FAKE_RCLONE_LIST', '[]'))\n"
        "raise SystemExit(int(os.environ.get('FAKE_RCLONE_EXIT', '0')))\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FAKE_RCLONE_LOG", str(tmp_path / "rclone.jsonl"))
    return (sys.executable, str(script))


def _commands(tmp_path: Path) -> list[list[str]]:
    path = tmp_path / "rclone.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_upload_is_incremental_and_stops_on_drive_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    archive = _archive(tmp_path)
    fake = _fake_rclone(tmp_path, monkeypatch)
    monkeypatch.setattr(backup, "verify_archive", lambda *a, **k: {"ok": True})

    first = backup.upload_archives(tmp_path, "secret-password", rclone=fake)
    second = backup.upload_archives(tmp_path, "secret-password", rclone=fake)

    assert first["uploaded"] == [archive.name]
    assert second["skipped"] == [archive.name]
    commands = _commands(tmp_path)
    assert len(commands) == 2
    assert all(command[0] == "copy" for command in commands)
    assert all("--drive-stop-on-upload-limit" in command for command in commands)
    assert all("--checksum" in command for command in commands)
    ledger = backup.load_upload_ledger(backup.upload_ledger_path(tmp_path))
    assert ledger["archives"][0]["sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert "secret-password" not in json.dumps(commands)


def _uploaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, tuple[str, ...]]:
    archive = _archive(tmp_path)
    fake = _fake_rclone(tmp_path, monkeypatch)
    monkeypatch.setattr(backup, "verify_archive", lambda *a, **k: {"ok": True})
    backup.upload_archives(tmp_path, "pw", rclone=fake)
    (tmp_path / "rclone.jsonl").write_text("", encoding="utf-8")
    return archive, fake


def test_remote_space_and_file_check_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    archive, fake = _uploaded(tmp_path, monkeypatch)
    sidecar = backup.manifest_path(archive)
    monkeypatch.setenv("FAKE_RCLONE_ABOUT", json.dumps({"free": 10_000}))
    monkeypatch.setenv("FAKE_RCLONE_LIST", json.dumps([
        {"Name": archive.name, "Size": archive.stat().st_size},
        {"Name": sidecar.name, "Size": sidecar.stat().st_size},
    ]))

    report = backup.check_remote(tmp_path, "pw", rclone=fake)

    assert report["ok"]
    assert report["still_to_upload_bytes"] == 0
    assert report["confirmed"] == [archive.name]
    assert _commands(tmp_path)[0] == ["about", "gdrive:", "--json"]


def test_remote_space_check_fails_when_pending_bytes_do_not_fit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    archive = _archive(tmp_path)
    fake = _fake_rclone(tmp_path, monkeypatch)
    monkeypatch.setattr(backup, "verify_archive", lambda *a, **k: {"ok": True})
    monkeypatch.setenv("FAKE_RCLONE_ABOUT", json.dumps({"free": 1}))
    monkeypatch.setenv("FAKE_RCLONE_LIST", "[]")

    report = backup.check_remote(tmp_path, "pw", rclone=fake)

    assert not report["ok"]
    assert report["still_to_upload_bytes"] == archive.stat().st_size + backup.manifest_path(archive).stat().st_size
    assert "less than" in report["errors"][0]


def test_remote_check_detects_missing_ledger_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    archive, fake = _uploaded(tmp_path, monkeypatch)
    sidecar = backup.manifest_path(archive)
    monkeypatch.setenv("FAKE_RCLONE_ABOUT", json.dumps({"free": 10_000}))
    monkeypatch.setenv("FAKE_RCLONE_LIST", json.dumps([
        {"Name": sidecar.name, "Size": sidecar.stat().st_size},
    ]))

    report = backup.check_remote(tmp_path, "pw", rclone=fake)

    assert not report["ok"]
    assert report["errors"] == [f"remote archive missing or wrong size: {archive.name}"]


def _gate_fixture(tmp_path: Path) -> tuple[dict, dict, Path]:
    archive = _archive(tmp_path)
    identity = backup.local_archive_identity(archive)
    assert identity is not None
    backup.upload_ledger_path(tmp_path).write_text(json.dumps({
        "schema": "stock-gplm.upload-ledger.v1",
        "archives": [{
            "name": archive.name,
            "sha256": identity["sha256"],
            "size": identity["size"],
            "uploaded_at": "2026-11-30T00:00:00+00:00",
            "remote_confirmed_at": "2026-11-30T00:01:00+00:00",
        }],
    }), encoding="utf-8")
    rel = f"minute/shoonya/NSE/TEST-EQ/{DAY}.json.gz"
    return {"rel": rel, "manifest": []}, {"rel": rel, "pc_verified_at": "now"}, archive


def test_retention_gate_refuses_each_missing_condition_and_allows_complete(tmp_path: Path):
    item, receipt, archive = _gate_fixture(tmp_path)
    assert cloud_retention.retention_gate(
        item, receipt, tmp_path, deletion_enabled=True,
        existing_checks={"immutable cloud triplet": True},
    )["allowed"]

    paused = cloud_retention.retention_gate(item, receipt, tmp_path, deletion_enabled=False)
    assert "backup-gated deletion is paused" in paused["failures"]

    no_receipt = cloud_retention.retention_gate(item, None, tmp_path, deletion_enabled=True)
    assert "PC transfer ledger copy is not verified" in no_receipt["failures"]

    failed_existing = cloud_retention.retention_gate(
        item, receipt, tmp_path, deletion_enabled=True, existing_checks={"hash": False}
    )
    assert "existing check failed: hash" in failed_existing["failures"]

    ledger_path = backup.upload_ledger_path(tmp_path)
    ledger = backup.load_upload_ledger(ledger_path)
    ledger_path.unlink()
    no_upload = cloud_retention.retention_gate(item, receipt, tmp_path, deletion_enabled=True)
    assert "backup upload ledger has no matching archive" in no_upload["failures"]

    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
    ledger["archives"][0].pop("remote_confirmed_at")
    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
    unconfirmed = cloud_retention.retention_gate(item, receipt, tmp_path, deletion_enabled=True)
    assert "backup archive was not confirmed by --check-remote" in unconfirmed["failures"]

    archive.unlink()
    missing_local = cloud_retention.retention_gate(item, receipt, tmp_path, deletion_enabled=True)
    assert "verified local backup archive is missing" in missing_local["failures"]


def test_disk_pressure_warns_and_pauses_only_backfill(tmp_path: Path):
    usage = shutil._ntuple_diskusage(total=100, used=80, free=20)
    notes: list[dict] = []

    class Notifier:
        def publish(self, note):
            notes.append(note)

    decision = cloud_retention.disk_pressure(tmp_path, disk_usage=lambda _path: usage)
    allowed = cloud_retention.backfill_allowed(
        tmp_path, disk_usage=lambda _path: usage, notifier=Notifier()
    )

    assert not allowed
    assert decision["pause_backfill"]
    assert not decision["collector_paused"]
    assert not decision["reconciler_paused"]
    assert notes[0]["kind"] == "SYSTEM"
    assert "Collector and reconciler remain running" in notes[0]["message"]


def test_pressure_hook_does_not_pull_or_ack_unverified_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    rel = f"minute/shoonya/NSE/TEST-EQ/{DAY}.json.gz"
    item = {"rel": rel, "manifest": []}
    calls: list[str] = []

    class Sync:
        def _derived_have(self, _rel):
            return False

        def pull(self, _missing):
            pytest.fail("backfill must be paused")

    monkeypatch.setattr(cloud_retention, "rpc", lambda op, **_kw: calls.append(op) or [item])
    monkeypatch.setattr(cloud_retention, "local_receipt", lambda *_args: None)
    usage = shutil._ntuple_diskusage(total=100, used=80, free=20)

    assert cloud_retention.cycle(
        Sync(), tmp_path / "audit.jsonl", pressure_path=tmp_path,
        disk_usage=lambda _path: usage,
    ) == 0
    assert calls == ["list"]


def test_rclone_failure_does_not_echo_password_or_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    _archive(tmp_path)
    fake = _fake_rclone(tmp_path, monkeypatch)
    monkeypatch.setattr(backup, "verify_archive", lambda *a, **k: {"ok": True})
    monkeypatch.setenv("FAKE_RCLONE_EXIT", "9")
    monkeypatch.setenv("GPLM_NTFY_TOKEN", "do-not-log-token")

    with pytest.raises(RuntimeError, match="exit code 9"):
        backup.upload_archives(tmp_path, "do-not-log-password", rclone=fake)

    captured = capsys.readouterr()
    assert "do-not-log-password" not in captured.out + captured.err
    assert "do-not-log-token" not in captured.out + captured.err

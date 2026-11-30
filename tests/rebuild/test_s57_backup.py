from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from stock_gplm.app import backup


class Settings:
    def __init__(self, root: Path):
        self.minute_roots = (root / "minute",)
        self.daily_root = root / "daily"
        self.real_raw_tree = root / "provider"
        self.home = root / "home"
        self.events_dir = self.home / "events"
        self.strategies_dir = self.home / "strategies"
        self.reports_dir = self.home / "reports"
        self.backups_dir = self.home / "backups"
        self.db_path = self.home / "gplm.sqlite"


def write(path: Path, data: bytes, day: str = "2026-11-27") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    stamp = datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp()
    os.utime(path, (stamp, stamp))
    return path


def test_dry_run_sizes_fixture_scope(tmp_path: Path):
    settings = Settings(tmp_path)
    write(settings.minute_roots[0] / "ABC-EQ/2026-11-27.json.gz", b"1234")
    write(settings.daily_root / "ABC-EQ/2026-11-27.json.gz", b"123456")
    write(settings.events_dir / "events.jsonl", b"12")
    write(settings.home / "cache/ignored.bin", b"ignored")

    files = backup.walk_scope(settings, ["2026-11-26", "2026-11-27"])
    report = backup.dry_run_report(files, ["2026-11-27"])

    assert report["file_count"] == 3
    assert report["bytes"] == 12
    assert report["days"]["2026-11-27"] == {"file_count": 3, "bytes": 12}
    assert report["estimated_compressed_bytes"] == 6


def test_command_has_encryption_and_redacts_password(tmp_path: Path):
    args = backup.archive_command(Path("7z"), tmp_path / "sample.7z", "top-secret")
    assert "-mhe=on" in args
    assert "-mem=AES256" in args
    assert "-ptop-secret" in args
    rendered = backup.redacted_command(args, "top-secret")
    assert "top-secret" not in rendered
    assert "<redacted>" in rendered


def test_manifest_and_tree_verification_detect_corruption(tmp_path: Path):
    source = write(tmp_path / "source/a.txt", b"alpha")
    archive = write(tmp_path / "sample.7z", b"archive")
    item = backup.BackupFile(source, "raw/minute/0/a.txt", "2026-11-27", 5)
    manifest = backup.create_manifest(archive, [item])
    extracted = tmp_path / "extracted"
    restored = write(extracted / item.relative_path, b"alpha")

    assert backup.verify_tree(extracted, manifest)["ok"]
    restored.write_bytes(b"ALPHA")
    report = backup.verify_tree(extracted, manifest)
    assert not report["ok"]
    assert report["errors"] == ["sha256 mismatch: raw/minute/0/a.txt"]


def test_resume_skips_archive_that_verifies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    archive = write(tmp_path / "stock-gplm-2026-11-27.7z", b"archive")
    write(backup.manifest_path(archive), b"{}")
    monkeypatch.setattr(backup, "verify_archive", lambda *args, **kwargs: {"ok": True})
    monkeypatch.setattr(backup, "create_day_archive", lambda *args, **kwargs: pytest.fail("must skip"))

    result = backup.run_backup([], ["2026-11-27"], tmp_path, "pw", seven_zip=Path("7z"))

    assert result == {"created": [], "skipped": ["2026-11-27"], "empty": []}


def test_password_from_environment_and_fake_credential_reader():
    called = []
    assert backup.backup_password({"GPLM_BACKUP_PASSWORD": "from-env"}, lambda target: pytest.fail(target)) == "from-env"
    assert backup.backup_password({}, lambda target: called.append(target) or "from-credential") == "from-credential"
    assert called == ["stock-gplm-backup"]


@pytest.mark.skipif(os.name != "nt", reason="real round trip targets Windows 7-Zip; the Linux CI p7zip build behaves differently")
def test_real_7zip_two_file_round_trip(tmp_path: Path):
    try:
        seven_zip = backup.find_7zip()
    except RuntimeError:
        pytest.skip("7-Zip is not installed")
    source = tmp_path / "source"
    one = write(source / "one.txt", b"one")
    two = write(source / "nested/two.txt", b"two")
    files = [
        backup.BackupFile(one, "raw/minute/0/one.txt", "2026-11-27", 3),
        backup.BackupFile(two, "app/reports/nested/two.txt", "2026-11-27", 3),
    ]
    archive = backup.create_day_archive("2026-11-27", files, tmp_path / "out", "test-password", seven_zip=seven_zip)

    report = backup.verify_archive(archive, "test-password", seven_zip=seven_zip)

    assert report == {"ok": True, "file_count": 2, "errors": []}
    assert json.loads(backup.manifest_path(archive).read_text(encoding="utf-8"))["archive_sha256"]


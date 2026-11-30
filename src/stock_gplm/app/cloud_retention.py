"""Verify local triplets, acknowledge to Oracle, and retire matching cloud staging bytes."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from .backup import (ARCHIVE_PREFIX, load_upload_ledger, local_archive_identity,
                     upload_ledger_path)
from .cloud_link import CloudSync, SSH
from .live_lab import REPO
from .settings import load


RETENTION_REL = re.compile(
    r"(?:minute|daily)/shoonya/NSE/[A-Z0-9&_.-]+-EQ/"
    r"\d{4}-\d{2}-\d{2}(?:_\d{4}-\d{2}-\d{2})?\.json\.gz"
)
DISK_PRESSURE_PERCENT = 80.0


def disk_pressure(
    path: Path,
    *,
    disk_usage: Callable[[Path], Any] = shutil.disk_usage,
    threshold: float = DISK_PRESSURE_PERCENT,
) -> dict[str, Any]:
    """Pure disk-pressure decision; it never controls collector or reconciler."""
    usage = disk_usage(Path(path))
    total = int(usage.total)
    used = int(usage.used)
    percent = (used * 100.0 / total) if total else 100.0
    pressured = percent >= threshold
    return {
        "used_percent": percent,
        "threshold_percent": threshold,
        "pause_backfill": pressured,
        "collector_paused": False,
        "reconciler_paused": False,
    }


def backfill_allowed(
    path: Path,
    *,
    disk_usage: Callable[[Path], Any] = shutil.disk_usage,
    notifier: Any = None,
) -> bool:
    decision = disk_pressure(path, disk_usage=disk_usage)
    if not decision["pause_backfill"]:
        return True
    if notifier is not None:
        notifier.publish({
            "kind": "SYSTEM",
            "title": "Oracle disk pressure",
            "message": (
                f"Disk use is {decision['used_percent']:.1f}%; backfill and re-download are paused. "
                "Collector and reconciler remain running."
            ),
            "tags": ["warning", "floppy_disk"],
        })
    return False


def retention_gate(
    item: Mapping[str, Any],
    receipt: Mapping[str, Any] | None,
    backup_dir: Path,
    *,
    deletion_enabled: bool,
    existing_checks: Mapping[str, bool] | None = None,
) -> dict[str, Any]:
    """Prove every S58 condition before an Oracle acknowledgement may delete."""
    failures: list[str] = []
    rel = str(item.get("rel", ""))
    match = RETENTION_REL.fullmatch(rel)
    session = Path(rel).name[:10] if match else ""
    if not deletion_enabled:
        failures.append("backup-gated deletion is paused")
    archive = Path(backup_dir) / f"{ARCHIVE_PREFIX}{session}.7z"
    identity = local_archive_identity(archive) if session else None
    if identity is None:
        failures.append("verified local backup archive is missing")
    try:
        ledger = load_upload_ledger(upload_ledger_path(Path(backup_dir)))
    except (OSError, ValueError, json.JSONDecodeError):
        ledger = {"archives": []}
    row = next((candidate for candidate in ledger.get("archives", [])
                if isinstance(candidate, dict) and candidate.get("name") == archive.name), None)
    if (identity is None or row is None or row.get("sha256") != identity.get("sha256")
            or int(row.get("size", -1)) != identity.get("size")):
        failures.append("backup upload ledger has no matching archive")
    elif not row.get("remote_confirmed_at"):
        failures.append("backup archive was not confirmed by --check-remote")
    if receipt is None or receipt.get("rel") != rel or not receipt.get("pc_verified_at"):
        failures.append("PC transfer ledger copy is not verified")
    for name, passed in (existing_checks or {}).items():
        if not passed:
            failures.append(f"existing check failed: {name}")
    return {"allowed": not failures, "session": session, "failures": failures}


def stamp():
    return datetime.now(timezone.utc).isoformat()


def rpc(op, **kwargs):
    r = subprocess.run(SSH + ["~/stock-gplm-venv/bin/python ~/gplm-live/transfer_ledger.py"],
                       input=json.dumps({"op": op, **kwargs}).encode(), capture_output=True, timeout=300)
    if r.returncode:
        raise RuntimeError(r.stderr.decode(errors="replace")[-1000:])
    return json.loads(r.stdout)


def local_receipt(sync, item):
    rel = item["rel"]
    parts = rel.split("/")
    roots = ([*sync.minute_roots, *sync.minute_coverage_roots]
             if parts[0] == "minute" else [sync.daily_root])
    for root in roots:
        p = root / parts[3] / parts[4]
        pp = [p, p.with_name(p.name.replace(".json.gz", ".meta.json")), p.with_name(p.name + ".done")]
        try:
            actual = []
            for f in pp:
                if f.is_symlink() or not f.resolve().is_relative_to(root.resolve()):
                    raise ValueError("unsafe local path")
                h = hashlib.sha256()
                with f.open("rb") as stream:
                    for b in iter(lambda: stream.read(1024 * 1024), b""):
                        h.update(b)
                actual.append({"bytes": f.stat().st_size, "sha256": h.hexdigest()})
            if actual == item["manifest"]:
                return {**item, "pc_host": socket.gethostname(), "pc_paths": [str(f) for f in pp],
                        "pc_verified_at": stamp()}
        except (OSError, ValueError):
            pass
    return None


def latest_minute_payloads() -> list[str]:
    """Return every publication for the newest completed minute session."""
    command = (
        "cd StockGPLMDownloads/data && "
        "d=$(find minute/shoonya/NSE -mindepth 2 -maxdepth 2 "
        "-name '*.json.gz.done' -printf '%f\\n' 2>/dev/null | "
        "cut -c1-10 | sort -u | tail -1); "
        "test -n \"$d\" && find minute/shoonya/NSE -mindepth 2 -maxdepth 2 "
        "-name \"$d.json.gz.done\" -print"
    )
    result = subprocess.run(SSH + [command], capture_output=True, timeout=120)
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace")[-1000:])
    found = [line[:-5] for line in result.stdout.decode().splitlines()
             if line.endswith(".json.gz.done")]
    invalid = [rel for rel in found if not RETENTION_REL.fullmatch(rel)]
    if invalid:
        print(f"{stamp()} skipped-invalid-latest={len(invalid)} paths={invalid[:5]}", flush=True)
    return [rel for rel in found if RETENTION_REL.fullmatch(rel)]


def sync_latest_session(
    sync,
    *,
    pressure_path: Path | None = None,
    disk_usage: Callable[[Path], Any] = shutil.disk_usage,
    notifier: Any = None,
) -> tuple[int, int, str | None]:
    """Prioritise the latest EOD minute session before draining old staging."""
    remote = latest_minute_payloads()
    missing = [rel for rel in remote if not sync._have(rel)]
    pulled = 0
    allowed = pressure_path is None or backfill_allowed(
        pressure_path, disk_usage=disk_usage, notifier=notifier
    )
    for start in range(0, len(missing), 60) if allowed else ():
        batch = missing[start:start + 60]
        got = sync.pull(batch)
        pulled += len(got)
        print(f"{stamp()} latest-session {min(start + len(batch), len(missing))}/"
              f"{len(missing)} downloaded={pulled}", flush=True)
    session = remote[0].split("/")[-1][:10] if remote else None
    print(f"{stamp()} latest-session date={session} published={len(remote)} "
          f"missing={len(missing)} downloaded={pulled}", flush=True)
    return len(remote), pulled, session


def cycle(
    sync,
    audit,
    *,
    backup_dir: Path | None = None,
    deletion_enabled: bool = False,
    pressure_path: Path | None = None,
    disk_usage: Callable[[Path], Any] = shutil.disk_usage,
    notifier: Any = None,
):
    items = rpc("list")
    invalid = [i.get("rel") for i in items if not RETENTION_REL.fullmatch(str(i.get("rel", "")))]
    if invalid:
        print(f"{stamp()} skipped-invalid={len(invalid)} paths={invalid[:5]}", flush=True)
        items = [i for i in items if RETENTION_REL.fullmatch(str(i.get("rel", "")))]
    if not items:
        return 0
    missing = [i["rel"] for i in items
               if local_receipt(sync, i) is None and not sync._derived_have(i["rel"])]
    allowed = pressure_path is None or backfill_allowed(
        pressure_path, disk_usage=disk_usage, notifier=notifier
    )
    if missing and allowed:
        sync.pull(missing)
    receipts = [r for i in items if (r := local_receipt(sync, i)) is not None]
    # Keep a second audit copy on the PC, flushed before the destructive acknowledgement.
    with audit.open("a", encoding="utf-8") as f:
        for r in receipts:
            f.write(json.dumps({"event": "PC_VERIFIED", **r}) + "\n")
        f.flush()
        os.fsync(f.fileno())
    gated = receipts
    if backup_dir is not None:
        gated = []
        for item, receipt in ((item, next((r for r in receipts if r["rel"] == item["rel"]), None))
                              for item in items):
            gate = retention_gate(
                item, receipt, backup_dir, deletion_enabled=deletion_enabled,
                existing_checks={"local triplet matches cloud manifest": receipt is not None},
            )
            if gate["allowed"]:
                gated.append(receipt)
            elif receipt is not None:
                print(f"{stamp()} retention-refused rel={item['rel']} conditions={gate['failures']}", flush=True)
    deleted = rpc("ack", items=gated) if gated else []
    with audit.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"event": "CLOUD_DELETE_CONFIRMED", "at": stamp(), "files": deleted}) + "\n")
    print(f"{stamp()} checked={len(items)} verified={len(receipts)} deleted={len(deleted)}", flush=True)
    return len(deleted)


def main():
    from .notify_ntfy import NtfyNotifier

    s = load(REPO / "config/app/gplm.windows.json")
    sync = CloudSync([], s.daily_root, s.minute_roots, REPO / "var/live-lab/_retention",
                     minute_coverage_roots=s.minute_derived_roots)
    audit = REPO / "var/runs/cloud-transfer-audit.jsonl"
    audit.parent.mkdir(parents=True, exist_ok=True)
    deletion_enabled = os.environ.get("GPLM_BACKUP_GATED_DELETION", "").strip().lower() in {
        "1", "true", "yes", "on",
    }
    pressure_path = Path(os.environ.get("GPLM_BACKFILL_DISK_PATH", str(REPO)))
    notifier = NtfyNotifier()
    last_latest_scan = 0.0
    while True:
        try:
            if time.monotonic() - last_latest_scan >= 900:
                sync_latest_session(sync, pressure_path=pressure_path, notifier=notifier)
                last_latest_scan = time.monotonic()
            count = cycle(
                sync, audit, backup_dir=s.backups_dir, deletion_enabled=deletion_enabled,
                pressure_path=pressure_path, notifier=notifier,
            )
        except Exception as exc:
            print(f"{stamp()} ERROR {exc}", flush=True)
            count = 0
        time.sleep(5 if count else 60)


if __name__ == "__main__":
    main()

"""Verify local triplets, acknowledge to Oracle, and retire matching cloud staging bytes."""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from .cloud_link import CloudSync, SSH
from .live_lab import REPO
from .settings import load


RETENTION_REL = re.compile(
    r"(?:minute|daily)/shoonya/NSE/[A-Z0-9&_.-]+-EQ/"
    r"\d{4}-\d{2}-\d{2}(?:_\d{4}-\d{2}-\d{2})?\.json\.gz"
)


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


def sync_latest_session(sync) -> tuple[int, int, str | None]:
    """Prioritise the latest EOD minute session before draining old staging."""
    remote = latest_minute_payloads()
    missing = [rel for rel in remote if not sync._have(rel)]
    pulled = 0
    for start in range(0, len(missing), 60):
        batch = missing[start:start + 60]
        got = sync.pull(batch)
        pulled += len(got)
        print(f"{stamp()} latest-session {min(start + len(batch), len(missing))}/"
              f"{len(missing)} downloaded={pulled}", flush=True)
    session = remote[0].split("/")[-1][:10] if remote else None
    print(f"{stamp()} latest-session date={session} published={len(remote)} "
          f"missing={len(missing)} downloaded={pulled}", flush=True)
    return len(remote), pulled, session


def cycle(sync, audit):
    items = rpc("list")
    invalid = [i.get("rel") for i in items if not RETENTION_REL.fullmatch(str(i.get("rel", "")))]
    if invalid:
        print(f"{stamp()} skipped-invalid={len(invalid)} paths={invalid[:5]}", flush=True)
        items = [i for i in items if RETENTION_REL.fullmatch(str(i.get("rel", "")))]
    if not items:
        return 0
    missing = [i["rel"] for i in items
               if local_receipt(sync, i) is None and not sync._derived_have(i["rel"])]
    if missing:
        sync.pull(missing)
    receipts = [r for i in items if (r := local_receipt(sync, i)) is not None]
    # Keep a second audit copy on the PC, flushed before the destructive acknowledgement.
    with audit.open("a", encoding="utf-8") as f:
        for r in receipts:
            f.write(json.dumps({"event": "PC_VERIFIED", **r}) + "\n")
        f.flush()
        os.fsync(f.fileno())
    deleted = rpc("ack", items=receipts) if receipts else []
    with audit.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"event": "CLOUD_DELETE_CONFIRMED", "at": stamp(), "files": deleted}) + "\n")
    print(f"{stamp()} checked={len(items)} verified={len(receipts)} deleted={len(deleted)}", flush=True)
    return len(deleted)


def main():
    s = load(REPO / "config/app/gplm.windows.json")
    sync = CloudSync([], s.daily_root, s.minute_roots, REPO / "var/live-lab/_retention",
                     minute_coverage_roots=s.minute_derived_roots)
    audit = REPO / "var/runs/cloud-transfer-audit.jsonl"
    audit.parent.mkdir(parents=True, exist_ok=True)
    last_latest_scan = 0.0
    while True:
        try:
            if time.monotonic() - last_latest_scan >= 900:
                sync_latest_session(sync)
                last_latest_scan = time.monotonic()
            count = cycle(sync, audit)
        except Exception as exc:
            print(f"{stamp()} ERROR {exc}", flush=True)
            count = 0
        time.sleep(5 if count else 60)


if __name__ == "__main__":
    main()

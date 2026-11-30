"""Local, encrypted, one-session-at-a-time backups for Stock GPLM.

The module never changes a source file.  Archives are first written beside a
temporary staging tree and are published with their manifest only after the
7-Zip process succeeds.
"""
from __future__ import annotations

import bisect
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any, Callable, Iterable, Mapping, Sequence


ARCHIVE_PREFIX = "stock-gplm-"
DATE_PATTERN = __import__("re").compile(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)")
COMPRESSION_ESTIMATE_RATIO = 0.50
UPLOAD_LEDGER_NAME = "upload-ledger.json"
REMOTE_DIRECTORY = "StockGPLM-backup"


@dataclass(frozen=True)
class BackupFile:
    source: Path
    relative_path: str
    session: str
    size: int


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _session_for(path: Path, mtime: float, sessions: Sequence[str]) -> str | None:
    matches = DATE_PATTERN.findall(path.as_posix())
    candidate = matches[-1] if matches else datetime.fromtimestamp(mtime, timezone.utc).date().isoformat()
    index = bisect.bisect_right(sessions, candidate) - 1
    return sessions[index] if index >= 0 else None


def scope_roots(settings: Any) -> tuple[tuple[str, Path], ...]:
    """The S57 scope: provider data plus the app-owned data named by SPECS."""
    roots: list[tuple[str, Path]] = []
    roots.extend((f"raw/minute/{index}", Path(root)) for index, root in enumerate(settings.minute_roots))
    roots.append(("raw/daily", Path(settings.daily_root)))
    roots.append(("raw/provider", Path(settings.real_raw_tree)))
    roots.extend((
        ("app/events", Path(settings.events_dir)),
        ("app/strategies", Path(settings.strategies_dir)),
        ("app/reports", Path(settings.reports_dir)),
    ))
    return tuple(roots)


def walk_scope(settings: Any, trading_sessions: Sequence[str]) -> list[BackupFile]:
    """Return regular, non-symlink files, de-duplicated across overlapping roots."""
    sessions = sorted(set(trading_sessions))
    if not sessions:
        raise ValueError("the NSE trading calendar has no sessions")
    found: list[BackupFile] = []
    seen: set[Path] = set()
    for label, root in scope_roots(settings):
        if not root.is_dir():
            continue
        resolved_root = root.resolve()
        for source in sorted(root.rglob("*")):
            if source.is_symlink() or not source.is_file():
                continue
            resolved = source.resolve()
            if not resolved.is_relative_to(resolved_root) or resolved in seen:
                continue
            seen.add(resolved)
            stat = source.stat()
            session = _session_for(source.relative_to(root), stat.st_mtime, sessions)
            if session is not None:
                relative = (Path(label) / source.relative_to(root)).as_posix()
                found.append(BackupFile(source, relative, session, stat.st_size))
    db_path = Path(settings.db_path)
    if db_path.is_file() and not db_path.is_symlink() and db_path.resolve() not in seen:
        stat = db_path.stat()
        session = _session_for(db_path.name, stat.st_mtime, sessions)
        if session is not None:
            found.append(BackupFile(db_path, f"app/event-log/{db_path.name}", session, stat.st_size))
    return sorted(found, key=lambda item: (item.session, item.relative_path))


def dry_run_report(files: Iterable[BackupFile], sessions: Sequence[str] | None = None) -> dict[str, Any]:
    selected = set(sessions) if sessions is not None else None
    by_day: dict[str, dict[str, int]] = {}
    for item in files:
        if selected is not None and item.session not in selected:
            continue
        row = by_day.setdefault(item.session, {"file_count": 0, "bytes": 0})
        row["file_count"] += 1
        row["bytes"] += item.size
    total_bytes = sum(row["bytes"] for row in by_day.values())
    total_files = sum(row["file_count"] for row in by_day.values())
    return {
        "dry_run": True,
        "file_count": total_files,
        "bytes": total_bytes,
        "estimated_compressed_bytes": int(total_bytes * COMPRESSION_ESTIMATE_RATIO),
        "days": {day: by_day[day] for day in sorted(by_day)},
    }


def find_7zip() -> Path:
    candidates = [shutil.which("7z"), shutil.which("7zz"), shutil.which("7za")]
    for variable in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(variable)
        if base:
            candidates.append(str(Path(base) / "7-Zip" / "7z.exe"))
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    raise RuntimeError("7-Zip was not found; install 7-Zip before running gplm backup")


def find_rclone() -> tuple[str, ...]:
    """Find rclone without invoking its interactive configuration UI."""
    candidates = [shutil.which("rclone")]
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(variable)
        if not base:
            continue
        candidates.extend((
            str(Path(base) / "rclone" / "rclone.exe"),
            str(Path(base) / "Microsoft" / "WinGet" / "Links" / "rclone.exe"),
        ))
    chocolatey = os.environ.get("ChocolateyInstall")
    if chocolatey:
        candidates.append(str(Path(chocolatey) / "bin" / "rclone.exe"))
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return (str(Path(candidate)),)
    raise RuntimeError("rclone was not found; install rclone before running gplm backup --upload")


class _CREDENTIAL_ATTRIBUTEW(ctypes.Structure):
    _fields_ = [("Keyword", wintypes.LPWSTR), ("Flags", wintypes.DWORD),
                ("ValueSize", wintypes.DWORD), ("Value", ctypes.POINTER(ctypes.c_ubyte))]


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.POINTER(_CREDENTIAL_ATTRIBUTEW)), ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


def read_windows_credential(target: str = "stock-gplm-backup") -> str | None:
    """Read a Generic Credential blob using only the Windows stdlib/ctypes surface."""
    if os.name != "nt":
        return None
    credential = ctypes.POINTER(_CREDENTIALW)()
    advapi = ctypes.WinDLL("Advapi32.dll")
    advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                 ctypes.POINTER(ctypes.POINTER(_CREDENTIALW))]
    advapi.CredReadW.restype = wintypes.BOOL
    advapi.CredFree.argtypes = [ctypes.c_void_p]
    if not advapi.CredReadW(target, 1, 0, ctypes.byref(credential)):  # CRED_TYPE_GENERIC
        return None
    try:
        item = credential.contents
        blob = ctypes.string_at(item.CredentialBlob, item.CredentialBlobSize)
        try:
            return blob.decode("utf-16-le")
        except UnicodeDecodeError:
            return blob.decode("utf-8")
    finally:
        advapi.CredFree(credential)


def backup_password(
    environ: Mapping[str, str] | None = None,
    credential_reader: Callable[[str], str | None] = read_windows_credential,
) -> str:
    env = os.environ if environ is None else environ
    password = env.get("GPLM_BACKUP_PASSWORD") or credential_reader("stock-gplm-backup")
    if not password:
        raise RuntimeError(
            "backup password is missing; set GPLM_BACKUP_PASSWORD or Windows Credential Manager target "
            "'stock-gplm-backup'"
        )
    return password


def archive_command(executable: Path, archive: Path, password: str) -> list[str]:
    return [str(executable), "a", "-t7z", "-mhe=on", "-mem=AES256", f"-p{password}", str(archive), "."]


def extract_command(executable: Path, archive: Path, destination: Path, password: str) -> list[str]:
    return [str(executable), "x", "-y", f"-p{password}", f"-o{destination}", str(archive)]


def redacted_command(args: Sequence[str], password: str) -> str:
    return " ".join(str(arg).replace(password, "<redacted>") for arg in args)


def _run_7zip(args: Sequence[str], password: str, cwd: Path | None = None) -> None:
    result = subprocess.run(list(args), cwd=cwd, capture_output=True, text=True, check=False)
    # Some 7-Zip releases reject the explicit encryption-method selector for
    # the native 7z format.  Password-protected 7z archives still use AES-256;
    # retry without only that redundant selector for those releases.
    combined = (result.stderr or "") + (result.stdout or "")
    if result.returncode and "-mem=AES256" in args and "parameter is incorrect" in combined.lower():
        result = subprocess.run([arg for arg in args if arg != "-mem=AES256"], cwd=cwd,
                                capture_output=True, text=True, check=False)
    if result.returncode:
        detail = (result.stderr or result.stdout or "7-Zip failed").replace(password, "<redacted>")[-2000:]
        raise RuntimeError(f"7-Zip failed ({result.returncode}): {detail}")


def create_manifest(archive: Path, files: Sequence[BackupFile]) -> dict[str, Any]:
    entries = []
    for item in files:
        stat = item.source.stat()
        entries.append({
            "path": item.relative_path,
            "size": stat.st_size,
            "sha256": _sha256(item.source),
            "mtime": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
        })
    return {
        "schema": "stock-gplm.backup-manifest.v1",
        "archive": archive.name,
        "archive_sha256": _sha256(archive),
        "files": entries,
    }


def _safe_manifest_entries(manifest: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    entries = manifest.get("files")
    if not isinstance(entries, list):
        raise ValueError("invalid backup manifest: files must be a list")
    for entry in entries:
        path = Path(str(entry.get("path", "")))
        if not str(path) or path.is_absolute() or ".." in path.parts:
            raise ValueError("invalid backup manifest path")
    return entries


def verify_tree(root: Path, manifest: Mapping[str, Any]) -> dict[str, Any]:
    entries = _safe_manifest_entries(manifest)
    expected = {str(entry["path"]): entry for entry in entries}
    actual = {
        path.relative_to(root).as_posix(): path
        for path in root.rglob("*") if path.is_file() and not path.is_symlink()
    }
    errors: list[str] = []
    for relative in sorted(set(expected) - set(actual)):
        errors.append(f"missing: {relative}")
    for relative in sorted(set(actual) - set(expected)):
        errors.append(f"unexpected: {relative}")
    for relative in sorted(set(expected) & set(actual)):
        entry, path = expected[relative], actual[relative]
        if path.stat().st_size != int(entry["size"]):
            errors.append(f"size mismatch: {relative}")
        elif _sha256(path) != entry["sha256"]:
            errors.append(f"sha256 mismatch: {relative}")
    return {"ok": not errors, "file_count": len(expected), "errors": errors}


def manifest_path(archive: Path) -> Path:
    return archive.with_name(archive.name + ".manifest.json")


def verify_archive(
    archive: Path,
    password: str,
    *,
    seven_zip: Path | None = None,
    runner: Callable[[Sequence[str], str, Path | None], None] = _run_7zip,
) -> dict[str, Any]:
    sidecar = manifest_path(archive)
    if not archive.is_file() or not sidecar.is_file():
        return {"ok": False, "file_count": 0, "errors": ["archive or manifest is missing"]}
    try:
        manifest = json.loads(sidecar.read_text(encoding="utf-8"))
        if manifest.get("archive") != archive.name or _sha256(archive) != manifest.get("archive_sha256"):
            return {"ok": False, "file_count": 0, "errors": ["archive sha256 mismatch"]}
        executable = seven_zip or find_7zip()
        with tempfile.TemporaryDirectory(prefix="gplm-backup-verify-") as temporary:
            destination = Path(temporary)
            runner(extract_command(executable, archive, destination, password), password, None)
            return verify_tree(destination, manifest)
    except (OSError, ValueError, json.JSONDecodeError, RuntimeError) as exc:
        return {"ok": False, "file_count": 0, "errors": [str(exc).replace(password, "<redacted>")]}


def create_day_archive(
    day: str,
    files: Sequence[BackupFile],
    output_dir: Path,
    password: str,
    *,
    seven_zip: Path | None = None,
    runner: Callable[[Sequence[str], str, Path | None], None] = _run_7zip,
) -> Path:
    executable = seven_zip or find_7zip()
    output_dir.mkdir(parents=True, exist_ok=True)
    archive = output_dir / f"{ARCHIVE_PREFIX}{day}.7z"
    with tempfile.TemporaryDirectory(prefix=f"gplm-backup-{day}-") as temporary:
        staging = Path(temporary)
        for item in files:
            destination = staging / item.relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item.source, destination)
        partial = archive.with_name(archive.name + ".partial")
        partial.unlink(missing_ok=True)
        runner(archive_command(executable, partial, password), password, staging)
        partial.replace(archive)
    manifest = create_manifest(archive, files)
    sidecar = manifest_path(archive)
    temporary_sidecar = sidecar.with_name(sidecar.name + ".partial")
    temporary_sidecar.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    temporary_sidecar.replace(sidecar)
    return archive


def run_backup(
    files: Sequence[BackupFile], sessions: Sequence[str], output_dir: Path, password: str,
    *, seven_zip: Path | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {"created": [], "skipped": [], "empty": []}
    for day in sessions:
        archive = output_dir / f"{ARCHIVE_PREFIX}{day}.7z"
        if archive.exists() and verify_archive(archive, password, seven_zip=seven_zip)["ok"]:
            result["skipped"].append(day)
            continue
        day_files = [item for item in files if item.session == day]
        if not day_files:
            result["empty"].append(day)
            continue
        create_day_archive(day, day_files, output_dir, password, seven_zip=seven_zip)
        result["created"].append(day)
    return result


def restore_archive(
    archive: Path, destination: Path, password: str, *, force: bool = False, seven_zip: Path | None = None,
) -> dict[str, Any]:
    if destination.exists() and any(destination.iterdir()) and not force:
        raise FileExistsError("restore destination is not empty; choose another folder or use --force")
    verification = verify_archive(archive, password, seven_zip=seven_zip)
    if not verification["ok"]:
        raise ValueError("archive verification failed: " + "; ".join(verification["errors"]))
    destination.mkdir(parents=True, exist_ok=True)
    executable = seven_zip or find_7zip()
    _run_7zip(extract_command(executable, archive, destination, password), password)
    return verification


def selected_sessions(all_sessions: Sequence[str], day: str | None, start: str | None, end: str | None) -> list[str]:
    if day:
        if day not in all_sessions:
            raise ValueError(f"{day} is not an NSE trading session in the calendar")
        return [day]
    return [session for session in all_sessions if (start is None or session >= start) and (end is None or session <= end)]


def upload_ledger_path(output_dir: Path) -> Path:
    return Path(output_dir) / UPLOAD_LEDGER_NAME


def load_upload_ledger(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"schema": "stock-gplm.upload-ledger.v1", "archives": []}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not isinstance(value.get("archives"), list):
        raise ValueError("invalid backup upload ledger")
    return value


def _write_upload_ledger(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".partial")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8", newline="\n")
    temporary.replace(path)


def local_archive_identity(archive: Path) -> dict[str, Any] | None:
    """Return immutable archive identity when its S57 manifest still matches."""
    sidecar = manifest_path(archive)
    try:
        manifest = json.loads(sidecar.read_text(encoding="utf-8"))
        size = archive.stat().st_size
        digest = _sha256(archive)
    except (OSError, json.JSONDecodeError):
        return None
    if manifest.get("archive") != archive.name or manifest.get("archive_sha256") != digest:
        return None
    return {
        "name": archive.name,
        "sha256": digest,
        "size": size,
        "manifest_name": sidecar.name,
        "manifest_size": sidecar.stat().st_size,
    }


def _rclone_prefix(rclone: Sequence[str] | Path | str | None) -> tuple[str, ...]:
    if rclone is None:
        return find_rclone()
    if isinstance(rclone, (str, Path)):
        return (str(rclone),)
    if not rclone:
        raise ValueError("rclone command is empty")
    return tuple(str(part) for part in rclone)


def _remote_name(remote: str) -> str:
    value = remote.strip()
    if not value or ":" in value or any(char.isspace() for char in value):
        raise ValueError("backup rclone remote must be a configured remote name, for example gdrive")
    return value


def _run_rclone(prefix: Sequence[str], arguments: Sequence[str]) -> subprocess.CompletedProcess[str]:
    result = subprocess.run([*prefix, *arguments], capture_output=True, text=True, check=False)
    if result.returncode:
        # rclone output can contain provider details.  Do not echo it into service logs.
        raise RuntimeError(f"rclone command failed with exit code {result.returncode}")
    return result


def _verified_archive_identities(
    output_dir: Path,
    password: str,
    *,
    seven_zip: Path | None = None,
) -> list[dict[str, Any]]:
    identities: list[dict[str, Any]] = []
    for archive in sorted(Path(output_dir).glob(f"{ARCHIVE_PREFIX}*.7z")):
        identity = local_archive_identity(archive)
        if identity is None:
            continue
        if verify_archive(archive, password, seven_zip=seven_zip).get("ok"):
            identities.append({**identity, "path": archive})
    return identities


def upload_archives(
    output_dir: Path,
    password: str,
    *,
    remote: str = "gdrive",
    rclone: Sequence[str] | Path | str | None = None,
    seven_zip: Path | None = None,
    now: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Incrementally upload verified archives and their manifests."""
    prefix = _rclone_prefix(rclone)
    remote_name = _remote_name(remote)
    destination = f"{remote_name}:{REMOTE_DIRECTORY}"
    ledger_path = upload_ledger_path(output_dir)
    ledger = load_upload_ledger(ledger_path)
    by_name = {str(row.get("name")): row for row in ledger["archives"] if isinstance(row, dict)}
    uploaded: list[str] = []
    skipped: list[str] = []
    for identity in _verified_archive_identities(Path(output_dir), password, seven_zip=seven_zip):
        old = by_name.get(identity["name"])
        if old and old.get("sha256") == identity["sha256"] and int(old.get("size", -1)) == identity["size"]:
            skipped.append(identity["name"])
            continue
        archive = identity.pop("path")
        options = ["--drive-stop-on-upload-limit", "--checksum"]
        _run_rclone(prefix, ["copy", str(archive), destination, *options])
        _run_rclone(prefix, ["copy", str(manifest_path(archive)), destination, *options])
        row = {
            "name": identity["name"],
            "sha256": identity["sha256"],
            "size": identity["size"],
            "uploaded_at": (now or (lambda: datetime.now(timezone.utc)))().isoformat(),
        }
        by_name[identity["name"]] = row
        uploaded.append(identity["name"])
        ledger["archives"] = [by_name[name] for name in sorted(by_name)]
        _write_upload_ledger(ledger_path, ledger)
    return {"uploaded": uploaded, "skipped": skipped, "ledger": str(ledger_path)}


def check_remote(
    output_dir: Path,
    password: str,
    *,
    remote: str = "gdrive",
    rclone: Sequence[str] | Path | str | None = None,
    seven_zip: Path | None = None,
    now: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Check Drive capacity and confirm uploaded ledger objects by name and size."""
    prefix = _rclone_prefix(rclone)
    remote_name = _remote_name(remote)
    try:
        about = json.loads(_run_rclone(prefix, ["about", f"{remote_name}:", "--json"]).stdout)
        listing = json.loads(_run_rclone(
            prefix, ["lsjson", f"{remote_name}:{REMOTE_DIRECTORY}", "--files-only"]
        ).stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("rclone returned invalid JSON") from exc
    if not isinstance(about, dict) or not isinstance(listing, list):
        raise RuntimeError("rclone returned an invalid remote report")
    free = int(about.get("free", about.get("Free", 0)))
    ledger_path = upload_ledger_path(output_dir)
    ledger = load_upload_ledger(ledger_path)
    ledger_rows = {
        str(row.get("name")): row for row in ledger["archives"] if isinstance(row, dict)
    }
    eligible = _verified_archive_identities(Path(output_dir), password, seven_zip=seven_zip)
    outstanding = 0
    for identity in eligible:
        row = ledger_rows.get(identity["name"])
        if not row or row.get("sha256") != identity["sha256"] or int(row.get("size", -1)) != identity["size"]:
            outstanding += int(identity["size"]) + int(identity["manifest_size"])
    remote_files = {
        str(item.get("Name", item.get("Path", ""))): int(item.get("Size", -1))
        for item in listing if isinstance(item, dict)
    }
    errors: list[str] = []
    confirmed_at = (now or (lambda: datetime.now(timezone.utc)))().isoformat()
    local_by_name = {identity["name"]: identity for identity in eligible}
    for name, row in ledger_rows.items():
        identity = local_by_name.get(name)
        expected_size = int(row.get("size", -1))
        if remote_files.get(name) != expected_size:
            errors.append(f"remote archive missing or wrong size: {name}")
            row.pop("remote_confirmed_at", None)
            continue
        manifest_name = identity["manifest_name"] if identity else name + ".manifest.json"
        if identity and remote_files.get(manifest_name) != int(identity["manifest_size"]):
            errors.append(f"remote manifest missing or wrong size: {manifest_name}")
            row.pop("remote_confirmed_at", None)
            continue
        row["remote_confirmed_at"] = confirmed_at
    enough_space = free >= outstanding
    if not enough_space:
        errors.append(f"remote free space {free} bytes is less than {outstanding} bytes still to upload")
    ledger["archives"] = [ledger_rows[name] for name in sorted(ledger_rows)]
    _write_upload_ledger(ledger_path, ledger)
    return {
        "ok": enough_space and not errors,
        "free_bytes": free,
        "still_to_upload_bytes": outstanding,
        "confirmed": sorted(name for name, row in ledger_rows.items() if row.get("remote_confirmed_at")),
        "errors": errors,
    }


"""Hashed, revocable device tokens for the local Stock GPLM API."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
from typing import Any


_ITERATIONS = 600_000
_PAIRING_TTL = timedelta(minutes=10)
_PAIRING_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_DEFAULT_USERNAME = "gurunath"
_DEFAULT_PASSWORD = "gurunath@123"
_ROLES = {"owner", "viewer"}


class TokenStore:
    """A small JSON token registry; clear tokens are returned once and never saved."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def create(self, name: str, *, role: str = "owner") -> tuple[str, dict[str, Any]]:
        if not name.strip():
            raise ValueError("token name is required")
        normalized_role = _role(role, default="owner")
        document = self._load()
        token, record = self._create_record(document, name.strip(), role=normalized_role)
        self._save(document)
        return token, {
            key: record[key]
            for key in ("id", "name", "role", "created", "last_used", "revoked")
        }

    def create_pairing_code(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Create a ten-minute, single-use code without persisting its clear value."""

        current = _utc(now)
        code = "".join(secrets.choice(_PAIRING_ALPHABET) for _ in range(8))
        salt = secrets.token_bytes(16)
        record = {
            "id": secrets.token_hex(8),
            "salt": salt.hex(),
            "hash": _pairing_hash(code, salt),
            "created": _iso(current),
            "expires": _iso(current + _PAIRING_TTL),
            "used": False,
        }
        document = self._load()
        document["pairing_codes"] = [
            item for item in document["pairing_codes"]
            if not bool(item.get("used")) and _record_expiry(item) > current
        ]
        document["pairing_codes"].append(record)
        self._save(document)
        return {"code": code, "created": record["created"], "expires": record["expires"]}

    def exchange_pairing_code(
        self,
        code: str,
        device_name: str,
        *,
        now: datetime | None = None,
    ) -> tuple[str, dict[str, Any]] | None:
        """Consume a valid pairing code and return a newly-created token exactly once."""

        if not code.strip() or not device_name.strip():
            return None
        current = _utc(now)
        document = self._load()
        matched: dict[str, Any] | None = None
        for record in document["pairing_codes"]:
            try:
                salt = bytes.fromhex(str(record["salt"]))
                valid = hmac.compare_digest(str(record["hash"]), _pairing_hash(code.strip(), salt))
                valid = valid and not bool(record.get("used")) and current < _record_expiry(record)
            except (KeyError, TypeError, ValueError):
                valid = False
            if valid:
                matched = record
        if matched is None:
            return None
        matched["used"] = True
        matched["used_at"] = _iso(current)
        token, token_record = self._create_record(document, device_name.strip(), now=current)
        self._save(document)
        public = {
            key: token_record[key]
            for key in ("id", "name", "role", "created", "last_used", "revoked")
        }
        public["last_seen"] = public["last_used"]
        return token, public

    def devices(self) -> list[dict[str, Any]]:
        """List public device metadata; hashes and salts never leave the store."""

        rows = []
        for record in self._load()["tokens"]:
            row = {
                key: record.get(key)
                for key in ("id", "name", "created", "last_used", "revoked")
            }
            row["role"] = _role(record.get("role"), default="owner")
            row["last_seen"] = row["last_used"]
            rows.append(row)
        return rows

    def revoke(self, token_id: str) -> bool:
        document = self._load()
        changed = False
        for record in document["tokens"]:
            if str(record.get("id")) == token_id and not record.get("revoked", False):
                record["revoked"] = True
                changed = True
        if changed:
            self._save(document)
        return changed

    def verify(self, token: str) -> bool:
        return self.verify_identity(token) is not None

    def verify_identity(self, token: str) -> str | None:
        """Return the authenticated device id, or ``None`` for an invalid token."""

        token_id, separator, secret = token.partition(".")
        if not separator or not token_id or not secret:
            return None
        document = self._load()
        matched: dict[str, Any] | None = None
        # Hash every record with the presented secret so lookup timing does not
        # reveal which token id exists. compare_digest performs the final check.
        for record in document["tokens"]:
            try:
                salt = bytes.fromhex(str(record["salt"]))
                expected = bytes.fromhex(str(record["hash"]))
                actual = hashlib.pbkdf2_hmac(
                    "sha256", secret.encode("utf-8"), salt, int(record.get("iterations", _ITERATIONS))
                )
                same = hmac.compare_digest(str(record.get("id", "")), token_id)
                same = hmac.compare_digest(actual, expected) and same
            except (KeyError, TypeError, ValueError):
                same = False
            if same:
                matched = record
        if matched is None or bool(matched.get("revoked", False)):
            return None
        matched["last_used"] = _now()
        self._save(document)
        return str(matched["id"])

    def role_for_identity(self, token_id: str) -> str:
        """Resolve a device role; legacy token records remain owners."""

        for record in self._load()["tokens"]:
            if hmac.compare_digest(str(record.get("id", "")), str(token_id)):
                return _role(record.get("role"), default="owner")
        return "owner"

    def _load(self) -> dict[str, Any]:
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"version": 2, "tokens": [], "pairing_codes": []}
        if not isinstance(document, dict) or not isinstance(document.get("tokens"), list):
            raise ValueError(f"invalid token store: {self.path}")
        document.setdefault("pairing_codes", [])
        if not isinstance(document["pairing_codes"], list):
            raise ValueError(f"invalid pairing-code store: {self.path}")
        return document

    def _create_record(
        self,
        document: dict[str, Any],
        name: str,
        *,
        now: datetime | None = None,
        role: str = "owner",
    ) -> tuple[str, dict[str, Any]]:
        token_id = secrets.token_hex(8)
        secret = secrets.token_urlsafe(32)
        token = f"{token_id}.{secret}"
        salt = secrets.token_bytes(16)
        record = {
            "id": token_id,
            "name": name,
            "role": _role(role, default="owner"),
            "created": _iso(_utc(now)),
            "last_used": None,
            "revoked": False,
            "salt": salt.hex(),
            "hash": _derive(secret, salt).hex(),
            "iterations": _ITERATIONS,
        }
        document["tokens"].append(record)
        return token, record

    def _save(self, document: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        temporary.write_text(
            json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, self.path)


def create_token(path: str | Path, name: str) -> tuple[str, dict[str, Any]]:
    """CLI-callable token creation seam for S29's ``gplm token`` command."""

    return TokenStore(path).create(name)


def revoke_token(path: str | Path, token_id: str) -> bool:
    """CLI-callable token revocation seam for S29."""

    return TokenStore(path).revoke(token_id)


def ensure_users_file(path: str | Path) -> None:
    """Create the web-user registry with the owner's default account once."""

    target = Path(path)
    if not target.exists():
        set_password(target, _DEFAULT_USERNAME, _DEFAULT_PASSWORD, role="owner")


def set_password(
    path: str | Path,
    username: str,
    password: str,
    *,
    role: str | None = None,
) -> None:
    """Create or replace one case-insensitive web login and its role."""

    target = Path(path)
    normalized = username.strip().casefold()
    if not normalized:
        raise ValueError("username is required")
    if not password:
        raise ValueError("password is required")
    document = _load_users(target)
    existing = next(
        (
            item for item in document["users"]
            if str(item.get("username", "")).strip().casefold() == normalized
        ),
        None,
    )
    normalized_role = _role(
        role if role is not None else (existing or {}).get("role"),
        default="owner" if existing is not None else "viewer",
    )
    salt = secrets.token_bytes(16)
    record = {
        "username": normalized,
        "role": normalized_role,
        "salt": salt.hex(),
        "hash": _derive(password, salt).hex(),
        "iterations": _ITERATIONS,
    }
    users = [
        item for item in document["users"]
        if str(item.get("username", "")).strip().casefold() != normalized
    ]
    users.append(record)
    document["users"] = users
    _save_users(target, document)


def verify_password(path: str | Path, username: str, password: str) -> bool:
    """Verify a web login while performing a password hash for unknown users too."""

    ensure_users_file(path)
    normalized = username.strip().casefold()
    matched = False
    performed_hash = False
    for record in _load_users(Path(path))["users"]:
        try:
            salt = bytes.fromhex(str(record["salt"]))
            expected = bytes.fromhex(str(record["hash"]))
            iterations = int(record.get("iterations", _ITERATIONS))
            actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
            same_user = hmac.compare_digest(
                str(record.get("username", "")).strip().casefold(), normalized
            )
            matched = (hmac.compare_digest(actual, expected) and same_user) or matched
            performed_hash = True
        except (KeyError, TypeError, ValueError):
            continue
    if not performed_hash:
        dummy = _derive(password, b"stock-gplm-login")
        hmac.compare_digest(dummy, bytes(len(dummy)))
    return matched


def user_role(path: str | Path, username: str) -> str | None:
    """Return a web user's role; missing legacy roles migrate as owner."""

    ensure_users_file(path)
    normalized = username.strip().casefold()
    for record in _load_users(Path(path))["users"]:
        if hmac.compare_digest(
            str(record.get("username", "")).strip().casefold(), normalized
        ):
            return _role(record.get("role"), default="owner")
    return None


def _load_users(path: Path) -> dict[str, Any]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "users": []}
    if (
        not isinstance(document, dict)
        or document.get("version") != 1
        or not isinstance(document.get("users"), list)
    ):
        raise ValueError(f"invalid web user store: {path}")
    return document


def _save_users(path: Path, document: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _derive(secret: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", secret.encode("utf-8"), salt, _ITERATIONS)


def _now() -> str:
    return _iso(datetime.now(timezone.utc))


def _utc(value: datetime | None) -> datetime:
    value = value or datetime.now(timezone.utc)
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return _utc(value).isoformat(timespec="seconds")


def _record_expiry(record: dict[str, Any]) -> datetime:
    value = datetime.fromisoformat(str(record["expires"]).replace("Z", "+00:00"))
    return _utc(value)


def _pairing_hash(code: str, salt: bytes) -> str:
    return hashlib.sha256(salt + code.strip().encode("utf-8")).hexdigest()


def _role(value: Any, *, default: str) -> str:
    normalized = str(value or default).strip().casefold()
    if normalized not in _ROLES:
        raise ValueError(f"role must be one of: {', '.join(sorted(_ROLES))}")
    return normalized


def main(argv: list[str] | None = None) -> int:
    """Manage web users without exposing clear passwords in the registry."""

    import argparse

    parser = argparse.ArgumentParser(prog="python -m stock_gplm.app.api.auth")
    subparsers = parser.add_subparsers(dest="command", required=True)
    set_user = subparsers.add_parser("set-user", help="create or update a web user")
    set_user.add_argument("username")
    set_user.add_argument("password")
    set_user.add_argument("--role", choices=sorted(_ROLES), default="viewer")
    set_user.add_argument(
        "--users-file",
        type=Path,
        default=None,
    )
    args = parser.parse_args(argv)
    if args.users_file is None:
        configured = os.environ.get("GPLM_WEB_USERS_FILE")
        if configured:
            args.users_file = Path(configured)
        else:
            from ..receiver import control_home

            args.users_file = control_home() / "web-users.json"
    set_password(args.users_file, args.username, args.password, role=args.role)
    print(f"updated {args.username.strip().casefold()} as {args.role} in {args.users_file}")
    return 0


__all__ = [
    "TokenStore",
    "create_token",
    "ensure_users_file",
    "revoke_token",
    "set_password",
    "user_role",
    "verify_password",
]


if __name__ == "__main__":
    raise SystemExit(main())

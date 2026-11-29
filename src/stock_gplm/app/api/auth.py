"""Hashed, revocable device tokens for the local Stock GPLM API."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
from typing import Any


_ITERATIONS = 600_000


class TokenStore:
    """A small JSON token registry; clear tokens are returned once and never saved."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def create(self, name: str) -> tuple[str, dict[str, Any]]:
        if not name.strip():
            raise ValueError("token name is required")
        token_id = secrets.token_hex(8)
        secret = secrets.token_urlsafe(32)
        token = f"{token_id}.{secret}"
        salt = secrets.token_bytes(16)
        record = {
            "id": token_id,
            "name": name.strip(),
            "created": _now(),
            "last_used": None,
            "revoked": False,
            "salt": salt.hex(),
            "hash": _derive(secret, salt).hex(),
            "iterations": _ITERATIONS,
        }
        document = self._load()
        document["tokens"].append(record)
        self._save(document)
        return token, {key: record[key] for key in ("id", "name", "created", "last_used", "revoked")}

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

    def _load(self) -> dict[str, Any]:
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"version": 1, "tokens": []}
        if not isinstance(document, dict) or not isinstance(document.get("tokens"), list):
            raise ValueError(f"invalid token store: {self.path}")
        return document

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


def _derive(secret: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", secret.encode("utf-8"), salt, _ITERATIONS)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


__all__ = ["TokenStore", "create_token", "revoke_token"]

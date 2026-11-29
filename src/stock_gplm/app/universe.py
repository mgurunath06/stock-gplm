"""Local, audited live-universe configuration.

The NSE constituent files are refreshed separately by the owner.  This module
never uses the network and never changes the deployed Oracle watchlist.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import TextIO

from . import universe_build


class UniverseError(RuntimeError):
    """Raised when a safe live universe cannot be produced."""


@dataclass(frozen=True)
class UniverseSource:
    path: str
    date: str
    saved_copy: bool


@dataclass(frozen=True)
class UniversePreview:
    preview_id: str
    resulting: tuple[str, ...]
    added: tuple[str, ...]
    removed: tuple[str, ...]
    unknown: tuple[str, ...]
    effective_from: str
    source: UniverseSource


def _symbols(values: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(str(value).strip().upper() for value in values if str(value).strip()))


def _source_date(path: Path) -> str:
    match = re.search(r"(20\d{2}-\d{2}-\d{2})", str(path))
    if match:
        return match.group(1)
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).date().isoformat()


def _default_home() -> Path:
    configured = os.environ.get("STOCK_GPLM_APP_HOME")
    return Path(configured) if configured else Path.home() / ".stock-gplm"


class LiveUniverse:
    """Nifty 200 plus audited, next-session per-stock overrides."""

    def __init__(
        self,
        app_home: str | Path | None = None,
        *,
        constituents: str | Path | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.app_home = Path(app_home) if app_home is not None else _default_home()
        self._constituents = Path(constituents) if constituents is not None else universe_build.CONSTITUENTS
        self._now = now or (lambda: datetime.now().astimezone())
        self._folder = self.app_home / "universe"
        self._config = self._folder / "overrides.json"
        self._previews = self._folder / "previews"
        self._audit = self._folder / "audit.jsonl"

    def _saved_csvs(self) -> list[Path]:
        source_home = self._folder / "sources"
        if not source_home.exists():
            return []
        candidates = list(source_home.rglob("ind_nifty200list.csv"))
        candidates.extend(source_home.glob("ind_nifty200list*.csv"))
        return sorted(set(candidates), key=lambda path: (_source_date(path), path.stat().st_mtime), reverse=True)

    def _members_from(self, folder: Path) -> tuple[dict[str, list[str]], dict[str, tuple[str, str]]]:
        # index_members is the single parser for both the normal and saved copy.
        original = universe_build.CONSTITUENTS
        universe_build.CONSTITUENTS = folder
        try:
            return universe_build.index_members()
        finally:
            universe_build.CONSTITUENTS = original

    def _base(self) -> tuple[list[str], dict[str, list[str]], set[str], UniverseSource]:
        primary = self._constituents / "ind_nifty200list.csv"
        saved = False
        if primary.is_file():
            selected = primary
        else:
            copies = self._saved_csvs()
            if not copies:
                raise UniverseError(
                    f"Nifty 200 constituent CSV is missing at {primary} and no saved copy exists in "
                    f"{self._folder / 'sources'}; run the separate owner NSE MCP refresh (stock_gplm.m39)"
                )
            selected = copies[0]
            saved = True

        groups, names = self._members_from(selected.parent)
        members = groups.get("Nifty 200")
        if not members:
            raise UniverseError(f"Nifty 200 constituent CSV has no members: {selected}")
        normal_groups = {re.sub(r"[^A-Z0-9]", "", key.upper()): _symbols(value) for key, value in groups.items()}
        source = UniverseSource(str(selected), _source_date(selected), saved)
        return _symbols(members), normal_groups, set(names), source

    def source(self) -> UniverseSource:
        return self._base()[3]

    def _records(self) -> list[dict[str, object]]:
        if not self._config.exists():
            return []
        try:
            payload = json.loads(self._config.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise UniverseError(f"cannot read universe overrides: {self._config}: {exc}") from exc
        records = payload.get("changes", [])
        if not isinstance(records, list):
            raise UniverseError(f"invalid universe overrides: {self._config}")
        return records

    def effective_universe(self, day: date | str) -> list[str]:
        requested = date.fromisoformat(day) if isinstance(day, str) else day
        base, _groups, _known, _source = self._base()
        result = list(base)
        for record in self._records():
            if date.fromisoformat(str(record["effective_from"])) > requested:
                continue
            removes = set(_symbols(record.get("removes", [])))  # type: ignore[arg-type]
            result = [symbol for symbol in result if symbol not in removes]
            for symbol in _symbols(record.get("adds", [])):  # type: ignore[arg-type]
                if symbol not in result:
                    result.append(symbol)
        return result

    def preview(
        self,
        adds: Sequence[str],
        removes: Sequence[str],
        *,
        actor: str,
        reason: str,
    ) -> UniversePreview:
        if not actor.strip() or not reason.strip():
            raise ValueError("actor and reason are required")
        created = self._now()
        effective = created.date() + timedelta(days=1)
        current = self.effective_universe(effective)
        add_list, remove_list = _symbols(adds), _symbols(removes)
        remove_set = set(remove_list)
        resulting = [symbol for symbol in current if symbol not in remove_set]
        for symbol in add_list:
            if symbol not in resulting:
                resulting.append(symbol)
        actual_added = [symbol for symbol in resulting if symbol not in current]
        actual_removed = [symbol for symbol in current if symbol not in resulting]
        _base, _groups, known, source = self._base()
        unknown = [symbol for symbol in add_list if symbol not in known]
        preview_id = uuid.uuid4().hex
        payload = {
            "preview_id": preview_id,
            "created_at": created.isoformat(),
            "effective_from": effective.isoformat(),
            "actor": actor.strip(),
            "reason": reason.strip(),
            "adds": actual_added,
            "removes": actual_removed,
            "resulting": resulting,
            "unknown": unknown,
            "base_revision": len(self._records()),
            "source": asdict(source),
        }
        self._previews.mkdir(parents=True, exist_ok=True)
        (self._previews / f"{preview_id}.json").write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        return UniversePreview(
            preview_id,
            tuple(resulting),
            tuple(actual_added),
            tuple(actual_removed),
            tuple(unknown),
            effective.isoformat(),
            source,
        )

    def apply(self, preview_id: str) -> list[str]:
        preview_path = self._previews / f"{preview_id}.json"
        if not preview_path.is_file():
            raise UniverseError(f"unknown universe preview: {preview_id}")
        payload = json.loads(preview_path.read_text(encoding="utf-8"))
        records = self._records()
        if any(record.get("preview_id") == preview_id for record in records):
            return self.effective_universe(str(payload["effective_from"]))
        if payload.get("base_revision") != len(records):
            raise UniverseError("universe preview is stale; create a new preview")
        record = {
            "preview_id": preview_id,
            "applied_at": self._now().isoformat(),
            "effective_from": payload["effective_from"],
            "actor": payload["actor"],
            "reason": payload["reason"],
            "adds": payload["adds"],
            "removes": payload["removes"],
            "unknown": payload["unknown"],
            "source": payload["source"],
        }
        records.append(record)
        self._folder.mkdir(parents=True, exist_ok=True)
        temporary = self._config.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({"version": 1, "changes": records}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        temporary.replace(self._config)
        with self._audit.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        return self.effective_universe(str(payload["effective_from"]))

    def strategy_symbols(
        self, strategy: Mapping[str, object], day: date | str
    ) -> tuple[list[str], list[str]]:
        live = self.effective_universe(day)
        live_set = set(live)
        scope = strategy.get("applicability", strategy.get("scope", strategy))
        scope = scope if isinstance(scope, Mapping) else {}
        requested = _symbols(scope.get("symbols", []))  # type: ignore[arg-type]
        group_names = _symbols(scope.get("groups", []))  # type: ignore[arg-type]
        if not requested and not group_names:
            return live, []
        _base, groups, _known, _source = self._base()
        scoped = set(requested)
        for group in group_names:
            scoped.update(groups.get(re.sub(r"[^A-Z0-9]", "", group), []))
        return [symbol for symbol in live if symbol in scoped], sorted(scoped - live_set)

    def oracle_watchlist_content(self, day: date | str) -> str:
        symbols = self.effective_universe(day)
        return "".join(f"{symbol}\n" for symbol in symbols)

    def write_oracle_watchlist_content(self, output: TextIO, day: date | str) -> None:
        """Write deploy/oracle/live/watchlist.txt-format text to a caller-owned stream."""
        output.write(self.oracle_watchlist_content(day))


__all__ = ["LiveUniverse", "UniverseError", "UniversePreview", "UniverseSource"]

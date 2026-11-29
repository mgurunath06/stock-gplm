"""Declarative, self-expanding strategy library (``stock-gplm.strategy-def.v1``).

Strategies are data, never Python. A library is an ordered list of **roots**:

* the shipped defaults in ``config/strategies/library`` (catalogue translations, AI hypotheses,
  examples) — read-only at run time; and
* the writable root ``<home>/strategy-library`` holding user edits (``user/``), ML and AI
  discoveries (``discovered/``), ``state.json`` (enable/disable overrides) and ``.history/``.

Every ``*.json`` file below a root (dot-directories excluded) is read on every load, so a new or
edited file is picked up by the next run with no code change. A file holds one strategy or a bundle
``{"defaults": {...}, "exit_profiles": {...}, "strategies": [...]}``. When the same ``id`` exists in
several roots, the writable root wins (an editable copy overriding an immutable default);
``restore`` archives the copy and the default becomes effective again.

Versioning: each distinct canonical definition of an ``id`` gets a version number in
``.history/registry.json`` and an immutable snapshot ``.history/<id>/v<N>-<sha12>.json``. Snapshots
are never overwritten or deleted, so failed experiments and superseded definitions stay restorable.

Origins: ``CATALOGUE_ORIGINAL`` (the hash-bound source text, kept in ``original_text``),
``CATALOGUE_DERIVED``, ``ML_DISCOVERED``, ``AI_GENERATED``, ``USER_DEFINED``.
"""
from __future__ import annotations

import copy
import fnmatch
import hashlib
import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import strategy_dsl as dsl
from .db import utc_now

CONTRACT = "stock-gplm.strategy-def.v1"
ORIGINS = ("CATALOGUE_ORIGINAL", "CATALOGUE_DERIVED", "ML_DISCOVERED", "AI_GENERATED", "USER_DEFINED")
TIMEFRAMES = ("1m", "5m", "15m", "30m", "60m", "1d", "1w", "1mo")  # 1mo: owner 2026-11-21 (monthly scans)
INTRADAY = ("1m", "5m", "15m", "30m", "60m")
BLOCK_STATUSES = ("BLOCKED_MISSING_DATA", "BLOCKED_IMPLEMENTATION", "BLOCKED_METHOD", "DEFERRED")
STRATEGY_STATES = ("Draft", "Backtested", "Shadow", "Active", "Paused", "Retired")
TRANSITION_ACTORS = ("owner", "recommender", "drift monitor")
LEGAL_TRANSITIONS = {
    "Draft": frozenset({"Backtested", "Retired"}),
    "Backtested": frozenset({"Shadow", "Retired"}),
    "Shadow": frozenset({"Active", "Paused", "Retired"}),
    "Active": frozenset({"Paused", "Retired"}),
    "Paused": frozenset({"Shadow", "Active", "Retired"}),
    "Retired": frozenset(),
}
MAX_GRID = 64
_KNOWN = {"contract", "id", "version", "origin", "reference_id", "interpretation", "name", "category", "style",
          "description", "direction", "entry", "exit", "params", "applicability", "fidelity", "assumptions",
          "requires", "blocked", "enabled", "provenance", "evidence", "original_text", "parent", "tags", "benchmark",
          "method", "notes"}
_EXIT_KNOWN = {"profile", "max_hold_bars", "stop_atr", "target_atr", "trail_atr", "when", "stop_pct",
               "target_pct", "overnight", "target_ema", "min_rr", "swing_stop", "pullback_stop", "ema_regime",
               "entry_cutoff", "square_off"}
_APPLICABILITY_KNOWN = {"symbols", "timeframes", "regimes", "groups"}
DEFAULT_EXIT = {"max_hold_bars": 10, "stop_atr": None, "target_atr": None, "trail_atr": None, "when": None}
DEFAULT_PROFILE = {"max_hold_bars": 10, "stop_atr": 2.0, "target_atr": 3.0, "trail_atr": None, "when": None}


class StrategyConfigError(ValueError):
    pass


@dataclass(frozen=True)
class TransitionRecord:
    strategy_id: str
    from_state: str
    to_state: str
    version: int
    effective_from_bar: str
    actor: str
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "version": self.version,
            "effective_from_bar": self.effective_from_bar,
            "actor": self.actor,
            "reason": self.reason,
        }


def canonical(doc: Mapping[str, Any]) -> str:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), default=str)


def sha(doc: Any) -> str:
    return hashlib.sha256(canonical(doc).encode()).hexdigest()


@dataclass
class StrategyDef:
    """One effective, validated strategy definition."""

    doc: dict[str, Any]
    path: str
    root: str
    entry_node: tuple | None = None
    exit_node: tuple | None = None
    version: int = 1
    sha256: str = ""
    enabled: bool = True
    needs: dict[str, bool] = field(default_factory=dict)
    state: str = "Draft"

    @property
    def id(self) -> str:
        return self.doc["id"]

    @property
    def origin(self) -> str:
        return self.doc["origin"]

    @property
    def direction(self) -> str:
        return self.doc.get("direction", "long")

    @property
    def blocked(self) -> dict[str, Any] | None:
        return self.doc.get("blocked")

    @property
    def reference_id(self) -> str:
        return self.doc.get("reference_id") or ""

    @property
    def timeframes(self) -> list[str]:
        return list((self.doc.get("applicability") or {}).get("timeframes") or TIMEFRAMES)

    def applies(self, symbol: str, timeframe: str, groups: Mapping[str, Sequence[str]] | None = None) -> bool:
        app = self.doc.get("applicability") or {}
        if timeframe not in self.timeframes:
            return False
        syms = app.get("symbols", "*")
        grp = app.get("groups") or []
        if syms in ("*", None, []) and not grp:
            return True
        base = symbol.upper()
        bare = base[:-3] if base.endswith("-EQ") else base
        names = set()
        if isinstance(syms, list):
            names |= {s.upper() for s in syms}
        for g in grp:
            names |= {s.upper() for s in (groups or {}).get(g, [])}
        return base in names or bare in names or (bare + "-EQ") in names

    def grid(self) -> list[dict[str, Any]]:
        params = self.doc.get("params") or {}
        combos: list[dict[str, Any]] = [{}]
        for name in sorted(params):
            spec = params[name]
            values = spec.get("grid") or [spec["default"]]
            combos = [{**c, name: v} for c in combos for v in values]
        if len(combos) > MAX_GRID:  # deterministic thinning, defaults always kept
            step = len(combos) / MAX_GRID
            keep = [combos[int(i * step)] for i in range(MAX_GRID)]
            d = self.defaults()
            combos = keep if d in keep else [d] + keep[:-1]
        return combos

    def defaults(self) -> dict[str, Any]:
        return {k: v["default"] for k, v in (self.doc.get("params") or {}).items()}

    def fingerprint(self) -> str:
        """Equivalence key used for deduplication (rule + exit + direction + timeframes)."""
        node = dsl.substitute(self.entry_node, self.defaults()) if self.entry_node else None
        raw_exit = self.doc.get("exit")
        ex = dict(raw_exit) if isinstance(raw_exit, dict) else {"profile": raw_exit}
        if self.exit_node is not None:
            ex["when"] = dsl.unparse(dsl.substitute(self.exit_node, self.defaults()))
        return sha({"entry": dsl.unparse(node) if node else None, "exit": ex, "dir": self.direction,
                    "tf": sorted(self.timeframes), "symbols": (self.doc.get("applicability") or {}).get("symbols", "*")})


def _merge_exit(raw: Any, profiles: Mapping[str, Any]) -> dict[str, Any]:
    if raw is None:
        raw = "default"
    if isinstance(raw, str):
        if raw not in profiles and raw != "default":
            raise StrategyConfigError(f"unknown exit profile {raw!r}")
        raw = profiles.get(raw, DEFAULT_PROFILE)
    if isinstance(raw, dict) and "profile" in raw:
        base = profiles.get(raw["profile"])
        if base is None:
            raise StrategyConfigError(f"unknown exit profile {raw['profile']!r}")
        raw = {**base, **{k: v for k, v in raw.items() if k != "profile"}}
    return {**DEFAULT_EXIT, **raw}


def normalize(raw: Mapping[str, Any], defaults: Mapping[str, Any] | None = None,
              profiles: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Apply bundle defaults and exit profiles; return a complete definition (not yet validated)."""
    doc = copy.deepcopy(dict(defaults or {}))
    for k, v in raw.items():
        if k == "applicability" and isinstance(v, dict):
            doc["applicability"] = {**(doc.get("applicability") or {}), **v}
        else:
            doc[k] = copy.deepcopy(v)
    doc.setdefault("contract", CONTRACT)
    doc.setdefault("direction", "long")
    doc.setdefault("params", {})
    doc.setdefault("assumptions", [])
    doc.setdefault("requires", ["OHLCV"])
    doc.setdefault("enabled", True)
    doc.setdefault("applicability", {"symbols": "*", "timeframes": ["1d"]})
    doc["applicability"].setdefault("symbols", "*")
    doc["applicability"].setdefault("regimes", ["ALL"])
    if not doc.get("blocked"):
        doc["exit"] = _merge_exit(doc.get("exit"), profiles or {})
    return doc


def validate(doc: Mapping[str, Any]) -> tuple[tuple | None, tuple | None, dict[str, bool]]:
    """Check one normalised definition. Returns parsed entry/exit ASTs and data needs."""
    for k in ("id", "name", "origin"):
        if not doc.get(k):
            raise StrategyConfigError(f"missing {k}")
    unknown = set(doc) - _KNOWN
    if unknown:
        raise StrategyConfigError(f"unknown field {sorted(unknown)[0]}")
    applicability = doc.get("applicability") or {}
    if not isinstance(applicability, Mapping):
        raise StrategyConfigError("applicability must be an object")
    unknown_applicability = set(applicability) - _APPLICABILITY_KNOWN
    if unknown_applicability:
        raise StrategyConfigError(f"unknown field applicability.{sorted(unknown_applicability)[0]}")
    if doc["origin"] not in ORIGINS:
        raise StrategyConfigError(f"origin must be one of {ORIGINS}")
    if doc.get("direction") not in ("long", "short"):
        raise StrategyConfigError("direction must be long or short")
    tfs = (doc.get("applicability") or {}).get("timeframes") or []
    bad = set(tfs) - set(TIMEFRAMES)
    if bad or not tfs:
        raise StrategyConfigError(f"applicability.timeframes invalid: {sorted(bad) or 'empty'}")
    if doc.get("blocked"):
        b = doc["blocked"]
        if b.get("status") not in BLOCK_STATUSES or not b.get("reason"):
            raise StrategyConfigError(f"blocked needs status in {BLOCK_STATUSES} and a reason")
        return None, None, {}
    params = doc.get("params") or {}
    for name, spec in params.items():
        if not isinstance(spec, dict) or "default" not in spec:
            raise StrategyConfigError(f"param {name} needs a default")
        grid = spec.get("grid") or []
        if not isinstance(grid, list) or len(grid) > 40:
            raise StrategyConfigError(f"param {name} grid must be a list of <= 40 values")
    entry = doc.get("entry")
    if not isinstance(entry, str):
        raise StrategyConfigError("entry must be an expression string")
    try:
        enode = dsl.parse(entry)
        ex = doc.get("exit") or {}
        if not isinstance(ex, Mapping):
            raise StrategyConfigError("exit must be an object")
        unknown_exit = set(ex) - _EXIT_KNOWN
        if unknown_exit:
            raise StrategyConfigError(f"unknown field exit.{sorted(unknown_exit)[0]}")
        xnode = dsl.parse(ex["when"]) if ex.get("when") else None
    except dsl.DSLError as exc:
        raise StrategyConfigError(f"expression error: {exc}") from exc
    _reject_future_bars(enode, "entry", params)
    if xnode is not None:
        _reject_future_bars(xnode, "exit.when", params)
    used = dsl.params_used(enode) | (dsl.params_used(xnode) if xnode else set())
    missing = used - {k.lower() for k in params}
    if missing:
        raise StrategyConfigError(f"parameters used but not declared: {sorted(missing)}")
    ex = doc["exit"]
    if not _has_exit(ex):
        raise StrategyConfigError("exit: at least one stop, target, time limit, trail, or exit.when is required")
    hold = ex.get("max_hold_bars")
    if not isinstance(hold, int) or not 1 <= hold <= 2000:
        raise StrategyConfigError("exit.max_hold_bars must be an integer 1..2000")
    for k in ("stop_atr", "target_atr", "trail_atr"):
        v = ex.get(k)
        if v is not None and not (isinstance(v, (int, float)) and 0 < v <= 50):
            raise StrategyConfigError(f"exit.{k} must be null or in (0, 50]")
    for k in ("stop_pct", "target_pct"):  # owner 2026-11-22: fixed % stop / target (0.01 = 1%)
        v = ex.get(k)
        if v is not None and not (isinstance(v, (int, float)) and 0 < v <= 0.5):
            raise StrategyConfigError(f"exit.{k} must be null or in (0, 0.5]")
    if not isinstance(ex.get("overnight", False), bool):
        raise StrategyConfigError("exit.overnight must be true or false")
    tema = ex.get("target_ema")
    if tema is not None and not (isinstance(tema, int) and 2 <= tema <= 500):
        raise StrategyConfigError("exit.target_ema must be null or an integer 2..500")
    mrr = ex.get("min_rr")
    if mrr is not None and not (isinstance(mrr, (int, float)) and 0 <= mrr <= 20):
        raise StrategyConfigError("exit.min_rr must be null or 0..20")
    sw = ex.get("swing_stop")
    if sw is not None:
        if not isinstance(sw, dict) or set(sw) - {"buffer", "rr", "lookback", "max_swing_pct", "strength"}:
            raise StrategyConfigError("exit.swing_stop must be {buffer, rr, lookback, max_swing_pct, strength}")
        if not 1 <= int(sw.get("strength", 2)) <= 20:
            raise StrategyConfigError("exit.swing_stop.strength must be 1..20")
        if not 0 <= float(sw.get("buffer", 0.002)) <= 0.05 or not 0.2 <= float(sw.get("rr", 2.0)) <= 10 \
                or not 3 <= int(sw.get("lookback", 20)) <= 200:
            raise StrategyConfigError("exit.swing_stop: buffer 0..0.05, rr 0.2..10, lookback 3..200")
    pb = ex.get("pullback_stop")  # owner 2026-11-22: stop beyond the lowest low of the pullback
    if pb is not None:
        if not isinstance(pb, dict) or set(pb) - {"fast", "slow", "buffer", "lookback", "mode", "strength"}:
            raise StrategyConfigError("exit.pullback_stop must be {fast, slow, buffer, lookback, mode, strength}")
        if pb.get("mode", "lowest") not in ("lowest", "last_swing") or not 1 <= int(pb.get("strength", 1)) <= 10:
            raise StrategyConfigError("exit.pullback_stop: mode lowest|last_swing, strength 1..10")
        if not 2 <= int(pb.get("fast", 13)) < int(pb.get("slow", 20)) <= 500 \
                or not 0 <= float(pb.get("buffer", 0.0)) <= 0.05 or not 5 <= int(pb.get("lookback", 400)) <= 5000:
            raise StrategyConfigError("exit.pullback_stop: 2 <= fast < slow <= 500, buffer 0..0.05, lookback 5..5000")
    rg = ex.get("ema_regime")  # owner 2026-11-22: below EMA anchor -> target it; above -> exit on EMA trail breach
    if rg is not None:
        keys = {"anchor", "trail", "target", "breach_fill", "margin", "on_target", "swing_trail", "breakeven_r",
                "stop_close", "after_target", "far", "far_unit", "far_ema"}
        if not isinstance(rg, dict) or set(rg) - keys:
            raise StrategyConfigError(f"exit.ema_regime keys: {sorted(keys)}")
        be = rg.get("breakeven_r")
        if not 2 <= int(rg.get("trail", 20)) < int(rg.get("anchor", 200)) <= 500 \
                or rg.get("target", "live") not in ("live", "fixed") \
                or rg.get("breach_fill", "close") not in ("close", "next_open", "touch", "none") \
                or not 0 <= float(rg.get("margin", 0.0)) <= 0.02 or rg.get("on_target", "exit") not in ("exit", "trail") \
                or not 0 <= int(rg.get("swing_trail", 0)) <= 10 or (be is not None and not 0 < float(be) <= 10) \
                or not isinstance(rg.get("stop_close", False), bool) \
                or rg.get("after_target", "") not in ("", "prev_close_or_touch", "prev_close_far_or_touch") \
                or rg.get("far_unit", "pct") not in ("pct", "atr") or not 0 <= float(rg.get("far", 0.0)) <= 20:
            raise StrategyConfigError("exit.ema_regime: 2 <= trail < anchor <= 500, target live|fixed, breach_fill "
                                      "close|next_open|touch|none, margin 0..0.02, on_target exit|trail, swing_trail "
                                      "0..10, breakeven_r null or (0, 10], stop_close true|false")
    needs = dsl.requirements(enode)
    if xnode is not None:
        for k, v in dsl.requirements(xnode).items():
            needs[k] = needs.get(k, False) or v
    if needs.get("intraday") and not set(tfs) <= set(INTRADAY):
        raise StrategyConfigError("uses intraday-only functions but applicability includes daily/weekly timeframes")
    return enode, xnode, needs


def _has_exit(ex: Mapping[str, Any]) -> bool:
    return bool(
        ex.get("when")
        or (isinstance(ex.get("max_hold_bars"), int) and ex.get("max_hold_bars", 0) > 0)
        or any(ex.get(key) is not None for key in ("stop_atr", "target_atr", "trail_atr", "stop_pct",
                                                    "target_pct", "target_ema"))
        or any(ex.get(key) for key in ("swing_stop", "pullback_stop", "ema_regime"))
    )


def _has_explicit_exit(raw: Any) -> bool:
    if not isinstance(raw, Mapping):
        return False
    return bool(
        raw.get("when")
        or (isinstance(raw.get("max_hold_bars"), int) and raw.get("max_hold_bars", 0) > 0)
        or any(raw.get(key) is not None for key in ("stop_atr", "target_atr", "trail_atr", "stop_pct",
                                                     "target_pct", "target_ema"))
        or any(raw.get(key) for key in ("swing_stop", "pullback_stop", "ema_regime"))
    )


def _static_number(node: tuple, params: Mapping[str, Any]) -> float | None:
    kind = node[0]
    if kind == "num":
        return float(node[1])
    if kind == "param":
        spec = params.get(node[1])
        value = spec.get("default") if isinstance(spec, Mapping) else None
        return float(value) if isinstance(value, (int, float)) else None
    if kind == "neg":
        value = _static_number(node[1], params)
        return -value if value is not None else None
    if kind == "bin":
        left, right = _static_number(node[2], params), _static_number(node[3], params)
        if left is None or right is None:
            return None
        try:
            return {"+": left + right, "-": left - right, "*": left * right,
                    "/": left / right}[node[1]]
        except ZeroDivisionError:
            return None
    return None


def _reject_future_bars(node: tuple, field_name: str, params: Mapping[str, Any]) -> None:
    """Reject every DSL construct that can address a bar after the current one."""
    kind = node[0]
    if kind == "lag":
        offset = _static_number(node[2], params)
        if offset is None:
            raise StrategyConfigError(f"{field_name}: lag offset must be a non-negative constant")
        if offset < 0:
            raise StrategyConfigError(f"{field_name}: negative lag {offset:g} reads a future bar")
    if kind == "call" and node[1] in {"lead", "future", "centered", "centered_window"}:
        raise StrategyConfigError(f"{field_name}: {node[1]}() reads future bars")
    children = node[2] if kind == "call" else node[1:]
    for child in children:
        if isinstance(child, tuple) and child and isinstance(child[0], str):
            _reject_future_bars(child, field_name, params)


def _iter_files(root: Path) -> Iterable[Path]:
    if not root.is_dir():
        return []
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith((".", "_")))
        for f in sorted(filenames):
            if f.endswith(".json") and not f.startswith((".", "_")) and f != "state.json":
                out.append(Path(dirpath) / f)
    return out


@dataclass
class LoadResult:
    strategies: dict[str, StrategyDef]
    invalid: list[dict[str, Any]]
    changes: list[dict[str, Any]]
    shadowed: list[dict[str, Any]]
    versions: dict[str, list[StrategyDef]] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        by_origin: dict[str, int] = {}
        for s in self.strategies.values():
            by_origin[s.origin] = by_origin.get(s.origin, 0) + 1
        return {"strategies": len(self.strategies), "by_origin": by_origin, "invalid": len(self.invalid),
                "new_or_changed": len(self.changes), "overridden_defaults": len(self.shadowed),
                "enabled": sum(s.enabled for s in self.strategies.values()),
                "blocked": sum(1 for s in self.strategies.values() if s.blocked)}


class StrategyLibrary:
    def __init__(self, roots: Sequence[Path], writable: Path):
        self.writable = Path(writable)
        self.roots = [Path(r) for r in roots if Path(r).resolve() != self.writable.resolve()] + [self.writable]
        self.history = self.writable / ".history"

    # ---- persistence helpers
    def _registry(self) -> dict[str, Any]:
        p = self.history / "registry.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}

    def _save_json(self, path: Path, doc: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(doc, indent=2, sort_keys=False, default=str) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    def state(self) -> dict[str, Any]:
        p = self.writable / "state.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {"disabled": [], "enabled": []}

    def strategy_state(self, sid: str, version: int, definition_sha256: str) -> str:
        entry = (self.state().get("strategies") or {}).get(sid) or {}
        version_entry = (entry.get("versions") or {}).get(_version_key(version, definition_sha256))
        if version_entry is not None:
            value = version_entry.get("state", "Draft")
            return value if value in STRATEGY_STATES else "Draft"
        if entry.get("version") != version or entry.get("definition_sha256") != definition_sha256:
            return "Draft"
        value = entry.get("state", "Draft")  # pre-S31 state.json compatibility
        return value if value in STRATEGY_STATES else "Draft"

    def transition(self, sid: str, to_state: str, *, effective_from_bar: str,
                   actor: str, reason: str, version: int | None = None) -> TransitionRecord:
        """Apply one legal lifecycle transition and append its immutable audit record."""
        if to_state not in STRATEGY_STATES:
            raise StrategyConfigError(f"unknown strategy state {to_state!r}")
        if actor not in TRANSITION_ACTORS:
            raise StrategyConfigError(f"actor must be one of {TRANSITION_ACTORS}")
        if not str(effective_from_bar).strip():
            raise StrategyConfigError("effective_from_bar is required")
        if not str(reason).strip():
            raise StrategyConfigError("reason is required")

        available = self.versions_of(sid)
        strategy = next((item for item in available if item.version == version), None) if version is not None else \
            (available[-1] if available else None)
        if strategy is None:
            suffix = f" version {version}" if version is not None else ""
            raise StrategyConfigError(f"unknown strategy {sid}{suffix}")
        if to_state not in LEGAL_TRANSITIONS[strategy.state]:
            raise StrategyConfigError(f"illegal strategy transition {strategy.state} -> {to_state}")

        record = TransitionRecord(sid, strategy.state, to_state, strategy.version,
                                  str(effective_from_bar), actor, str(reason))
        state = self.state()
        strategies = state.setdefault("strategies", {})
        previous = strategies.get(sid) or {}
        key = _version_key(strategy.version, strategy.sha256)
        version_rows = dict(previous.get("versions") or {})
        old_version_row = version_rows.get(key) or {}
        transitions = list(old_version_row.get("transitions") or [])
        transitions.append(record.as_dict())
        version_rows[key] = {
            "state": to_state,
            "version": strategy.version,
            "definition_sha256": strategy.sha256,
            "transitions": transitions,
        }
        all_transitions = list(previous.get("transitions") or [])
        all_transitions.append(record.as_dict())
        strategies[sid] = {
            "state": to_state,
            "version": strategy.version,
            "definition_sha256": strategy.sha256,
            "transitions": all_transitions,
            "versions": version_rows,
        }
        self._save_json(self.writable / "state.json", state)
        return record

    # ---- loading
    def load(self, record: bool = True) -> LoadResult:
        found: dict[str, list[tuple[int, dict[str, Any], str, str]]] = {}
        invalid: list[dict[str, Any]] = []
        for prio, root in enumerate(self.roots):
            for path in _iter_files(root):
                try:
                    raw = json.loads(path.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError) as exc:
                    invalid.append({"path": str(path), "id": None, "error": f"unreadable JSON: {exc}"})
                    continue
                items: list[tuple[dict[str, Any], Mapping[str, Any], Mapping[str, Any]]]
                if isinstance(raw, dict) and "strategies" in raw:
                    items = [(s, raw.get("defaults") or {}, raw.get("exit_profiles") or {}) for s in raw["strategies"]]
                elif isinstance(raw, dict):
                    items = [(raw, {}, raw.pop("exit_profiles", {}) if isinstance(raw, dict) else {})]
                else:
                    invalid.append({"path": str(path), "id": None, "error": "file must be an object"})
                    continue
                for s, d, prof in items:
                    try:
                        doc = normalize(s, d, prof)
                    except StrategyConfigError as exc:
                        invalid.append({"path": str(path), "id": s.get("id"), "error": str(exc)})
                        continue
                    found.setdefault(str(doc.get("id")), []).append((prio, doc, str(path), str(root)))
        strategies: dict[str, StrategyDef] = {}
        all_versions: dict[str, list[StrategyDef]] = {}
        shadowed: list[dict[str, Any]] = []
        st = self.state()
        disabled, enabled = set(st.get("disabled", [])), set(st.get("enabled", []))
        for sid, cands in found.items():
            by_version: dict[int, list[tuple[int, dict[str, Any], str, str]]] = {}
            for candidate in cands:
                try:
                    version = int(candidate[1].get("version") or 1)
                except (TypeError, ValueError):
                    invalid.append({"path": candidate[2], "id": sid, "error": "version must be a positive integer"})
                    continue
                if version < 1:
                    invalid.append({"path": candidate[2], "id": sid, "error": "version must be a positive integer"})
                    continue
                by_version.setdefault(version, []).append(candidate)
            definitions: list[StrategyDef] = []
            for version, version_cands in sorted(by_version.items()):
                version_cands.sort(key=lambda item: item[0])
                top = version_cands[-1][0]
                same = [item for item in version_cands if item[0] == top]
                if len(same) > 1:
                    invalid.append({"path": ", ".join(item[2] for item in same), "id": sid,
                                    "error": f"duplicate id and version {version} inside one library root"})
                    continue
                prio, doc, path, root = same[0]
                for candidate in version_cands[:-1]:
                    shadowed.append({"id": sid, "version": version, "default_path": candidate[2],
                                     "override_path": path})
                try:
                    enode, xnode, needs = validate(doc)
                except StrategyConfigError as exc:
                    invalid.append({"path": path, "id": sid, "error": str(exc)})
                    continue
                en = bool(doc.get("enabled", True))
                if sid in disabled:
                    en = False
                if sid in enabled:
                    en = True
                definition_sha256 = sha(doc)
                lifecycle = self.strategy_state(sid, version, definition_sha256)
                definitions.append(StrategyDef(doc, path, root, enode, xnode, version, definition_sha256, en, needs,
                                                  lifecycle))
            if not definitions:
                continue
            definitions.sort(key=lambda item: item.version)
            all_versions[sid] = definitions
            running = [item for item in definitions if item.state in {"Shadow", "Active"}]
            strategies[sid] = max(running or definitions, key=lambda item: item.version)
        changes = self._record_versions({f"{sid}:{item.version}": item for sid, items in all_versions.items()
                                         for item in items}) if record else []
        return LoadResult(strategies, invalid, changes, shadowed, all_versions)

    def _record_versions(self, strategies: Mapping[str, StrategyDef]) -> list[dict[str, Any]]:
        try:
            reg = self._registry()
        except (OSError, ValueError):
            reg = {}
        changes = []
        dirty = False
        for sid, s in strategies.items():
            entry = reg.setdefault(sid, {"versions": []})
            known = {v["sha256"]: v["version"] for v in entry["versions"]}
            if s.sha256 in known:
                s.version = max(s.version, known[s.sha256])
                continue
            ver = max([v["version"] for v in entry["versions"]] + [s.version - 1, 0]) + 1
            s.version = ver
            snap = self.history / _safe(sid) / f"v{ver}-{s.sha256[:12]}.json"
            if not snap.exists():  # immutable snapshot
                self._save_json(snap, s.doc)
            entry["versions"].append({"version": ver, "sha256": s.sha256, "path": s.path, "origin": s.origin,
                                      "recorded_utc": utc_now(), "snapshot": str(snap)})
            changes.append({"id": sid, "version": ver, "kind": "NEW" if ver == 1 else "UPDATED", "path": s.path})
            dirty = True
        if dirty:
            self._save_json(self.history / "registry.json", reg)
        return changes

    # ---- mutation (writable root only; defaults are never modified)
    def add_file(self, source: Path, subdir: str = "user") -> list[str]:
        raw = json.loads(Path(source).read_text(encoding="utf-8-sig"))
        items = raw["strategies"] if isinstance(raw, dict) and "strategies" in raw else [raw]
        for s in items:
            doc = normalize(s, raw.get("defaults") if isinstance(raw, dict) else None,
                            raw.get("exit_profiles") if isinstance(raw, dict) else None)
            validate(doc)
        dest = self.writable / subdir / Path(source).name
        if dest.exists() and dest.read_bytes() != Path(source).read_bytes():
            raise StrategyConfigError(f"{dest} exists with different content; choose another file name")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
        return [str(s.get("id")) for s in items]

    def save(self, doc: Mapping[str, Any], subdir: str) -> Path:
        d = normalize(doc)
        validate(d)
        path = self.writable / subdir / f"{_safe(d['id'])}.json"
        self._save_json(path, d)
        return path

    def create(self, doc: Mapping[str, Any]) -> StrategyDef:
        """Create immutable user version 1 in Draft without touching shipped roots."""
        raw = copy.deepcopy(dict(doc))
        sid = str(raw.get("id") or "")
        if not sid:
            raise StrategyConfigError("missing id")
        if self.versions_of(sid):
            raise StrategyConfigError(f"strategy {sid} already exists")
        if "version" in raw and raw["version"] != 1:
            raise StrategyConfigError("version must be 1 when creating a strategy")
        if not _has_explicit_exit(raw.get("exit")):
            raise StrategyConfigError("exit: at least one stop, target, time limit, trail, or exit.when is required")
        raw["version"] = 1
        raw.setdefault("origin", "USER_DEFINED")
        doc_v1 = normalize(raw)
        enode, xnode, needs = validate(doc_v1)
        definition_sha256 = sha(doc_v1)
        path = self._version_path(sid, 1, definition_sha256)
        if path.exists():
            raise StrategyConfigError(f"strategy version file already exists: {path.name}")
        self._save_json(path, doc_v1)
        definition = StrategyDef(doc_v1, str(path), str(self.writable), enode, xnode, 1, definition_sha256,
                                 bool(doc_v1.get("enabled", True)), needs, "Draft")
        self._record_versions({sid: definition})
        self._record_draft(definition)
        return definition

    def edit(self, sid: str, changes: Mapping[str, Any]) -> StrategyDef:
        """Write an immutable next version in Draft; the running version is unchanged."""
        versions = self.versions_of(sid)
        if not versions:
            raise StrategyConfigError(f"unknown strategy {sid}")
        current = versions[-1]
        doc = copy.deepcopy(current.doc)
        doc["parent"] = {"id": sid, "version": current.version, "origin": current.origin,
                         "sha256": current.sha256, "path": current.path}
        doc["origin"] = "USER_DEFINED"
        doc["version"] = current.version + 1
        for key, value in changes.items():
            if key in {"id", "version"}:
                raise StrategyConfigError(f"{key} cannot be changed")
            _set_path(doc, key, value)
        if not _has_explicit_exit(doc.get("exit")):
            raise StrategyConfigError("exit: at least one stop, target, time limit, trail, or exit.when is required")
        normalized = normalize(doc)
        enode, xnode, needs = validate(normalized)
        definition_sha256 = sha(normalized)
        path = self._version_path(sid, current.version + 1, definition_sha256)
        if path.exists():
            raise StrategyConfigError(f"strategy version file already exists: {path.name}")
        self._save_json(path, normalized)
        definition = StrategyDef(normalized, str(path), str(self.writable), enode, xnode, current.version + 1,
                                 definition_sha256, bool(normalized.get("enabled", True)), needs, "Draft")
        self._record_versions({sid: definition})
        self._record_draft(definition)
        return definition

    def versions_of(self, sid: str) -> list[StrategyDef]:
        return list(self.load(record=False).versions.get(sid, []))

    def _version_path(self, sid: str, version: int, definition_sha256: str) -> Path:
        return self.writable / "user" / _safe(sid) / f"v{version}-{definition_sha256[:12]}.json"

    def _record_draft(self, strategy: StrategyDef) -> None:
        state = self.state()
        strategies = state.setdefault("strategies", {})
        previous = strategies.get(strategy.id) or {}
        version_rows = dict(previous.get("versions") or {})
        version_rows[_version_key(strategy.version, strategy.sha256)] = {
            "state": "Draft", "version": strategy.version, "definition_sha256": strategy.sha256,
            "transitions": [],
        }
        previous["versions"] = version_rows
        strategies[strategy.id] = previous
        self._save_json(self.writable / "state.json", state)

    def save_discovered(self, doc: Mapping[str, Any]) -> tuple[str, bool]:
        """Persist an ML/AI discovery; deduplicate equivalent rules. Returns (id, created)."""
        d = normalize(doc)
        enode, xnode, needs = validate(d)
        probe = StrategyDef(d, "", str(self.writable), enode, xnode, 1, sha(d), True, needs)
        fp = probe.fingerprint()
        idx_path = self.writable / "discovered" / "_index.json"
        idx = json.loads(idx_path.read_text(encoding="utf-8")) if idx_path.is_file() else {}
        if fp in idx:
            log = self.writable / "discovered" / "_rediscoveries.jsonl"
            with log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"existing_id": idx[fp], "candidate_id": d["id"], "utc": utc_now(),
                                     "provenance": d.get("provenance")}, default=str) + "\n")
            return idx[fp], False
        sub = "ml" if d["origin"] == "ML_DISCOVERED" else "ai"
        self.save(d, f"discovered/{sub}")
        idx[fp] = d["id"]
        self._save_json(idx_path, idx)
        return d["id"], True

    def update_evidence(self, sid: str, evidence: Mapping[str, Any]) -> None:
        """Attach results to a discovered strategy (writable root only). A new version is recorded."""
        for p in (self.writable / "discovered").rglob(f"{_safe(sid)}.json"):
            doc = json.loads(p.read_text(encoding="utf-8"))
            doc["evidence"] = {**(doc.get("evidence") or {}), **evidence}
            self._save_json(p, doc)

    def set_enabled(self, sid: str, flag: bool) -> None:
        st = self.state()
        dis, en = set(st.get("disabled", [])), set(st.get("enabled", []))
        (en if flag else dis).add(sid)
        (dis if flag else en).discard(sid)
        st["disabled"], st["enabled"] = sorted(dis), sorted(en)
        self._save_json(self.writable / "state.json", st)

    def copy_for_edit(self, sid: str, changes: Mapping[str, Any] | None = None) -> Path:
        return Path(self.edit(sid, changes or {}).path)

    def restore(self, sid: str) -> list[str]:
        """Archive writable-root copies of ``sid`` so the shipped default is effective again."""
        moved = []
        for p in list((self.writable / "user").rglob("*.json")) if (self.writable / "user").is_dir() else []:
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except ValueError:
                continue
            if isinstance(raw, dict) and raw.get("id") == sid:
                dest = self.history / "archived" / f"{p.stem}-{utc_now().replace(':', '')}.json"
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(p), dest)
                moved.append(str(dest))
        st = self.state()
        for k in ("disabled", "enabled"):
            if sid in st.get(k, []):
                st[k].remove(sid)
        self._save_json(self.writable / "state.json", st)
        return moved

    def history_of(self, sid: str) -> list[dict[str, Any]]:
        """Every known version: the load-time registry plus S31 immutable user versions not yet registered."""
        rows = [dict(row) for row in self._registry().get(sid, {}).get("versions", [])]
        seen = {row.get("sha256") for row in rows}
        for version in self.versions_of(sid):
            if version.sha256 not in seen:
                rows.append({"version": version.version, "sha256": version.sha256, "path": str(version.path),
                             "origin": version.doc.get("origin"), "state": version.state})
                seen.add(version.sha256)
        return sorted(rows, key=lambda row: int(row.get("version") or 0))


def _safe(sid: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in sid)


def _version_key(version: int, definition_sha256: str) -> str:
    return f"{version}:{definition_sha256}"


def _set_path(doc: dict[str, Any], dotted: str, value: Any) -> None:
    keys = dotted.split(".")
    cur = doc
    for k in keys[:-1]:
        cur = cur.setdefault(k, {})
    cur[keys[-1]] = value


def select(strategies: Mapping[str, StrategyDef], patterns: Sequence[str] | None) -> dict[str, StrategyDef]:
    if not patterns:
        return dict(strategies)
    out = {}
    for sid, s in strategies.items():
        keys = (sid, s.reference_id, s.origin)
        if any(fnmatch.fnmatchcase(k, p) for p in patterns for k in keys if k):
            out[sid] = s
    return out


__all__ = ["CONTRACT", "LEGAL_TRANSITIONS", "ORIGINS", "STRATEGY_STATES", "TRANSITION_ACTORS", "LoadResult",
           "StrategyConfigError", "StrategyDef", "StrategyLibrary", "TransitionRecord", "normalize", "select", "sha",
           "validate"]

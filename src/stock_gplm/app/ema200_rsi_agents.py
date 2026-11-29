"""Iterative multi-agent research for EMA200 support plus RSI bullish divergence.

The agents are bounded deterministic roles: identify candidates, attribute parameter
effects, criticise fragile results, and validate a frozen champion.  They never alter
backtest outcomes and never iterate against the final post-2026-08-13 test window.

Heavy full-universe runs belong to the owner; this module is intentionally resumable.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any, Iterable, Mapping

import numpy as np

from . import tune_eval as te
from .lanes import INTRADAY
from .walk_forward import read_stocks

REPO = Path(__file__).resolve().parents[3]
DEFAULT_CONFIG = REPO / "config" / "research" / "ema200_rsi_agents.json"


def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def fingerprint(value: Any, n: int = 16) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:n]


def day(value: str) -> int:
    return int(np.datetime64(value, "D").astype(np.int64))


@dataclass(frozen=True)
class Candidate:
    mode: str
    rsi_period: int
    pivot_strength: int
    price_tolerance: float
    rsi_delta: float
    touch_tolerance: float
    reclaim: bool
    ema_slope_bars: int
    confirmation: str
    stop_atr: float
    target_atr: float
    max_hold_bars: int

    def __post_init__(self) -> None:
        if self.mode == "confirmed":
            object.__setattr__(self, "confirmation", "pivot_confirmed")

    @property
    def id(self) -> str:
        return fingerprint(asdict(self), 12)


def _fmt(value: float) -> str:
    return f"{float(value):.10g}"


def entry_expression(c: Candidate, tf: str, liquidity: Mapping[str, Any]) -> str:
    """Build a causal DSL expression; every fill occurs at the following open."""
    rsi = f"rsi(close, {c.rsi_period})"
    ema = "ema(close, 200)"
    tol, ptol, delta, k = map(_fmt, (c.touch_tolerance, c.price_tolerance, c.rsi_delta,
                                    c.pivot_strength))
    if c.mode == "confirmed":
        pivot_rsi = f"swing_low_value({rsi}, {k}, 1)"
        prior_rsi = f"swing_low_value({rsi}, {k}, 2)"
        pivot_ema = f"swing_low_value({ema}, {k}, 1)"
        pivot_close = f"swing_low_value(close, {k}, 1)"
        parts = [f"swing_low_age({k}, 1) == {k}",
                 f"swing_low({k}, 1) <= swing_low({k}, 2) * (1 + {ptol})",
                 f"{pivot_rsi} >= {prior_rsi} + {delta}",
                 f"swing_low({k}, 1) <= {pivot_ema} * (1 + {tol})",
                 f"swing_low({k}, 1) >= {pivot_ema} * (1 - {tol})"]
        if c.reclaim:
            parts.append(f"{pivot_close} >= {pivot_ema}")
    else:
        prior_rsi = f"swing_low_value({rsi}, {k}, 1)"
        parts = [f"low <= swing_low({k}, 1) * (1 + {ptol})",
                 f"{rsi} >= {prior_rsi} + {delta}",
                 f"low <= {ema} * (1 + {tol})", f"low >= {ema} * (1 - {tol})"]
        if c.reclaim:
            parts.append(f"close >= {ema}")
        if c.confirmation == "rsi_rising":
            parts.append(f"{rsi} > {rsi}[1]")
        elif c.confirmation == "green_close":
            parts.append("close > open")
        elif c.confirmation == "break_previous_high":
            parts.append("close > high[1]")
    if c.ema_slope_bars:
        parts.append(f"{ema} > {ema}[{c.ema_slope_bars}]")
    turnover = float(liquidity.get("turnover", 0))
    min_price = float(liquidity.get("min_price", 0))
    if turnover > 0:
        if tf in INTRADAY:
            parts.insert(0, f"avg_day_volume(20) * prev_day_close() >= {_fmt(turnover)}")
            parts.insert(1, f"prev_day_close() >= {_fmt(min_price)}")
        else:
            parts.insert(0, f"median(volume * close, 20)[1] >= {_fmt(turnover)}")
            parts.insert(1, f"close[1] >= {_fmt(min_price)}")
    return " and ".join(f"({x})" for x in parts)


def exit_definition(c: Candidate, tf: str) -> dict[str, Any]:
    return {"max_hold_bars": c.max_hold_bars, "stop_atr": c.stop_atr,
            "target_atr": c.target_atr, "trail_atr": None,
            "overnight": tf not in INTRADAY}


class IdentificationAgent:
    def __init__(self, grid: Mapping[str, list[Any]], limit: int):
        self.grid, self.limit = grid, limit

    def seed(self) -> list[Candidate]:
        names = [f.name for f in fields(Candidate)]
        preferred = {"mode": "live", "rsi_period": 3, "pivot_strength": 2,
                     "price_tolerance": .001, "rsi_delta": 2.0, "touch_tolerance": .001,
                     "reclaim": True, "ema_slope_bars": 0, "confirmation": "rsi_rising",
                     "stop_atr": 1.0, "target_atr": 2.0, "max_hold_bars": 12}
        base = {name: preferred[name] if preferred.get(name) in self.grid[name] else self.grid[name][0]
                for name in names}
        unique: dict[str, Candidate] = {}

        def add(values: Mapping[str, Any]) -> None:
            row = Candidate(**dict(values)); unique.setdefault(row.id, row)

        add(base)
        if "confirmed" in self.grid["mode"]: add({**base, "mode": "confirmed"})
        # One-factor coverage makes every configured value visible before interaction search.
        for name in names:
            for value in self.grid[name]: add({**base, name: value})
        rng = np.random.default_rng(17)
        attempts = 0
        while len(unique) < self.limit and attempts < self.limit * 100:
            add({name: self.grid[name][int(rng.integers(len(self.grid[name])))] for name in names})
            attempts += 1
        return sorted(unique.values(), key=lambda x: x.id)[:self.limit]

    def refine(self, parents: Iterable[Candidate], seen: set[str], limit: int) -> list[Candidate]:
        out: dict[str, Candidate] = {}
        for parent in parents:
            base = asdict(parent)
            for name, values in self.grid.items():
                for value in values:
                    row = Candidate(**{**base, name: value})
                    if row.id not in seen:
                        out.setdefault(row.id, row)
        return sorted(out.values(), key=lambda x: x.id)[:limit]


def window_summary(raw: Mapping[str, np.ndarray] | None, start: int, end: int, trials: int,
                   alpha: float) -> dict[str, Any]:
    if raw is None:
        return {"trades": 0, "avg": 0.0, "pf": 0.0, "lcb": -1.0, "months": 0,
                "months_pos": 0, "stocks": 0, "max_stock_share": 1.0}
    days = raw["day"].astype(np.int64)
    mask = (days >= start) & (days < end)
    net = raw["net"][mask].astype(float)
    stocks = raw["stock"][mask].astype(int)
    if not len(net):
        return {"trades": 0, "avg": 0.0, "pf": 0.0, "lcb": -1.0, "months": 0,
                "months_pos": 0, "stocks": 0, "max_stock_share": 1.0}
    stat = te.stats(net, np.ones(len(net)), te.period_of(days[mask], "month"))
    se = float(np.std(net, ddof=1) / math.sqrt(len(net))) if len(net) > 1 else float("inf")
    z = math.sqrt(2.0 * math.log(max(float(trials), 2.0) / max(alpha, 1e-9)))
    counts = np.unique(stocks, return_counts=True)[1]
    return {"trades": len(net), "avg": float(np.mean(net)), "pf": float(stat["pf"]),
            "lcb": float(np.mean(net) - z * se), "se": se, "multiplicity_z": z,
            "months": int(stat["periods"]), "months_pos": int(stat["periods_pos"]),
            "stocks": int(len(counts)), "max_stock_share": float(counts.max() / len(net))}


class WindowAccumulator:
    """Bounded-memory sufficient statistics for one candidate and chronological window."""

    def __init__(self, start: int, end: int):
        self.start, self.end = start, end
        self.n = 0
        self.total = self.total_sq = self.gains = self.losses = 0.0
        self.month_net: dict[int, float] = {}
        self.stock_counts: dict[int, int] = {}

    def update(self, raw: Mapping[str, np.ndarray] | None, stock_offset: int = 0) -> None:
        if raw is None: return
        days = raw["day"].astype(np.int64)
        mask = (days >= self.start) & (days < self.end)
        net = raw["net"][mask].astype(float)
        if not len(net): return
        stocks = raw["stock"][mask].astype(int) + stock_offset
        months = te.period_of(days[mask], "month")
        self.n += len(net); self.total += float(net.sum()); self.total_sq += float(np.square(net).sum())
        self.gains += float(net[net > 0].sum()); self.losses += float(-net[net <= 0].sum())
        for key in np.unique(months): self.month_net[int(key)] = self.month_net.get(int(key), 0.0) + float(net[months == key].sum())
        keys, counts = np.unique(stocks, return_counts=True)
        for key, count in zip(keys, counts): self.stock_counts[int(key)] = self.stock_counts.get(int(key), 0) + int(count)

    def summary(self, trials: int, alpha: float) -> dict[str, Any]:
        if not self.n:
            return {"trades": 0, "avg": 0.0, "pf": 0.0, "lcb": -1.0, "months": 0,
                    "months_pos": 0, "stocks": 0, "max_stock_share": 1.0}
        avg = self.total / self.n
        variance = max((self.total_sq - self.n * avg * avg) / (self.n - 1), 0.0) if self.n > 1 else math.inf
        se = math.sqrt(variance / self.n) if math.isfinite(variance) else math.inf
        z = math.sqrt(2.0 * math.log(max(float(trials), 2.0) / max(alpha, 1e-9)))
        return {"trades": self.n, "avg": avg, "pf": self.gains / self.losses if self.losses > 0 else 99.0,
                "lcb": avg - z * se, "se": se, "multiplicity_z": z,
                "months": len(self.month_net), "months_pos": sum(x > 0 for x in self.month_net.values()),
                "stocks": len(self.stock_counts),
                "max_stock_share": max(self.stock_counts.values()) / self.n if self.stock_counts else 1.0}


class CriticAgent:
    def __init__(self, gates: Mapping[str, Any]):
        self.gates = gates

    def review(self, train: Mapping[str, Any], validation: Mapping[str, Any]) -> list[str]:
        g, reasons = self.gates, []
        if train["trades"] < int(g["min_train_trades"]): reasons.append("insufficient train trades")
        if validation["trades"] < int(g["min_validation_trades"]): reasons.append("insufficient validation trades")
        if validation["stocks"] < int(g["min_stocks"]): reasons.append("too few stocks")
        if validation["pf"] < float(g["min_profit_factor"]): reasons.append("profit factor below gate")
        if validation["lcb"] <= float(g["min_lcb"]): reasons.append("multiple-test-adjusted LCB not positive")
        if validation["months"] and validation["months_pos"] / validation["months"] < float(g["min_positive_months"]):
            reasons.append("month stability below gate")
        if validation["max_stock_share"] > float(g["max_stock_share"]): reasons.append("one-stock concentration")
        if train["avg"] <= 0: reasons.append("negative train expectancy")
        return reasons

    def final_review(self, test: Mapping[str, Any]) -> list[str]:
        g, reasons = self.gates, []
        if test["trades"] < int(g["min_test_trades"]): reasons.append("insufficient final-test trades")
        if test["stocks"] < int(g["min_stocks"]): reasons.append("too few final-test stocks")
        if test["pf"] < float(g["min_profit_factor"]): reasons.append("final-test profit factor below gate")
        if test["lcb"] <= float(g["min_lcb"]): reasons.append("final-test adjusted LCB not positive")
        if test["max_stock_share"] > float(g["max_stock_share"]): reasons.append("final-test stock concentration")
        return reasons


class AttributionAgent:
    def explain(self, results: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
        rows = list(results)
        effects: dict[str, Any] = {}
        for field in fields(Candidate):
            cells: dict[str, list[float]] = {}
            for row in rows:
                key = str(row["candidate"][field.name])
                cells.setdefault(key, []).append(float(row["score"]))
            means = {k: float(np.mean(v)) for k, v in cells.items() if v}
            effects[field.name] = {"mean_validation_score": means,
                "spread": max(means.values()) - min(means.values()) if len(means) > 1 else 0.0}
        ranked = sorted(effects, key=lambda k: effects[k]["spread"], reverse=True)
        return {"parameter_effects": effects, "importance_order": ranked,
                "warning": "Marginal conditional association, not proof of causation; interactions remain."}


class OwnerAdvocateAgent:
    """Demand stronger results and broader checks without gaining access to the final test."""

    def challenge(self, rows: list[Mapping[str, Any]], attribution: Mapping[str, Any],
                  parent_count: int) -> dict[str, Any]:
        ranked = sorted(rows, key=lambda x: (len(x["critic_rejections"]), -float(x["score"])))
        chosen: list[Mapping[str, Any]] = []

        def add(row: Mapping[str, Any]) -> None:
            cid = Candidate(**row["candidate"]).id
            if all(Candidate(**x["candidate"]).id != cid for x in chosen): chosen.append(row)

        for row in ranked:
            add(row)
            if len(chosen) >= parent_count: break
        # The owner wants the broad claim tested: preserve the best representative of both modes.
        for mode in ("live", "confirmed"):
            cohort = [x for x in rows if x["candidate"]["mode"] == mode]
            if cohort: add(max(cohort, key=lambda x: float(x["score"])))
        chosen = chosen[:parent_count]
        failures: dict[str, int] = {}
        for row in rows:
            for reason in row["critic_rejections"]: failures[reason] = failures.get(reason, 0) + 1
        passed = sum(not x["critic_rejections"] for x in rows)
        important = list(attribution.get("importance_order") or [])[:4]
        demands = ["Search the strongest parameter neighbourhoods and their interactions, not only the current winner.",
                   "Retain both aggressive and confirmed entry modes until evidence rejects one.",
                   "Improve adjusted expectancy without sacrificing stock and month coverage."]
        if passed:
            demands.append("Try to beat every critic-passing candidate and verify neighbour robustness.")
        else:
            demands.append("No candidate passes yet; target the most common critic failures without weakening gates.")
        return {"voice": "OWNER_ADVOCATE", "critic_passing_candidates": passed,
                "most_influential_parameters": important, "failure_counts": failures,
                "demands": demands,
                "selected_parent_ids": [Candidate(**x["candidate"]).id for x in chosen]}

    def parents(self, rows: list[Mapping[str, Any]], attribution: Mapping[str, Any], count: int) -> list[Candidate]:
        note = self.challenge(rows, attribution, count)
        lookup = {Candidate(**x["candidate"]).id: Candidate(**x["candidate"]) for x in rows}
        return [lookup[x] for x in note["selected_parent_ids"]]


class LocalLLMAdvisorAgent:
    """Optional local hypothesis generator; deterministic evaluation remains authoritative."""

    def __init__(self, cfg: Mapping[str, Any], grid: Mapping[str, list[Any]]):
        self.cfg, self.grid = cfg, grid

    def propose(self, rows: list[Mapping[str, Any]], attribution: Mapping[str, Any],
                advocate: Mapping[str, Any], seen: set[str]) -> tuple[list[Candidate], dict[str, Any]]:
        if not self.cfg.get("enabled", False): return [], {"status": "DISABLED"}
        from ..llm.registry import load_registry
        from . import tune_llm as tl

        registry = load_registry(REPO / "config" / "research" / "providers.json")
        provider_name = str(self.cfg["provider"])
        provider = registry.providers.get(provider_name)
        if provider is None: return [], {"status": "UNAVAILABLE", "error": f"unknown provider {provider_name}"}
        field_names = [f.name for f in fields(Candidate)]
        compact = [{"parameters": x["candidate"], "score": x["score"],
                    "rejections": x["critic_rejections"]} for x in
                   sorted(rows, key=lambda x: x["score"], reverse=True)[:12]]
        system = ("You are the local quantitative hypothesis advisor in a bounded multi-agent search. "
                  "Demand stronger robust results, but never weaken gates, claim a result, or use final-test data. "
                  "Reply with one JSON object only and use only exact configured values.")
        user = json.dumps({"task": "Propose diverse untried EMA200 plus RSI bullish-divergence parameter sets",
            "grid": self.grid, "leaders": compact,
            "important_parameters": attribution.get("importance_order", [])[:6],
            "owner_advocate": advocate, "required_fields": field_names,
            "output_schema": {"candidates": [{name: "exact grid value" for name in field_names}]}}, default=str)
        try:
            reply = tl.call(provider, str(self.cfg["model"]), system, user,
                            max_tokens=int(self.cfg.get("max_tokens", 2000)),
                            temperature=float(self.cfg.get("temperature", .25)))
            raw = tl.parse_json(reply["text"])
            valid: dict[str, Candidate] = {}
            rejected = 0
            for item in (raw.get("candidates") or [])[:int(self.cfg.get("max_suggestions", 8))]:
                if not isinstance(item, dict) or set(item) != set(field_names): rejected += 1; continue
                if any(item[name] not in self.grid[name] for name in field_names): rejected += 1; continue
                row = Candidate(**{name: item[name] for name in field_names})
                if row.id not in seen: valid.setdefault(row.id, row)
            audit = {"status": "COMPLETE", "provider": provider_name, "model": self.cfg["model"],
                     "valid": len(valid), "rejected": rejected,
                     "estimated_usd": float(reply.get("usd", 0.0)),
                     "suggestions": [asdict(x) for x in valid.values()]}
            return list(valid.values()), audit
        except Exception as exc:  # local advice is optional; deterministic search continues
            return [], {"status": "UNAVAILABLE", "provider": provider_name, "model": self.cfg["model"],
                        "error": f"{type(exc).__name__}: {str(exc)[:240]}"}


def resolve_stocks(value: str, universe: Path) -> list[str]:
    all_stocks = read_stocks("@" + str(universe))
    if value.lower() == "all":
        return all_stocks
    if value.isdigit():
        return all_stocks[:int(value)]
    return read_stocks(value if value.startswith("@") else value)


class Coordinator:
    def __init__(self, cfg: dict[str, Any], stocks: list[str], timeframes: list[str], workers: int,
                 name: str, max_iterations: int | None = None):
        self.cfg, self.stocks, self.timeframes, self.workers = cfg, stocks, timeframes, workers
        if max_iterations is not None:
            self.cfg = json.loads(json.dumps(cfg)); self.cfg["search"]["max_iterations"] = max_iterations
        identity = {"config": self.cfg, "stocks": stocks, "timeframes": timeframes}
        self.run_id = fingerprint(identity, 12)
        self.root = REPO / "var" / "ema200-rsi-agents" / f"{name}-{self.run_id}"
        self.root.mkdir(parents=True, exist_ok=True)
        sample_n = min(int(self.cfg["search"].get("exploration_stocks", len(stocks))), len(stocks))
        self.exploration_stocks = sorted(stocks, key=lambda x: fingerprint({"exploration_symbol": x}, 64))[:sample_n]
        failure_path = self.root / "worker_failures.json"
        self.worker_failures: list[dict[str, Any]] = (json.loads(failure_path.read_text(encoding="utf-8"))
                                                       if failure_path.is_file() else [])
        atomic_json(self.root / "manifest.json", {"contract": self.cfg["contract"], "run_id": self.run_id,
            "stocks": stocks, "exploration_stocks": self.exploration_stocks,
            "timeframes": timeframes, "config": self.cfg,
            "warning": "Final test is read once after search; a pass is a development candidate, not live approval. "
                       "The current universe snapshot has survivorship bias; missing minute history is not filled."})

    def log(self, message: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {message}"
        print(line, flush=True)
        with (self.root / "progress.log").open("a", encoding="utf-8") as fh: fh.write(line + "\n")

    def _state(self, tf: str) -> tuple[Path, dict[str, Any]]:
        path = self.root / tf / "state.json"
        if path.is_file(): return path, json.loads(path.read_text(encoding="utf-8"))
        return path, {"status": "RUNNING", "iteration": 0, "evaluated": {}, "best_score": -1e9,
                      "stale_iterations": 0, "final": None}

    def _windows(self, tf: str) -> Mapping[str, str]:
        windows = self.cfg["windows"]
        return windows["intraday" if tf in INTRADAY else "daily"] if "intraday" in windows else windows

    @staticmethod
    def _merge_raw(parts: list[dict[str, dict[str, np.ndarray]]]) -> dict[str, dict[str, np.ndarray]]:
        grouped: dict[str, list[dict[str, np.ndarray]]] = {}
        for part in parts:
            for vid, arrays in part.items(): grouped.setdefault(vid, []).append(arrays)
        return {vid: {key: np.concatenate([x[key] for x in rows]) for key in rows[0]}
                for vid, rows in grouped.items()}

    def _resilient_batch(self, tf: str, chunk: list[str], variants: list[te.Variant], start: str,
                         config: str, local_offset: int = 0) -> tuple[dict[str, dict[str, np.ndarray]], dict[str, int]]:
        """Retry a hard-crashed worker batch by recursively splitting its stock shard."""
        workers = max(1, min(4, len(chunk)))
        pool = te.EvalPool(chunk, config, [tf], workers, tf in INTRADAY)
        try:
            raw, errors = pool.evaluate(variants, start)
            for arrays in raw.values(): arrays["stock"] = arrays["stock"] + local_offset
            return raw, errors
        except (EOFError, OSError):
            if len(chunk) == 1:
                failure = {"timeframe": tf, "symbol": chunk[0], "reason": "worker process terminated"}
                self.worker_failures.append(failure)
                atomic_json(self.root / "worker_failures.json", self.worker_failures)
                self.log(f"{tf} SKIP {chunk[0]}: worker process terminated; recorded in worker_failures.json")
                return {}, {v.vid: 1 for v in variants}
            middle = len(chunk) // 2
            self.log(f"{tf} retrying failed {len(chunk)}-stock shard as {middle}+{len(chunk)-middle}")
            left_raw, left_errors = self._resilient_batch(tf, chunk[:middle], variants, start, config, local_offset)
            right_raw, right_errors = self._resilient_batch(tf, chunk[middle:], variants, start, config,
                                                             local_offset + middle)
            errors = dict(left_errors)
            for vid, count in right_errors.items(): errors[vid] = errors.get(vid, 0) + count
            return self._merge_raw([left_raw, right_raw]), errors
        finally:
            pool.close()

    def _evaluate(self, tf: str, candidates: list[Candidate], trials: int, *,
                  stocks: list[str] | None = None, phase: str = "exploration") -> list[dict[str, Any]]:
        stocks = stocks or self.exploration_stocks
        variants = [te.Variant(c.id, tf, entry_expression(c, tf, self.cfg["liquidity"]),
                               exit_definition(c, tf)) for c in candidates]
        w = self._windows(tf)
        alpha = float(self.cfg["gates"]["alpha"])
        train = {c.id: WindowAccumulator(day(w["start"]), day(w["validation_start"])) for c in candidates}
        validation = {c.id: WindowAccumulator(day(w["validation_start"]), day(w["final_test_start"])) for c in candidates}
        errors: dict[str, int] = {}
        search = self.cfg["search"]
        # Windows 1m lanes are memory-heavy. These caps are operational only and deliberately
        # excluded from the research identity so a safer rerun resumes the same iteration.
        stock_size = min(int(search["stock_chunk_size"]), 40)
        variant_size = min(int(search["evaluation_batch"]), 4)
        chunk_workers = min(self.workers, 10)
        config = str(REPO / self.cfg["data_configs"]["intraday" if tf in INTRADAY else "daily"])
        for offset in range(0, len(stocks), stock_size):
            chunk = stocks[offset:offset + stock_size]
            pool = te.EvalPool(chunk, config, [tf], chunk_workers, tf in INTRADAY)
            fallback = False
            try:
                for start in range(0, len(variants), variant_size):
                    batch = variants[start:start + variant_size]
                    if fallback:
                        raw, batch_errors = self._resilient_batch(tf, chunk, batch, w["start"], config)
                    else:
                        try:
                            raw, batch_errors = pool.evaluate(batch, w["start"])
                        except (EOFError, OSError):
                            pool.close(); fallback = True
                            self.log(f"{tf} worker died; switching stock chunk {offset + 1}-{offset + len(chunk)} "
                                     "to adaptive split retries")
                            raw, batch_errors = self._resilient_batch(tf, chunk, batch, w["start"], config)
                    for vid, count in batch_errors.items(): errors[vid] = errors.get(vid, 0) + count
                    for vid, values in raw.items():
                        train[vid].update(values, offset); validation[vid].update(values, offset)
            finally:
                pool.close()
            self.log(f"{tf} {phase} stock chunk {min(offset + stock_size, len(stocks))}/{len(stocks)} complete")
        out = []
        for c in candidates:
            tr, val = train[c.id].summary(trials, alpha), validation[c.id].summary(trials, alpha)
            reasons = CriticAgent(self.cfg["gates"]).review(tr, val)
            out.append({"candidate": asdict(c), "entry": entry_expression(c, tf, self.cfg["liquidity"]),
                        "exit": exit_definition(c, tf), "train": tr, "validation": val,
                        "score": val["lcb"], "critic_rejections": reasons,
                        "dsl_errors": int(errors.get(c.id, 0))})
        return out

    def run_timeframe(self, tf: str) -> dict[str, Any]:
        path, state = self._state(tf)
        if state.get("finished") and state.get("status") in ("DEVELOPMENT_CANDIDATE", "NO_ROBUST_WINNER", "NO_EVIDENCE"):
            return state
        search = self.cfg["search"]
        identifier = IdentificationAgent(self.cfg["grid"], int(search["initial_candidates"]))
        advisor = LocalLLMAdvisorAgent(self.cfg.get("local_llm") or {}, self.cfg["grid"])
        iteration_limit = min(int(search["max_iterations"]), 3)
        try:
            while state["iteration"] < iteration_limit:
                seen = set(state["evaluated"])
                llm_audit: dict[str, Any] = {"status": "NOT_REQUESTED"}
                if not seen:
                    proposals = identifier.seed()
                else:
                    ranked = sorted(state["evaluated"].values(), key=lambda x: x["score"], reverse=True)
                    current_attribution = AttributionAgent().explain(ranked)
                    owner_agent = OwnerAdvocateAgent()
                    current_advocate = owner_agent.challenge(ranked, current_attribution,
                                                              int(search["parent_candidates"]))
                    parents = owner_agent.parents(ranked, current_attribution, int(search["parent_candidates"]))
                    room = int(search["max_evaluations"]) - len(seen)
                    limit = min(int(search["batch_candidates"]), room)
                    deterministic = identifier.refine(parents, seen, limit)
                    llm_rows, llm_audit = advisor.propose(ranked, current_attribution, current_advocate, seen)
                    combined = {x.id: x for x in [*llm_rows, *deterministic] if x.id not in seen}
                    proposals = list(combined.values())[:limit]
                if not proposals or len(seen) >= int(search["max_evaluations"]):
                    state["stop_reason"] = "candidate space or evaluation budget exhausted"; break
                iteration = int(state["iteration"]) + 1
                self.log(f"{tf} iteration {iteration}: evaluating {len(proposals)} candidates on "
                         f"{len(self.exploration_stocks)} exploration stocks")
                results = self._evaluate(tf, proposals, max(len(seen) + len(proposals), 2))
                idir = self.root / tf / "iterations" / f"{iteration:02d}"
                atomic_json(idir / "proposals.json", [asdict(x) for x in proposals])
                for c, result in zip(proposals, results): state["evaluated"][c.id] = result
                all_rows = list(state["evaluated"].values())
                attribution = AttributionAgent().explain(all_rows)
                advocate = OwnerAdvocateAgent().challenge(all_rows, attribution,
                                                          int(search["parent_candidates"]))
                critique = sorted(all_rows, key=lambda x: x["score"], reverse=True)[:20]
                atomic_json(idir / "attribution.json", attribution)
                atomic_json(idir / "owner_advocate.json", advocate)
                atomic_json(idir / "local_llm_advice.json", llm_audit)
                atomic_json(idir / "critique.json", critique)
                best = max(float(x["score"]) for x in all_rows)
                if best > float(state["best_score"]) + float(search["min_improvement"]):
                    state["best_score"], state["stale_iterations"] = best, 0
                else:
                    state["stale_iterations"] += 1
                state["iteration"] = iteration
                atomic_json(path, state)
                if state["stale_iterations"] >= int(search["patience"]):
                    state["stop_reason"] = "validation score converged"; break
            ranked = sorted(state["evaluated"].values(), key=lambda x: x["score"], reverse=True)
            eligible = [x for x in ranked if not x["critic_rejections"]]
            champion = eligible[0] if eligible else (ranked[0] if ranked else None)
            if champion is None:
                state.update(status="NO_EVIDENCE", stop_reason=state.get("stop_reason", "no candidates"))
            else:
                c = Candidate(**champion["candidate"])
                w = self._windows(tf)
                self.log(f"{tf}: frozen champion; one combined train/validation/final pass on all {len(self.stocks)} stocks")
                full = self._evaluate_frozen(tf, c, champion, max(len(state["evaluated"]), 2), w)
                full_champion = {**champion, "train": full["train"], "validation": full["validation"],
                                 "score": full["validation"]["lcb"]}
                full_champion["critic_rejections"] = CriticAgent(self.cfg["gates"]).review(
                    full["train"], full["validation"])
                state["full_universe_finalists"] = [full_champion]
                atomic_json(self.root / tf / "full_universe_finalists.json", [full_champion])
                test = full["test"]
                final_rejections = CriticAgent(self.cfg["gates"]).final_review(test)
                passed = not full_champion["critic_rejections"] and not final_rejections
                state["final"] = {"candidate": full_champion, "test": test,
                                  "final_rejections": final_rejections, "passed": passed}
                state["status"] = "DEVELOPMENT_CANDIDATE" if passed else "NO_ROBUST_WINNER"
                if passed:
                    atomic_json(self.root / tf / "candidate.json", {"status": state["status"], **state["final"]})
            state["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            atomic_json(path, state)
            self._write_timeframe_outputs(tf, state)
            return state
        finally:
            pass

    def _evaluate_frozen(self, tf: str, candidate: Candidate, champion: Mapping[str, Any], trials: int,
                         windows: Mapping[str, str]) -> dict[str, Any]:
        train = WindowAccumulator(day(windows["start"]), day(windows["validation_start"]))
        validation = WindowAccumulator(day(windows["validation_start"]), day(windows["final_test_start"]))
        test = WindowAccumulator(day(windows["final_test_start"]), day(windows["final_test_end"]))
        search = self.cfg["search"]; stock_size = min(int(search["stock_chunk_size"]), 40)
        chunk_workers = min(self.workers, 10)
        config = str(REPO / self.cfg["data_configs"]["intraday" if tf in INTRADAY else "daily"])
        path = self.root / tf / "final_test_trades.csv"
        names = ["symbol", "signal_date", "net_return", "mfe", "mae", "bars_held", "exit_reason"]
        with path.open("w", newline="", encoding="utf-8") as fh:
            wr = csv.DictWriter(fh, fieldnames=names); wr.writeheader()
            for offset in range(0, len(self.stocks), stock_size):
                chunk = self.stocks[offset:offset + stock_size]
                pool = te.EvalPool(chunk, config, [tf], chunk_workers, tf in INTRADAY)
                try:
                    variant = te.Variant(candidate.id, tf, champion["entry"], champion["exit"])
                    try:
                        raw, _ = pool.evaluate([variant], windows["start"])
                    except (EOFError, OSError):
                        raw, _ = self._resilient_batch(tf, chunk, [variant], windows["start"], config)
                    values = raw.get(candidate.id)
                    train.update(values, offset); validation.update(values, offset); test.update(values, offset)
                    if values is not None:
                        days = values["day"].astype(np.int64)
                        mask = (days >= test.start) & (days < test.end)
                        for i in np.flatnonzero(mask):
                            si = int(values["stock"][i]) + offset
                            wr.writerow({"symbol": self.stocks[si], "signal_date": str(np.datetime64(int(days[i]), "D")),
                                "net_return": float(values["net"][i]), "mfe": float(values["mfe"][i]),
                                "mae": float(values["mae"][i]), "bars_held": int(values["held"][i]),
                                "exit_reason": te.EXIT_NAMES.get(int(values["reason"][i]), "other")})
                finally:
                    pool.close()
                self.log(f"{tf} frozen full-universe stock chunk "
                         f"{min(offset + stock_size, len(self.stocks))}/{len(self.stocks)} complete")
        alpha = float(self.cfg["gates"]["alpha"])
        return {"train": train.summary(trials, alpha), "validation": validation.summary(trials, alpha),
                "test": test.summary(trials, alpha)}

    def _write_timeframe_outputs(self, tf: str, state: Mapping[str, Any]) -> None:
        rows = sorted(state["evaluated"].values(), key=lambda x: x["score"], reverse=True)
        csv_path = self.root / tf / "leaderboard.csv"
        with csv_path.open("w", newline="", encoding="utf-8") as fh:
            names = ["rank", "id", "mode", "rsi_period", "pivot_strength", "touch_tolerance",
                     "price_tolerance", "rsi_delta", "confirmation", "validation_trades", "validation_avg",
                     "validation_pf", "validation_lcb", "rejections"]
            wr = csv.DictWriter(fh, fieldnames=names); wr.writeheader()
            for rank, row in enumerate(rows, 1):
                c = Candidate(**row["candidate"]); v = row["validation"]
                wr.writerow({"rank": rank, "id": c.id, "mode": c.mode, "rsi_period": c.rsi_period,
                    "pivot_strength": c.pivot_strength, "touch_tolerance": c.touch_tolerance,
                    "price_tolerance": c.price_tolerance, "rsi_delta": c.rsi_delta,
                    "confirmation": c.confirmation, "validation_trades": v["trades"],
                    "validation_avg": v["avg"], "validation_pf": v["pf"], "validation_lcb": v["lcb"],
                    "rejections": "; ".join(row["critic_rejections"])})
        final = state.get("final") or {}
        lines = [f"# EMA200 + RSI divergence agents: {tf}", "", f"Status: **{state['status']}**", "",
                 f"Iterations: {state['iteration']}; candidates tried: {len(rows)}; stop: {state.get('stop_reason', 'limit')}", "",
                 "Search used only the pre-2026-08-14 train/validation history. The frozen champion was then read once on the final test.", "",
                 "Both aggressive and confirmed modes fill no earlier than the next bar open; the aggressive mode does not claim the EMA-touch low as its fill.", ""]
        if final:
            c, test = final["candidate"]["candidate"], final["test"]
            lines += ["## Frozen champion", "", f"- Parameters: `{json.dumps(c, sort_keys=True)}`",
                      f"- Final test: {test['trades']} trades, avg {100*test['avg']:+.3f}%, PF {test['pf']:.3f}, adjusted LCB {100*test['lcb']:+.3f}%",
                      f"- Critic: {', '.join(final['final_rejections']) or 'passed configured development gates'}", ""]
        lines += ["The Owner Advocate challenged every iteration to beat the current leader, explore its strongest neighbours, and preserve both entry modes until evidence rejected one.", "",
                  "A DEVELOPMENT_CANDIDATE still requires prospective paper trading. NO_ROBUST_WINNER is a valid result; gates are not weakened to manufacture a winner."]
        (self.root / tf / "REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def run(self) -> int:
        states = {tf: self.run_timeframe(tf) for tf in self.timeframes}
        atomic_json(self.root / "summary.json", {tf: {"status": s["status"], "final": s.get("final")} for tf, s in states.items()})
        print(self.root)
        return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--stocks", default="all", help="all, a count, comma list, or @file")
    ap.add_argument("--timeframes", help="comma list; default is the config list")
    ap.add_argument("--workers", type=int, default=20)
    ap.add_argument("--name", default="ema200-rsi")
    ap.add_argument("--max-iterations", type=int)
    ap.add_argument("--dry-run", action="store_true", help="validate and print the bounded task plan only")
    a = ap.parse_args(argv)
    cfg = json.loads(a.config.read_text(encoding="utf-8"))
    tfs = [x.strip() for x in (a.timeframes.split(",") if a.timeframes else cfg["timeframes"]) if x.strip()]
    unknown = set(tfs) - set((*INTRADAY, "1d", "1w", "1mo"))
    if unknown: ap.error(f"unsupported timeframes: {sorted(unknown)}")
    if a.workers < 1 or (a.max_iterations is not None and a.max_iterations < 1): ap.error("positive workers/iterations required")
    universe = REPO / cfg["universe"]
    stocks = resolve_stocks(a.stocks, universe)
    if not stocks: ap.error("stock universe is empty")
    if a.dry_run:
        print(json.dumps({"stocks": len(stocks), "timeframes": tfs, "workers": a.workers,
                          "exploration_stocks": cfg["search"].get("exploration_stocks", len(stocks)),
                          "full_universe_frozen_champions": 1,
                          "max_iterations": min(a.max_iterations or cfg["search"]["max_iterations"], 3),
                          "max_evaluations_per_timeframe": cfg["search"]["max_evaluations"]}, indent=2))
        return 0
    return Coordinator(cfg, stocks, tfs, a.workers, a.name, a.max_iterations).run()


if __name__ == "__main__":
    raise SystemExit(main())

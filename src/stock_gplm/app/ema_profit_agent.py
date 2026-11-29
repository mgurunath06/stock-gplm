"""EMA13 x EMA20-only research agent using GPU evaluation and optional LLM hypotheses.

Every evaluated row is an existing bullish EMA13 x EMA20 crossover.  Models may only
choose causal feature subsets and bounded tree/decision parameters; they cannot replace
the crossover, see candle rows, alter outcomes, or bypass chronological validation.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import time
from pathlib import Path
from typing import Any

import numpy as np

from ..llm.registry import load_registry
from . import tune_llm as tl
from .cross_profit_model import PROJECT, atomic_json, main as run_model
from .strategy_agent import ollama_gpu_evidence

REPO = Path(__file__).resolve().parents[3]
DEFAULT_CONFIG = REPO / "config" / "research" / "ema_profit_agent.json"


def parse_reply(text: str, available: set[str], plans: set[str], limit: int) -> list[dict[str, Any]]:
    raw = tl.parse_json(text)
    rows = []
    for item in (raw.get("experiments") or [])[:limit]:
        if not isinstance(item, dict):
            continue
        features = list(dict.fromkeys(str(x) for x in item.get("features", []) if str(x) in available))
        selected_plans = list(dict.fromkeys(str(x) for x in item.get("plans", []) if str(x) in plans))
        if not 5 <= len(features) <= 50:
            continue
        tree = item.get("tree") or {}
        rows.append({"name": str(item.get("name") or "model proposal")[:60],
            "rationale": str(item.get("rationale") or "")[:500], "feature_names": features,
            "plans": selected_plans or sorted(plans),
            "tree": {"n_estimators": min(max(int(tree.get("n_estimators", 250)), 80), 600),
                     "learning_rate": min(max(float(tree.get("learning_rate", .04)), .01), .15),
                     "max_leaves": min(max(int(tree.get("max_leaves", 31)), 7), 63),
                     "l2": min(max(float(tree.get("l2", 1.0)), 0.0), 10.0), "seed": 17},
            "min_calibration_decisions": min(max(int(item.get("min_calibration_decisions", 30)), 20), 150),
            "min_calibration_profit_factor": min(max(float(item.get("min_calibration_profit_factor", 1.05)),
                                                        1.0), 1.5)})
    return rows


def feature_catalogue(base: dict[str, Any]) -> tuple[list[str], list[str]]:
    datasets = base["datasets"]
    names: set[str] = set()
    plans: set[str] = set()
    for item in datasets:
        stocks = (PROJECT / item["path"] / "stocks").glob("*.npz")
        for path in stocks:
            if path.stat().st_size <= 1000:
                continue
            with np.load(path, allow_pickle=False) as data:
                if "F" in data:
                    names.update(str(x) for x in data["fnames"].tolist())
                    plans.update(str(x) for x in data["plans"].tolist())
            if names and plans:
                break
    if not names or not plans:
        raise ValueError("owner-discover checkpoints have no usable EMA crossover rows")
    return sorted(names), sorted(plans)


def builtins(features: list[str], plans: list[str]) -> list[dict[str, Any]]:
    def group(words: tuple[str, ...]) -> list[str]:
        selected = [x for x in features if any(word in x.lower() for word in words)]
        return selected if len(selected) >= 5 else features
    common = {"plans": plans, "tree": {"n_estimators": 300, "learning_rate": .035,
              "max_leaves": 31, "l2": 2.0, "seed": 17}, "min_calibration_decisions": 30,
              "min_calibration_profit_factor": 1.10}
    return [
        {**common, "name": "all causal features", "rationale": "pooled nonlinear baseline", "feature_names": features},
        {**common, "name": "trend momentum context", "rationale": "cross quality and trend continuation",
         "feature_names": group(("ema", "slope", "rsi", "macd", "roc", "adx", "trend", "ret"))},
        {**common, "name": "price volume volatility", "rationale": "participation and executable movement",
         "feature_names": group(("volume", "rvol", "atr", "range", "body", "vwap", "bb", "vol"))},
    ]


def prompt(features: list[str], plans: list[str], count: int) -> tuple[str, str]:
    system = ("You are a quantitative research hypothesis generator. The mandatory event is a bullish EMA13 "
              "cross above EMA20 on completed NSE cash-equity bars. You may not replace that event. Propose causal "
              "feature subsets and bounded GPU tree settings. Profitability is decided only by nested chronological "
              "tests after realistic saved costs. Reply with one JSON object only.")
    user = f"""Propose {count} diverse experiments around the mandatory EMA13 x EMA20 crossover.
Available decision-time features (use exact names): {json.dumps(features)}
Execution plans (use exact names): {json.dumps(plans)}
Prefer economically coherent groups, 5-50 features, adequate samples, and strict training-tail calibration.
Do not claim any result. Output:
{{"experiments":[{{"name":"...","rationale":"...","features":["exact_name"],"plans":["exact_plan"],
"tree":{{"n_estimators":80-600,"learning_rate":0.01-0.15,"max_leaves":7-63,"l2":0-10}},
"min_calibration_decisions":20-150,"min_calibration_profit_factor":1.0-1.5}}]}}"""
    return system, user


class EMAAgent:
    def __init__(self, cfg: dict[str, Any], mode: str, allow_cloud: bool, name: str):
        self.cfg, self.mode, self.allow_cloud = cfg, mode, allow_cloud
        self.base = json.loads((REPO / cfg["base_config"]).read_text(encoding="utf-8"))
        self.features, self.plans = feature_catalogue(self.base)
        identity = {"cfg": cfg, "mode": mode, "features": self.features, "plans": self.plans}
        run_id = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:12]
        self.root = REPO / "var" / "ema-profit-agent" / f"{name}-{run_id}"
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / "state.json"
        self.state = json.loads(self.state_path.read_text(encoding="utf-8")) if self.state_path.exists() else {
            "status": "RUNNING", "experiments": {}, "hypotheses": [], "started": time.strftime("%Y-%m-%dT%H:%M:%S")}
        self.registry = load_registry(REPO / "config" / "research" / "providers.json")

    def log(self, value: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {value}"
        print(line, flush=True)
        with (self.root / "progress.log").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def hypotheses(self) -> list[dict[str, Any]]:
        if self.state["hypotheses"]:
            return self.state["hypotheses"]
        rows = builtins(self.features, self.plans)
        system, user = prompt(self.features, self.plans, int(self.cfg["proposals_per_provider"]))
        tiers = []
        if self.mode in ("local", "hybrid"):
            tiers.append("local")
        if self.mode in ("cloud", "hybrid") and self.allow_cloud:
            tiers.append("cloud")
        for tier in tiers:
            item = self.cfg[tier]
            for provider_name in item["providers"]:
                provider = self.registry.providers.get(provider_name)
                if provider is None:
                    continue
                try:
                    reply = tl.call(provider, item["model"], system, user,
                                    max_tokens=int(self.cfg["max_proposal_tokens"]),
                                    temperature=float(item["temperature"]))
                    proposed = parse_reply(reply["text"], set(self.features), set(self.plans),
                                           int(self.cfg["proposals_per_provider"]))
                    for row in proposed:
                        row.update(source=f"{provider_name}:{item['model']}", estimated_usd=reply["usd"])
                    rows.extend(proposed)
                    self.log(f"{provider_name} proposed {len(proposed)} valid EMA experiments")
                    if tier == "local":
                        self.state["local_compute_evidence"] = ollama_gpu_evidence(provider.base_url, item["model"])
                    break
                except Exception as exc:
                    self.log(f"{provider_name} proposal failed: {type(exc).__name__}: {str(exc)[:180]}")
        unique: dict[str, dict[str, Any]] = {}
        for row in rows:
            key = hashlib.sha256(json.dumps({"f": row["feature_names"], "p": row["plans"],
                                             "t": row["tree"]}, sort_keys=True).encode()).hexdigest()[:12]
            row["id"] = key
            unique.setdefault(key, row)
        self.state["hypotheses"] = list(unique.values())[: int(self.cfg["max_experiments"])]
        atomic_json(self.state_path, self.state)
        return self.state["hypotheses"]

    def experiment_config(self, row: dict[str, Any]) -> dict[str, Any]:
        cfg = copy.deepcopy(self.base)
        cfg.update(target_universe="nifty100", calibrate_decision_thresholds=True,
                   feature_names=row["feature_names"], min_calibration_decisions=row["min_calibration_decisions"],
                   min_calibration_profit_factor=row["min_calibration_profit_factor"],
                   require_positive_lower_bound=False, _agent_experiment_id=row["id"])
        cfg["tree"] = row["tree"]
        cfg["acceptance"]["min_filled"] = int(self.cfg["acceptance"]["min_filled"])
        cfg["acceptance"]["min_positive_windows"] = int(self.cfg["acceptance"]["min_positive_windows"])
        return cfg

    def find_run(self, experiment_id: str) -> Path:
        for manifest in (self.root / "runs").glob("*/manifest.json"):
            raw = json.loads(manifest.read_text(encoding="utf-8"))
            if raw.get("config", {}).get("_agent_experiment_id") == experiment_id:
                return manifest.parent
        raise FileNotFoundError(f"completed run for {experiment_id} not found")

    def run_experiment(self, row: dict[str, Any]) -> None:
        if self.state["experiments"].get(row["id"], {}).get("status") == "COMPLETE":
            return
        cfg = self.experiment_config(row)
        path = self.root / f"experiment-{row['id']}.json"
        atomic_json(path, cfg)
        self.log(f"START {row['id']} {row['name']} ({len(row['feature_names'])} features; EMA cross mandatory)")
        self.state["experiments"][row["id"]] = {"status": "RUNNING", "name": row["name"]}
        atomic_json(self.state_path, self.state)
        try:
            code = run_model(["--config", str(path), "--out", str(self.root / "runs"),
                              "--backend", "xgboost-cuda"])
            if code:
                raise RuntimeError(f"cross profit model returned {code}")
            run = self.find_run(row["id"])
            summary = json.loads((run / "pooled_summary.json").read_text(encoding="utf-8"))
            result = summary["all_universe"]
            gates = summary["gates"]
            self.state["experiments"][row["id"]] = {"status": "COMPLETE", "name": row["name"],
                "source": row.get("source", "BUILTIN"), "run": str(run), "result": result, "gates": gates,
                "passed": all(gates.values())}
            self.log(f"DONE {row['id']}: {result['net_r']:+.2f}R PF {result['profit_factor']} "
                     f"fills {result['filled']} passed={all(gates.values())}")
        except Exception as exc:
            self.state["experiments"][row["id"]] = {"status": "FAILED", "name": row["name"],
                "error": f"{type(exc).__name__}: {exc}"}
            self.log(f"FAIL {row['id']}: {type(exc).__name__}: {str(exc)[:200]}")
        atomic_json(self.state_path, self.state)

    def write_report(self) -> Path:
        complete = [x for x in self.state["experiments"].values() if x.get("status") == "COMPLETE"]
        ranked = sorted(complete, key=lambda x: (bool(x.get("passed")), float(x["result"]["net_r"])), reverse=True)
        passed = [x for x in ranked if x.get("passed")]
        status = "EMA DEVELOPMENT CANDIDATE" if passed else "NO VALIDATED EMA STRATEGY"
        lines = ["# EMA13 x EMA20 profitability agent", "", f"Status: **{status}**", "",
          "Every test row is a mandatory bullish EMA13 x EMA20 crossover. Only causal context, execution plan and "
          "training-tail-calibrated trade/skip thresholds vary. Nifty 100 is the target universe; the broader market "
          "is used only for hierarchical training support.", "",
          "These are multiple development experiments on previously inspected history. Even a pass requires frozen "
          "future paper trading; no model or API can guarantee profitability.", "",
          "| Experiment | Source | Features | Fills | Net R | PF | Positive windows | Passed |",
          "|---|---|---:|---:|---:|---:|---:|---|"]
        lookup = {x["id"]: x for x in self.state["hypotheses"]}
        for exp_id, result in sorted(self.state["experiments"].items()):
            if result.get("status") != "COMPLETE":
                lines.append(f"| {result.get('name', exp_id)} | - | - | - | - | - | - | FAILED |")
                continue
            item, met = lookup[exp_id], result["result"]
            positive = result["gates"].get("positive_windows")
            lines.append(f"| {item['name']} | {result['source']} | {len(item['feature_names'])} | {met['filled']} | "
                         f"{met['net_r']:+.3f} | {met['profit_factor']} | {positive} | {result['passed']} |")
        if ranked:
            best = ranked[0]
            lines += ["", "## Best development result", "", f"- Experiment: {best['name']}",
                      f"- Net R: {best['result']['net_r']:+.3f}; PF: {best['result']['profit_factor']}; "
                      f"fills: {best['result']['filled']}", f"- Run: `{best['run']}`"]
        path = self.root / "REPORT.md"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def run(self) -> int:
        for row in self.hypotheses():
            self.run_experiment(row)
            self.write_report()
        passed = any(x.get("passed") for x in self.state["experiments"].values())
        self.state["status"] = "EMA DEVELOPMENT CANDIDATE" if passed else "NO VALIDATED EMA STRATEGY"
        self.state["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        atomic_json(self.state_path, self.state)
        report = self.write_report()
        print(report)
        return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--mode", choices=("gpu", "local", "cloud", "hybrid"), default="hybrid")
    ap.add_argument("--allow-cloud", action="store_true")
    ap.add_argument("--name", default="ema13x20-agent")
    args = ap.parse_args(argv)
    if args.mode == "cloud" and not args.allow_cloud:
        ap.error("--mode cloud requires --allow-cloud")
    cfg = json.loads(args.config.read_text(encoding="utf-8"))
    return EMAAgent(cfg, args.mode, args.allow_cloud, args.name).run()


if __name__ == "__main__":
    raise SystemExit(main())

"""Resumable local/cloud agent for cost-aware NSE strategy research.

The agent coordinates the existing exact-library tuner and new-strategy discoverers.
LLMs propose hypotheses from aggregate TUNE facts only; deterministic backtests and
CONFIRM gates decide acceptance.  It never changes a result or promises a winner.

Owner run (local GPU-assisted Ollama first, cloud only if local finds nothing)::

    python -m stock_gplm.app.strategy_agent --mode hybrid --allow-cloud
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .discover import Discoverer
from .tune import CONFIG as TUNING_CONFIG
from .tune import Tuner

REPO = Path(__file__).resolve().parents[3]
PROJECT = Path(__file__).resolve().parents[4]
DEFAULT_CONFIG = REPO / "config" / "research" / "strategy_agent.json"


def atomic_json(path: Path, value: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def csv_list(value: str) -> list[str]:
    return [x.strip() for x in value.split(",") if x.strip()]


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:12]


def nifty100_symbols(path: Path) -> list[str]:
    with path.open(encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    symbols = [str(row.get("Symbol", "")).strip().upper() for row in rows]
    symbols = [x for x in symbols if x]
    if not 90 <= len(set(symbols)) <= 110:
        raise ValueError(f"unexpected Nifty 100 snapshot size: {len(set(symbols))}")
    return list(dict.fromkeys(symbols))


@dataclass(frozen=True)
class Task:
    key: str
    kind: str
    timeframe: str
    tier: str
    discovery_mode: str | None = None


def build_tasks(timeframes: list[str], tracks: list[str], mode: str) -> list[Task]:
    tiers = ["local"] if mode == "local" else ["cloud"] if mode == "cloud" else ["local", "cloud"]
    tasks: list[Task] = []
    for tier in tiers:
        for tf in timeframes:
            if "tune" in tracks:
                tasks.append(Task(f"{tier}:tune:{tf}", "tune", tf, tier))
            for discovery_mode, track in (("moves", "discover_moves"), ("probe", "discover_probe")):
                if track in tracks:
                    tasks.append(Task(f"{tier}:discover-{discovery_mode}:{tf}", "discover", tf, tier,
                                      discovery_mode))
    return tasks


def read_candidates(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    rows = raw.get("strategies") or []
    return [x for x in rows if isinstance(x, dict)]


def candidate_key(row: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps({"entry": row.get("entry"), "exit": row.get("exit"),
                                      "direction": row.get("direction", "long")},
                                     sort_keys=True).encode()).hexdigest()


def collect_candidates(records: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    unique: dict[str, dict[str, Any]] = {}
    for task, record in records.items():
        for item in read_candidates(Path(str(record.get("candidates", "")))):
            row = dict(item)
            row["agent_task"] = task
            unique.setdefault(candidate_key(row), row)
    return list(unique.values())


def ollama_gpu_evidence(base_url: str, model: str) -> dict[str, Any]:
    """Read Ollama's local process inventory after a call; no model is downloaded or started here."""
    try:
        with urllib.request.urlopen(base_url.rstrip("/") + "/api/ps", timeout=10) as response:  # noqa: S310
            raw = json.loads(response.read(1024 * 1024))
        rows = raw.get("models") or []
        hit = next((r for r in rows if r.get("name") == model or r.get("model") == model), None)
        if hit is None:
            return {"verified": False, "reason": f"{model} not resident after call"}
        size, vram = int(hit.get("size", 0)), int(hit.get("size_vram", 0))
        return {"verified": vram > 0, "model": model, "size_bytes": size, "vram_bytes": vram,
                "vram_share": round(vram / size, 4) if size else None,
                "processor": "GPU_ASSISTED" if vram > 0 else "CPU_ONLY"}
    except Exception as exc:  # evidence failure is reported, never hidden
        return {"verified": False, "reason": f"{type(exc).__name__}: {str(exc)[:160]}"}


class Agent:
    def __init__(self, cfg: dict[str, Any], *, mode: str, timeframes: list[str], tracks: list[str],
                 stocks: str | None, strategies: list[str] | None, workers: int, allow_cloud: bool, name: str):
        self.cfg, self.mode, self.timeframes, self.tracks = cfg, mode, timeframes, tracks
        self.stocks, self.strategies, self.workers, self.allow_cloud = stocks, strategies, workers, allow_cloud
        identity = {"config": cfg, "mode": mode, "timeframes": timeframes, "tracks": tracks,
                    "stocks": stocks, "strategies": strategies}
        self.run_id = fingerprint(identity)
        self.root = REPO / "var" / "strategy-agent" / f"{name}-{self.run_id}"
        self.root.mkdir(parents=True, exist_ok=True)
        if stocks and stocks.lower() == "nifty100":
            source = PROJECT / "data" / "reference" / "nifty-constituents" / "ind_nifty100list.csv"
            symbols = nifty100_symbols(source)
            derived = self.root / "nifty100-symbols.txt"
            derived.write_text("\n".join(symbols) + "\n", encoding="utf-8")
            self.stocks = "@" + str(derived)
            atomic_json(self.root / "universe.json", {"name": "Nifty 100", "symbols": symbols,
                "source": str(source), "membership_basis": "current snapshot; historical membership unverified",
                "count": len(symbols)})
        self.state_path = self.root / "state.json"
        self.state = (json.loads(self.state_path.read_text(encoding="utf-8")) if self.state_path.is_file()
                      else {"run_id": self.run_id, "tasks": {}, "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
                            "status": "RUNNING", "estimated_cloud_usd": 0.0})
        tuning_path = Path(cfg.get("tuning_config", TUNING_CONFIG))
        if not tuning_path.is_absolute():
            tuning_path = REPO / tuning_path
        self.tuning_cfg = json.loads(tuning_path.read_text(encoding="utf-8"))
        self.tasks = build_tasks(timeframes, tracks, mode)

    def log(self, message: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {message}"
        print(line, flush=True)
        with (self.root / "progress.log").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def save(self) -> None:
        atomic_json(self.state_path, self.state)

    def accepted(self) -> list[dict[str, Any]]:
        return collect_candidates(self.state["tasks"])

    def provider_settings(self, tier: str) -> tuple[list[str], str, int, int, float]:
        p = self.cfg[tier]
        return list(p["providers"]), str(p["model"]), int(p["rounds"]), int(p["ideas"]), float(p["temperature"])

    def should_run(self, task: Task) -> bool:
        old = self.state["tasks"].get(task.key, {})
        if old.get("status") == "COMPLETE":
            return False
        if task.tier == "cloud":
            if not self.allow_cloud:
                self.state["tasks"][task.key] = {"status": "SKIPPED", "reason": "--allow-cloud not supplied"}
                self.save()
                return False
            if self.mode == "hybrid" and len(self.accepted()) >= int(self.cfg["stop_after_candidates"]):
                self.state["tasks"][task.key] = {"status": "SKIPPED",
                    "reason": "local research already met stop_after_candidates"}
                self.save()
                return False
            if float(self.state["estimated_cloud_usd"]) >= float(self.cfg["max_cloud_usd"]):
                self.state["tasks"][task.key] = {"status": "SKIPPED", "reason": "agent cloud budget reached"}
                self.save()
                return False
        return True

    def run_tune(self, task: Task) -> dict[str, Any]:
        providers, model, rounds, ideas, temp = self.provider_settings(task.tier)
        name = f"agent-{self.run_id}-tune-{task.timeframe}"
        cfg = json.loads(json.dumps(self.tuning_cfg))
        if task.tier == "cloud":
            cfg["api"]["max_usd"] = min(float(cfg["api"]["max_usd"]),
                                           float(self.cfg["max_cloud_usd"]) -
                                           float(self.state["estimated_cloud_usd"]))
        tuner = Tuner(task.timeframe, name, cfg, self.stocks, self.workers, self.cfg.get("strategy_limit"),
                      self.strategies)
        try:
            tuner.baseline()
            phase = "local" if task.tier == "local" else "api"
            tuner.rounds(phase, providers, model, rounds, ideas, temp)
            report = tuner.write_report()
            spent = float(tuner.state.get("usd", 0.0))
            return {"status": "COMPLETE", "report": str(report),
                    "candidates": str(tuner.root / "candidates.json"), "provider": providers,
                    "model": model, "estimated_usd": spent}
        finally:
            tuner.close()

    def run_discover(self, task: Task) -> dict[str, Any]:
        providers, model, rounds, ideas, temp = self.provider_settings(task.tier)
        suffix = f"{task.tier}-{task.discovery_mode}-{task.timeframe}"
        name = f"agent-{self.run_id}-{suffix}"
        cfg = json.loads(json.dumps(self.tuning_cfg))
        cfg.setdefault("discover", {})["rounds"] = rounds
        cfg["discover"]["ideas"] = ideas
        cfg["discover"]["temperature"] = temp
        if task.discovery_mode == "moves":
            from .discover_moves import MoveDiscoverer
            discoverer = MoveDiscoverer(task.timeframe, name, cfg, self.stocks, self.workers)
        else:
            discoverer = Discoverer(task.timeframe, name, cfg, self.stocks, self.workers)
        try:
            discoverer.facts()
            discoverer.run_rounds(providers, model)
            discoverer.sweep_best()
            report = discoverer.write_report()
            spent = float(discoverer.state.get("usd", 0.0))
            return {"status": "COMPLETE", "report": str(report),
                    "candidates": str(discoverer.root / "candidates.json"), "provider": providers,
                    "model": model, "estimated_usd": spent}
        finally:
            discoverer.close()

    def run_task(self, task: Task) -> None:
        if not self.should_run(task):
            return
        self.log(f"START {task.key}")
        self.state["tasks"][task.key] = {"status": "RUNNING", "started": time.strftime("%Y-%m-%dT%H:%M:%S")}
        self.save()
        try:
            result = self.run_tune(task) if task.kind == "tune" else self.run_discover(task)
            if task.tier == "local":
                provider = self.cfg["local"]["providers"][0]
                p = self._registry_provider(provider)
                result["local_compute_evidence"] = ollama_gpu_evidence(p["base_url"], result["model"])
            else:
                # Tuner/discoverer state is cumulative within its own directory. Count only as an estimate.
                self.state["estimated_cloud_usd"] = round(float(self.state["estimated_cloud_usd"])
                                                            + float(result.get("estimated_usd", 0.0)), 5)
            result["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            self.state["tasks"][task.key] = result
            self.save()
            self.log(f"DONE  {task.key}: {len(read_candidates(Path(result['candidates'])))} candidates")
        except Exception as exc:  # one provider/track failure must not erase completed research
            self.state["tasks"][task.key] = {"status": "FAILED", "error": f"{type(exc).__name__}: {exc}",
                                               "finished": time.strftime("%Y-%m-%dT%H:%M:%S")}
            self.save()
            self.log(f"FAIL  {task.key}: {type(exc).__name__}: {str(exc)[:240]}")

    def _registry_provider(self, name: str) -> dict[str, Any]:
        path = REPO / "config" / "research" / "providers.json"
        return json.loads(path.read_text(encoding="utf-8"))["providers"][name]

    def write_report(self) -> Path:
        candidates = self.accepted()
        failed = [k for k, v in self.state["tasks"].items() if v.get("status") == "FAILED"]
        complete = [k for k, v in self.state["tasks"].items() if v.get("status") == "COMPLETE"]
        local_evidence = [v.get("local_compute_evidence") for v in self.state["tasks"].values()
                          if v.get("local_compute_evidence")]
        status = "DEVELOPMENT_CANDIDATES" if candidates else "NO VALIDATED STRATEGY"
        lines = ["# Autonomous strategy research agent", "", f"Status: **{status}**", "",
                 "LLM output proposed hypotheses only. Costs, chronological TUNE/CONFIRM evaluation and gates "
                 "determined every result. CONFIRM history has been inspected before; accepted items are development "
                 "candidates for frozen paper trading, not live-trading approval.", "",
                 f"Completed tasks: {len(complete)}; failed tasks: {len(failed)}; unique candidates: {len(candidates)}; "
                 f"estimated cloud spend: ${float(self.state['estimated_cloud_usd']):.3f}.", "",
                 "## Compute evidence", ""]
        if local_evidence:
            for evidence in local_evidence:
                lines.append(f"- `{evidence.get('model', '?')}`: {evidence.get('processor', 'UNVERIFIED')}, "
                             f"VRAM {evidence.get('vram_bytes', 0):,} bytes; verified={evidence.get('verified')}.")
        else:
            lines.append("- No local model task completed.")
        lines += ["", "## Tasks", "", "| Task | Status | Candidates/report or error |", "|---|---|---|"]
        for key, row in self.state["tasks"].items():
            count = len(read_candidates(Path(row["candidates"]))) if row.get("candidates") else 0
            detail = f"{count}; {row.get('report', '')}" if row.get("status") == "COMPLETE" else row.get("reason") or row.get("error", "")
            lines.append(f"| {key} | {row.get('status')} | {str(detail).replace('|', '/')[:300]} |")
        lines += ["", "## Accepted development candidates", ""]
        if not candidates:
            lines.append("No candidate passed the configured CONFIRM gates. Do not weaken gates merely to manufacture a pass.")
        for item in candidates:
            ev = item.get("evidence_tuning") or {}
            confirm = ev.get("confirm") or {}
            lines += [f"### {item.get('name', item.get('id', 'candidate'))}", "",
                      f"- ID: `{item.get('id', '')}`; task: `{item.get('agent_task')}`",
                      f"- Direction: {item.get('direction', 'long')}; bucket: {ev.get('bucket', 'unknown')}",
                      f"- CONFIRM trades: {confirm.get('trades')}; average: {confirm.get('avg_w')}; "
                      f"PF: {confirm.get('pf_w')}; positive periods: {confirm.get('periods_pos')}/{confirm.get('periods')}",
                      f"- Entry: `{item.get('entry', '')}`", ""]
        path = self.root / "REPORT.md"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        atomic_json(self.root / "candidates.json", {"status": status, "strategies": candidates})
        return path

    def run(self) -> int:
        for task in self.tasks:
            self.run_task(task)
            self.write_report()
        candidates = self.accepted()
        self.state["status"] = "DEVELOPMENT_CANDIDATES" if candidates else "NO VALIDATED STRATEGY"
        self.state["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.save()
        report = self.write_report()
        self.log(f"FINAL {self.state['status']}: {report}")
        print(report)
        return 0 if any(x.get("status") == "COMPLETE" for x in self.state["tasks"].values()) else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--mode", choices=("local", "cloud", "hybrid"), default="hybrid")
    ap.add_argument("--timeframes", help="comma list; default from config")
    ap.add_argument("--tracks", help="comma list: tune,discover_moves,discover_probe")
    ap.add_argument("--stocks", help="stock count, @file, or nifty100; default per-timeframe tuning config")
    ap.add_argument("--strategies", help="optional comma list of exact library strategy IDs to tune")
    ap.add_argument("--workers", type=int)
    ap.add_argument("--allow-cloud", action="store_true", help="authorize configured paid API calls within cap")
    ap.add_argument("--name", default="profit-agent")
    args = ap.parse_args(argv)
    cfg = json.loads(args.config.read_text(encoding="utf-8"))
    timeframes = csv_list(args.timeframes) if args.timeframes else list(cfg["timeframes"])
    tracks = csv_list(args.tracks) if args.tracks else list(cfg["tracks"])
    bad_tf = set(timeframes) - set(cfg["timeframes"])
    bad_tracks = set(tracks) - {"tune", "discover_moves", "discover_probe"}
    if bad_tf or bad_tracks:
        ap.error(f"unsupported timeframes={sorted(bad_tf)} tracks={sorted(bad_tracks)}")
    if args.mode == "cloud" and not args.allow_cloud:
        ap.error("--mode cloud requires --allow-cloud")
    agent = Agent(cfg, mode=args.mode, timeframes=timeframes, tracks=tracks, stocks=args.stocks,
                  strategies=csv_list(args.strategies) if args.strategies else None,
                  workers=args.workers or int(cfg["workers"]), allow_cloud=args.allow_cloud, name=args.name)
    return agent.run()


if __name__ == "__main__":
    raise SystemExit(main())

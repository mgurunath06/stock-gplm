"""Stock/timeframe-specific crossover scenarios, with explicitly attributed borrowing.

Consumes owner_discover checkpoints. No Ollama, downloads or candle replays.
"""
from __future__ import annotations

import argparse
import csv
import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import numpy as np

from .owner_discover import Data, Search, rule_mask

ROOT = Path(__file__).resolve().parents[4]


def upside_distribution(values: np.ndarray) -> dict[str, Any]:
    x = values[np.isfinite(values)]
    names = ['min', 'p10', 'p25', 'median', 'p75', 'p90', 'p95', 'max']
    return {"n": len(x), **dict(zip(names, map(float, np.quantile(x, [0, .1, .25, .5, .75, .9, .95, 1]))))} if len(x) else {"n": 0}


def win_labels(d: Data, horizon: int, threshold: float, unit: str) -> Data:
    """Relabel a view, never edit the source checkpoint or infer price-path ordering."""
    result = copy.copy(d)
    values = d.MV[:, horizon, 0 if unit == 'atr' else 2]
    if unit == 'percent':
        values = values * 100
    result.bucket = np.where(np.isfinite(values), np.where(values >= threshold, 2, 0), -1)
    return result


def stats(d: Data, mask: np.ndarray, horizon: int) -> dict[str, Any]:
    valid = mask & (d.bucket >= 0)
    b = d.bucket[valid]
    n = len(b)
    return {"n": n, "big": int((b == 2).sum()), "small": int((b == 1).sum()),
            "failed": int((b == 0).sum()), "big_rate": float((b == 2).mean()) if n else None,
            "mfe_atr": float(np.nanmedian(d.MV[valid, horizon, 0])) if n else None}


def known(d: Data, cutoff: int, horizon: int) -> np.ndarray:
    return ((d.dec_ns < cutoff) & (d.known_ns[:, horizon] > 0)
            & (d.known_ns[:, horizon] < cutoff) & (d.bucket >= 0))


def nearest_peers(d: Data, sym: str, sectors: dict[str, str], past: np.ndarray, limit: int) -> list[str]:
    """Historical median volatility and volume characteristics; no outcome-based peer selection."""
    sector = sectors.get(sym)
    if not sector:
        return []
    peers = sorted(s for s in np.unique(d.sym) if s != sym and sectors.get(s) == sector)
    names = [x for x in ("atr_pct", "rvol", "bb_width", "slope13") if x in d.fnames]
    if not names or not (past & (d.sym == sym)).any():
        return []
    cols = [d.fnames.index(x) for x in names]
    symbols = [sym] + [s for s in peers if (past & (d.sym == s)).sum() >= 10]
    profiles = np.array([np.nanmedian(d.F[past & (d.sym == s)][:, cols], axis=0) for s in symbols])
    scale = np.nanstd(profiles, axis=0)
    scale[scale < 1e-8] = 1
    distance = np.nanmean(((profiles - profiles[0]) / scale) ** 2, axis=1)
    return [symbols[i] for i in np.argsort(distance[1:]) + 1 if np.isfinite(distance[i])][:limit]


def source_for(datasets: dict[int, Data], tf: int, sym: str, sectors: dict[str, str], cutoff: int,
               minimum: int, horizon: int, peer_count: int) -> tuple[int, np.ndarray, str] | None:
    d = datasets[tf]
    past = known(d, cutoff, horizon)
    own = past & (d.sym == sym)
    if own.sum() >= minimum:
        return tf, own, "OWN"
    peers = nearest_peers(d, sym, sectors, past, peer_count)
    pooled = past & np.isin(d.sym, [sym] + peers)
    if peers and pooled.sum() >= minimum:
        return tf, pooled, "BORROWED_SECTOR"
    for neighbour in sorted((t for t in datasets if t != tf), key=lambda t: (abs(np.log(t / tf)), t)):
        other = datasets[neighbour]
        mask = known(other, cutoff, horizon) & (other.sym == sym)
        if mask.sum() >= minimum:
            return neighbour, mask, "BORROWED_TIMEFRAME"
    return None


def plan_stats(d: Data, mask: np.ndarray, p: int, cutoff: int | None = None) -> dict[str, Any]:
    valid = mask & np.isfinite(d.R[:, p]) & (d.open_end[:, p] == 0)
    if cutoff is not None:
        valid &= (d.close_ns[:, p] > 0) & (d.close_ns[:, p] < cutoff)
    r = d.R[valid, p].astype(float)
    filled = d.filled[valid, p] > 0
    return {"eligible": int(valid.sum()), "filled": int(filled.sum()),
            "unresolved_or_ineligible": int(mask.sum() - valid.sum()),
            "total_r": float(r.sum()), "net_r_per_eligible": float(r.mean()) if len(r) else None,
            "net_r_per_trade": float(r.sum() / filled.sum()) if filled.sum() else None,
            "standard_error": float(r.std(ddof=1) / np.sqrt(len(r))) if len(r) > 1 else None}


def analyse(datasets: dict[int, Data], tf: int, sym: str, sectors: dict[str, str],
            start: int, end: int, args: argparse.Namespace, engine: Search) -> dict[str, Any]:
    target = datasets[tf]
    hi = target.horizons.index(args.horizon)
    source = source_for(datasets, tf, sym, sectors, start, args.min_history, hi, args.peers)
    test = (target.sym == sym) & (target.dec_ns >= start) & (target.dec_ns < end)
    result: dict[str, Any] = {"symbol": sym, "target_minutes": tf, "start_ns": start,
                              "test_crosses": int(test.sum()), "scenarios": []}
    if source is None:
        return {**result, "status": "INSUFFICIENT_HISTORY"}
    source_tf, train, status = source
    d = datasets[source_tf]
    unit = getattr(args, 'win_unit', 'atr')
    manual = getattr(args, 'win_threshold', None)
    # Use target-stock past labels to define its win; borrow the source distribution only when too sparse.
    target_past = known(target, start, hi) & (target.sym == sym)
    local = target_past.sum() >= 12
    reference, reference_mask = (target, target_past) if local else (d, train)
    values = reference.MV[reference_mask, hi, 0 if unit == 'atr' else 2]
    values = values * (100 if unit == 'percent' else 1)
    distribution = upside_distribution(values)
    if not distribution['n']:
        return {**result, 'status': 'NO_KNOWN_UPSIDE'}
    threshold = float(manual) if manual is not None else max(float(np.quantile(values[np.isfinite(values)],
        getattr(args, 'win_quantile', .75))), 1e-6)
    d = win_labels(d, hi, threshold, unit)
    target = win_labels(target, hi, threshold, unit)
    result['win_definition'] = {'threshold': threshold, 'unit': unit, 'horizon_bars': args.horizon,
        'method': 'USER' if manual is not None else 'TRAINING_QUANTILE',
        'distribution_source': 'TARGET_PAST' if local else 'BORROWED_PAST',
        'past_upside_distribution': distribution,
        'meaning': 'Maximum excursion from next open; not stop-before-target or net profitability'}
    # The same catalogue is required; timeframe-specific features are omitted on transfers.
    excluded = {"tod", "tod_bar", "bars_since_cross", "pull_len"} if source_tf != tf else set()
    names = sorted(set(d.fnames) & set(target.fnames) - excluded)
    X = d.F[:, [d.fnames.index(n) for n in names]]
    Y = target.F[:, [target.fnames.index(n) for n in names]]
    binary = {j for j in range(len(names)) if np.isin(X[train, j][np.isfinite(X[train, j])], [0, 1]).all()}
    rules, tried = engine.beam(X[train], binary, "move", y=(d.bucket[train] == 2).astype(float),
                             w=np.ones(int(train.sum())))
    result.update(status=status, source_minutes=source_tf, source_symbols=np.unique(d.sym[train]).tolist(),
                  training_n=int(train.sum()), trials=tried, target_baseline=stats(target, test, hi))
    base = stats(d, train, hi)
    seen: list[np.ndarray] = []
    for rule in rules:
        conds = rule["conds"]
        match = train & rule_mask(X, conds)
        st = stats(d, match, hi)
        if st["big_rate"] is None or st["big_rate"] <= base["big_rate"]:
            continue
        if any((match & old).sum() / max((match | old).sum(), 1) > .85 for old in seen):
            continue
        seen.append(match)
        selected = test & rule_mask(Y, conds)
        alternatives = {plan: plan_stats(d, match, p, start) for p, plan in enumerate(d.plans)}
        supported = [(v["net_r_per_eligible"] - (v["standard_error"] or 0), plan)
                     for plan, v in alternatives.items() if v["filled"] >= args.min_plan
                     and v["standard_error"] is not None]
        score, plan = max(supported, default=(0, "SKIP"))
        if score <= 0:
            plan = "SKIP"
        scenario: dict[str, Any] = {
            "rule": " AND ".join(f"{names[j]} {op} {v:.6g}" for j, op, v in conds),
            "conditions": [[names[j], op, v] for j, op, v in conds],
            "source_baseline": base, "source_match": st,
            "source_nonmatch": stats(d, train & ~rule_mask(X, conds), hi),
            "target_match": stats(target, selected, hi), "plan": plan,
            "plan_training_comparison": alternatives, "confidence": "EXPLORATORY" if status == "OWN" else
                "LOW: borrowed; target confirmation required", "ablations": [], "examples": []}
        for drop, (j, _, _) in enumerate(conds):
            reduced = [c for k, c in enumerate(conds) if k != drop]
            scenario["ablations"].append({"removed": names[j], "target": stats(target, test & rule_mask(Y, reduced), hi)})
        if plan != "SKIP" and plan in target.plans:
            p = target.plans.index(plan)
            scenario["trade"] = plan_stats(target, selected, p)
            scenario["fixed_plan_baseline"] = plan_stats(target, test, p)
        for i in np.flatnonzero(selected)[:6]:
            scenario["examples"].append({"cross_ist": str(target.times[i]), "bucket": int(target.bucket[i]),
                "execution": target.details.get((sym, int(target.t[i]), plan))})
        result["scenarios"].append(scenario)
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dataset", action="append", help="timeframe minutes=owner_discover report directory")
    ap.add_argument("--symbols", default="all", help="all or comma-separated target stocks; peers remain available")
    ap.add_argument("--sectors", type=Path, default=ROOT / "data/reference/nifty-constituents/ind_niftytotalmarket_list.csv")
    ap.add_argument("--out", type=Path, default=Path("var/cross-scenarios"))
    ap.add_argument("--test-start", default="2026-08-14")
    ap.add_argument("--horizon", type=int, choices=[26], default=26,
                    help="Saved bucket labels are for the 26-bar primary horizon only")
    ap.add_argument("--min-history", type=int, default=60)
    ap.add_argument("--min-plan", type=int, default=12)
    ap.add_argument("--peers", type=int, default=5)
    ap.add_argument('--win-threshold', type=float, help='User-defined upside win threshold; otherwise learn from past')
    ap.add_argument('--win-unit', choices=['atr', 'percent'], default='atr')
    ap.add_argument('--win-quantile', type=float, default=.75, help='Automatic training-only upside quantile')
    ap.add_argument('--overview-only', action='store_true', help='Write descriptive upside distributions without discovery')
    ap.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    a = ap.parse_args(argv)
    if not 0 < a.win_quantile < 1 or (a.win_threshold is not None and a.win_threshold <= 0):
        ap.error('Win quantile must be between 0 and 1; threshold must be positive')
    if a.min_history < 12 or a.min_plan < 2 or a.peers < 1:
        ap.error("min-history >=12, min-plan >=2 and peers >=1 are required")
    specs = a.dataset or [f"15={ROOT / 'state/reports/tuning/owner-discover-15m-pool2335'}"]
    datasets: dict[int, Data] = {}
    fingerprints = []
    for spec in specs:
        tf, path = spec.split("=", 1)
        files = sorted((Path(path) / "stocks").glob("*.npz"))
        if not files:
            raise ValueError(f"No checkpoints in {path}")
        d = Data(files)
        if not d.ok or a.horizon not in d.horizons:
            raise ValueError(f"No usable crosses or horizon {a.horizon}: {path}")
        if datasets and d.horizons != next(iter(datasets.values())).horizons:
            raise ValueError("Datasets must have matching horizon ordering")
        datasets[int(tf)] = d
        for f in files:
            fingerprints.append((str(f.resolve()), hashlib.sha256(f.read_bytes()).hexdigest()))
    with a.sectors.open(encoding="utf-8-sig") as fh:
        sectors = {r["Symbol"]: r["Industry"] for r in csv.DictReader(fh)}
    params = {k: str(v) if isinstance(v, Path) else v for k, v in vars(a).items()}
    digest = hashlib.sha256(json.dumps([params, fingerprints, sectors,
        hashlib.sha256(Path(__file__).read_bytes()).hexdigest()], sort_keys=True).encode()).hexdigest()[:16]
    out = a.out / digest
    out.mkdir(parents=True, exist_ok=True)
    overview = []
    for tf, d in datasets.items():
        hi = d.horizons.index(a.horizon)
        targets = sorted(np.unique(d.sym)) if a.symbols == 'all' else a.symbols.upper().split(',')
        for sym in targets:
            mask = d.sym == sym
            for unit, col, factor in [('atr', 0, 1), ('percent', 2, 100)]:
                overview.append({'symbol': str(sym), 'timeframe_minutes': tf, 'unit': unit,
                    **upside_distribution(d.MV[mask, hi, col] * factor)})
    with (out / 'upside_distribution.csv').open('w', newline='', encoding='utf-8') as fh:
        writer = csv.DictWriter(fh, fieldnames=['symbol', 'timeframe_minutes', 'unit', 'n',
            'min', 'p10', 'p25', 'median', 'p75', 'p90', 'p95', 'max'])
        writer.writeheader()
        writer.writerows(overview)
    if a.overview_only:
        print(out / 'upside_distribution.csv')
        return 0
    (out / "manifest.json").write_text(json.dumps({"parameters": params, "inputs": fingerprints,
        "sector_snapshot": str(a.sectors), "warning": "Static sector snapshot; historical membership unverified. "
        "Reused historical months are development evidence, not untouched confirmation."}, indent=2), encoding="utf-8")
    sc = {"quantiles": [.2, .4, .6, .8], "max_depth": 3, "top_singles": 12, "top_pairs": 12,
          "keep": 8, "min_support_move": 12, "min_support_trade": a.min_plan, "max_frac": .8, "z_select": 1.5}
    engine = Search(sc, a.device)
    start = int(np.datetime64(a.test_start, "ns").astype(np.int64)) - 330 * 60 * 10**9
    results = []
    for tf, d in sorted(datasets.items()):
        targets = sorted(np.unique(d.sym)) if a.symbols == "all" else a.symbols.upper().split(",")
        boundaries = sorted({start} | {int(np.datetime64(str(m) + "-01", "ns").astype(np.int64))
                           - 330 * 60 * 10**9 for m in np.unique(d.month)
                           if str(m) > a.test_start[:7]} | {int(d.dec_ns.max()) + 1})
        for sym in targets:
            for begin, end in zip(boundaries[:-1], boundaries[1:]):
                file = out / f"{tf}-{hashlib.sha256(sym.encode()).hexdigest()[:12]}-{begin}.json"
                if file.exists():
                    result = json.loads(file.read_text(encoding="utf-8"))
                else:
                    result = analyse(datasets, tf, sym, sectors, begin, end, a, engine)
                    tmp = file.with_suffix(".tmp")
                    tmp.write_text(json.dumps(result, indent=2, allow_nan=False), encoding="utf-8")
                    tmp.replace(file)
                results.append(result)
            print(f"{sym} {tf}m complete", flush=True)
    md = ["# Crossover scenarios", "", "Exploratory associations, not causal explanations or validated profitable rules.",
          "Win = maximum upside >= user threshold, or a training-only upside quantile (default 75th percentile). "
          "This is a move label, not a net-profit or stop-ordering claim. Each window freezes its threshold.",
          "Only labels known before each cutoff enter training. Borrowed sources are explicitly listed in JSON.", "",
          "| Stock | TF | Cutoff UTC ns | Source | Rule | Target BIG / known | Plan | Target net R |",
          "|---|---|---|---|---|---|---|---|"]
    for r in results:
        if 'win_definition' in r:
            w = r['win_definition']
            md.append(f"\n{r['symbol']} {r['target_minutes']}m cutoff {r['start_ns']}: "
                      f"win >= {w['threshold']:.4g} {w['unit']} ({w['method']}, {w['distribution_source']}).\n")
        if not r["scenarios"]:
            md.append(f"| {r['symbol']} | {r['target_minutes']} | {r['start_ns']} | {r['status']} | No supported scenario | | | |")
        for s in r["scenarios"]:
            st = s["target_match"]
            md.append(f"| {r['symbol']} | {r['target_minutes']} | {r['start_ns']} | {r['status']} {r.get('source_minutes')}m | "
                      f"{s['rule']} | {st['big']}/{st['n']} | {s['plan'].replace('|', '/')} | "
                      f"{s.get('trade', {}).get('total_r', 0):+.3f} |")
    md += ["", "Window JSON files contain winner/failure counts, nonmatching controls, all training plan outcomes, "
           "later fixed-plan baselines, drop-one-condition tests and IST examples. Rules overlap; do not sum their returns. "
           "SKIP means no plan had enough positive training evidence. Missing outcomes are reported, never replaced by wins."]
    (out / "REPORT.md").write_text("\n".join(md), encoding="utf-8")
    print(out / "REPORT.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

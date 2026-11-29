"""Hierarchical pooled profitability model for bullish EMA13 x EMA20 crosses.

Consumes ``owner_discover`` per-stock checkpoints.  It never replays candles, and it
never uses a test outcome to select a plan.  Each chronological window is an atomic,
resumable checkpoint containing one frozen TRADE/SKIP decision per crossover.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import numpy as np

from .owner_discover import Data

REPO = Path(__file__).resolve().parents[3]
PROJECT = Path(__file__).resolve().parents[4]
NS_MINUTE = 60 * 1_000_000_000


def ist_ns(value: str) -> int:
    """Naive ISO input is IST; checkpoints store UTC nanoseconds."""
    return int(np.datetime64(value, "ns").astype(np.int64)) - 330 * NS_MINUTE


def json_safe(value: Any) -> Any:
    if isinstance(value, (np.integer, np.floating)):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, np.ndarray):
        return [json_safe(x) for x in value.tolist()]
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(x) for x in value]
    return value


def atomic_json(path: Path, value: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(json_safe(value), indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


@dataclass
class Pool:
    """Aligned owner-discover checkpoints across one or more causal timeframes."""

    F: np.ndarray
    fnames: list[str]
    sym: np.ndarray
    sector: np.ndarray
    tf: np.ndarray
    dec_ns: np.ndarray
    times: np.ndarray
    t: np.ndarray
    R: np.ndarray
    filled: np.ndarray
    close_ns: np.ndarray
    open_end: np.ndarray
    plans: list[str]
    move_mfe_atr: np.ndarray
    move_mae_atr: np.ndarray
    details: list[dict[tuple[str, int, str], list[Any]]]

    @property
    def n(self) -> int:
        return len(self.sym)


def build_pool(datasets: dict[int, Data], sectors: dict[str, str], horizon: int = 26) -> Pool:
    names = sorted({name for d in datasets.values() for name in d.fnames})
    plans = next(iter(datasets.values())).plans
    fields: dict[str, list[np.ndarray]] = {k: [] for k in
        ("F", "sym", "sector", "tf", "dec_ns", "times", "t", "R", "filled", "close_ns", "open_end",
         "move_mfe_atr", "move_mae_atr")}
    details: list[dict[tuple[str, int, str], list[Any]]] = []
    for tf, d in sorted(datasets.items()):
        if d.plans != plans:
            raise ValueError("datasets have different plan catalogues")
        if horizon not in d.horizons:
            raise ValueError(f"horizon {horizon} is absent from {tf}m checkpoints")
        aligned = np.full((d.n, len(names)), np.nan, np.float32)
        for old, name in enumerate(d.fnames):
            aligned[:, names.index(name)] = d.F[:, old]
        hi = d.horizons.index(horizon)
        fields["F"].append(aligned)
        fields["sym"].append(d.sym.astype(str))
        fields["sector"].append(np.array([sectors.get(str(s), "UNKNOWN") for s in d.sym]))
        fields["tf"].append(np.full(d.n, tf, np.int16))
        for key in ("dec_ns", "times", "t", "R", "filled", "close_ns", "open_end"):
            fields[key].append(getattr(d, key))
        fields["move_mfe_atr"].append(d.MV[:, hi, d.mv_names.index("mfe_atr")])
        fields["move_mae_atr"].append(d.MV[:, hi, d.mv_names.index("mae_atr")])
        details.append(d.details)
    cat = {k: np.concatenate(v) for k, v in fields.items()}
    order = np.lexsort((cat["sym"], cat["tf"], cat["dec_ns"]))
    return Pool(**{k: v[order] for k, v in cat.items()}, fnames=names, plans=plans, details=details)


def known_plan_mask(pool: Pool, plan: int, cutoff_ns: int, embargo_bars: int) -> np.ndarray:
    embargo = pool.tf.astype(np.int64) * int(embargo_bars) * NS_MINUTE
    return ((pool.dec_ns < cutoff_ns - embargo) & (pool.close_ns[:, plan] > 0)
            & (pool.close_ns[:, plan] < cutoff_ns - embargo) & (pool.open_end[:, plan] == 0)
            & np.isfinite(pool.R[:, plan]))


def _weighted(values: np.ndarray, prior: float, strength: float) -> float:
    return float((values.sum() + prior * strength) / (len(values) + strength))


class Hierarchy:
    """Training-only empirical context and explicit stock/sector/timeframe fallback."""

    def __init__(self, minimums: dict[str, int], strength: float):
        self.minimums, self.strength = minimums, strength
        self.global_mean = 0.0
        self.global_pos = 0.5
        self.tables: dict[str, dict[tuple[Any, ...], tuple[int, float, float, float]]] = {}

    def fit(self, pool: Pool, mask: np.ndarray, y: np.ndarray) -> "Hierarchy":
        vals = y[mask].astype(float)
        self.global_mean = float(vals.mean()) if len(vals) else 0.0
        self.global_pos = float((vals > 0).mean()) if len(vals) else 0.5
        specs = {
            "STOCK_TIMEFRAME": (pool.sym, pool.tf),
            "SECTOR_TIMEFRAME": (pool.sector, pool.tf),
            "STOCK_NEAR_TIMEFRAME": (pool.sym,),
            "POOLED_MARKET": (),
        }
        for source, columns in specs.items():
            table: dict[tuple[Any, ...], tuple[int, float, float, float]] = {}
            keys = [tuple(col[i].item() if hasattr(col[i], "item") else col[i] for col in columns)
                    for i in np.flatnonzero(mask)] if columns else [()] * int(mask.sum())
            groups: dict[tuple[Any, ...], list[float]] = {}
            for key, value in zip(keys, vals):
                groups.setdefault(key, []).append(float(value))
            for key, group in groups.items():
                a = np.asarray(group)
                table[key] = (len(a), _weighted(a, self.global_mean, self.strength),
                              _weighted((a > 0).astype(float), self.global_pos, self.strength),
                              float(np.quantile(a, 0.10)))
            self.tables[source] = table
        return self

    def rows(self, pool: Pool, indexes: np.ndarray) -> tuple[np.ndarray, list[str], np.ndarray]:
        out, sources, counts = [], [], []
        order = ("STOCK_TIMEFRAME", "SECTOR_TIMEFRAME", "STOCK_NEAR_TIMEFRAME", "POOLED_MARKET")
        for i in indexes:
            keys = {
                "STOCK_TIMEFRAME": (str(pool.sym[i]), int(pool.tf[i])),
                "SECTOR_TIMEFRAME": (str(pool.sector[i]), int(pool.tf[i])),
                "STOCK_NEAR_TIMEFRAME": (str(pool.sym[i]),),
                "POOLED_MARKET": (),
            }
            stats = [self.tables[name].get(keys[name], (0, self.global_mean, self.global_pos, self.global_mean))
                     for name in order]
            chosen = "POOLED_MARKET"
            for name, stat in zip(order[:-1], stats[:-1]):
                if stat[0] >= int(self.minimums[name]):
                    chosen = name
                    break
            selected = stats[order.index(chosen)]
            # All levels are model context; the selected level is the auditable fallback label.
            out.append([x for stat in stats for x in (math.log1p(stat[0]), stat[1], stat[2], stat[3])]
                       + [math.log1p(float(pool.tf[i]))])
            sources.append(chosen)
            counts.append(selected[0])
        return np.asarray(out, np.float32), sources, np.asarray(counts, int)


class ConstantEstimator:
    def __init__(self, value: float):
        self.value = float(value)

    def predict(self, X: np.ndarray) -> np.ndarray:  # noqa: N803 - sklearn convention
        return np.full(len(X), self.value)

    def predict_proba(self, X: np.ndarray) -> np.ndarray:  # noqa: N803 - sklearn convention
        p = min(max(self.value, 0.0), 1.0)
        return np.tile([1.0 - p, p], (len(X), 1))


class Backend:
    """Optional XGBoost (CUDA or CPU); dependency-declared sklearn CPU fallback."""

    def __init__(self, requested: str, params: dict[str, Any]):
        self.requested, self.params = requested, params
        self.kind = "sklearn_cpu"
        self.xgb: Any = None
        if requested in ("auto", "xgboost-cpu", "xgboost-cuda"):
            try:
                import xgboost
                self.xgb = xgboost
                self.kind = "xgboost_cuda" if requested == "xgboost-cuda" else "xgboost_cpu"
            except ImportError:
                if requested != "auto":
                    raise RuntimeError("XGBoost is not installed; no dependency was changed") from None
        if requested == "sklearn-cpu":
            self.kind = "sklearn_cpu"
        self.evidence: dict[str, Any] = {"requested": requested, "used": self.kind}
        if self.xgb is not None:
            info = self.xgb.build_info()
            self.evidence.update(version=self.xgb.__version__, build_info=info)
            if self.kind == "xgboost_cuda" and not bool(info.get("USE_CUDA")):
                raise RuntimeError("installed XGBoost build does not report USE_CUDA")

    def regression(self, X: np.ndarray, y: np.ndarray) -> Any:  # noqa: N803
        if not len(y) or np.nanstd(y) < 1e-10:
            return ConstantEstimator(float(np.nanmean(y)) if len(y) else 0.0)
        if self.xgb is not None:
            xgb_params = {"n_estimators": int(self.params["n_estimators"]),
                          "learning_rate": float(self.params["learning_rate"]),
                          "max_leaves": int(self.params["max_leaves"]),
                          "reg_lambda": float(self.params["l2"]),
                          "random_state": int(self.params["seed"])}
            model = self.xgb.XGBRegressor(objective="reg:squarederror", tree_method="hist",
                device="cuda" if self.kind == "xgboost_cuda" else "cpu", **xgb_params)
        else:
            from sklearn.ensemble import HistGradientBoostingRegressor
            model = HistGradientBoostingRegressor(max_iter=int(self.params["n_estimators"]),
                learning_rate=float(self.params["learning_rate"]), max_leaf_nodes=int(self.params["max_leaves"]),
                l2_regularization=float(self.params["l2"]), random_state=int(self.params["seed"]))
        model.fit(X, y)
        self._record_model(model)
        return model

    def classifier(self, X: np.ndarray, y: np.ndarray) -> Any:  # noqa: N803
        rate = float(np.mean(y)) if len(y) else 0.5
        if len(np.unique(y)) < 2:
            return ConstantEstimator(rate)
        if self.xgb is not None:
            xgb_params = {"n_estimators": int(self.params["n_estimators"]),
                          "learning_rate": float(self.params["learning_rate"]),
                          "max_leaves": int(self.params["max_leaves"]),
                          "reg_lambda": float(self.params["l2"]),
                          "random_state": int(self.params["seed"])}
            model = self.xgb.XGBClassifier(objective="binary:logistic", tree_method="hist",
                device="cuda" if self.kind == "xgboost_cuda" else "cpu", **xgb_params)
        else:
            from sklearn.ensemble import HistGradientBoostingClassifier
            model = HistGradientBoostingClassifier(max_iter=int(self.params["n_estimators"]),
                learning_rate=float(self.params["learning_rate"]), max_leaf_nodes=int(self.params["max_leaves"]),
                l2_regularization=float(self.params["l2"]), random_state=int(self.params["seed"]))
        model.fit(X, y)
        self._record_model(model)
        return model

    def _record_model(self, model: Any) -> None:
        if self.kind != "xgboost_cuda" or not hasattr(model, "get_booster"):
            return
        config = json.loads(model.get_booster().save_config())
        generic = config["learner"]["generic_param"]
        device = str(generic.get("device", ""))
        self.evidence["trained_model_device"] = device
        if not device.startswith("cuda"):
            raise RuntimeError(f"XGBoost trained model reports device={device!r}, not CUDA")
        self.evidence["gpu_tree_models_verified"] = int(self.evidence.get("gpu_tree_models_verified", 0)) + 1


@dataclass
class PlanModel:
    regression: Any
    classifier: Any
    hierarchy: Hierarchy
    columns: np.ndarray
    bias: float
    residual_low: float
    residual_high: float
    threshold_r: float
    min_probability: float
    train_n: int
    calibration: dict[str, Any] | None = None

    def predict(self, pool: Pool, indexes: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray,
                                                               list[str], np.ndarray]:
        context, source, count = self.hierarchy.rows(pool, indexes)
        X = np.column_stack([pool.F[indexes][:, self.columns], context])
        expected = self.regression.predict(X).astype(float) + self.bias
        probability = self.classifier.predict_proba(X)[:, 1].astype(float)
        return expected, probability, expected + self.residual_low, source, count


def calibrate_decision(expected: np.ndarray, probability: np.ndarray, actual: np.ndarray,
                       cfg: Mapping[str, Any]) -> tuple[float, float, dict[str, Any]]:
    """Choose strict decision thresholds on the training-only calibration tail."""
    base_r, base_p = float(cfg["min_expected_r"]), float(cfg["min_positive_probability"])
    if not cfg.get("calibrate_decision_thresholds"):
        return base_r, base_p, {"method": "FIXED", "expected_r": base_r, "probability": base_p}
    eq = sorted(set([base_r] + [float(x) for x in np.quantile(expected, cfg.get(
        "expected_r_quantiles", [.25, .5, .65, .75, .85, .9, .95]))]))
    pq = sorted(set([base_p] + [float(x) for x in np.quantile(probability, cfg.get(
        "probability_quantiles", [.25, .5, .65, .75, .85, .9]))]))
    minimum = int(cfg.get("min_calibration_decisions", 30))
    min_pf = float(cfg.get("min_calibration_profit_factor", 1.05))
    z = float(cfg.get("calibration_lcb_z", 1.0))
    tried, best = 0, None
    for er in eq:
        for pp in pq:
            mask = (expected >= er) & (probability >= pp)
            values = actual[mask]
            if len(values) < minimum:
                continue
            tried += 1
            pos, neg = values[values > 0].sum(), -values[values < 0].sum()
            pf = float(pos / neg) if neg else float("inf") if pos else 0.0
            mean = float(values.mean())
            se = float(values.std(ddof=1) / math.sqrt(len(values))) if len(values) > 1 else float("inf")
            lower = mean - z * se
            if mean <= 0 or pf < min_pf:
                continue
            score = (lower, mean, len(values))
            if best is None or score > best[0]:
                best = (score, er, pp, len(values), mean, pf, lower)
    if best is None:
        return float("inf"), 1.0, {"method": "TRAINING_TAIL_GRID", "status": "NO_POSITIVE_CELL",
                                   "cells_tried": tried, "calibration_rows": len(actual)}
    _, er, pp, count, mean, pf, lower = best
    return float(er), float(pp), {"method": "TRAINING_TAIL_GRID", "status": "SELECTED", "cells_tried": tried,
        "calibration_rows": len(actual), "selected_rows": count, "expected_r": er, "probability": pp,
        "actual_mean_r": mean, "actual_profit_factor": pf, "lower_score": lower}


def fit_plan(pool: Pool, plan: int, train: np.ndarray, cfg: dict[str, Any], backend: Backend) -> PlanModel | None:
    indexes = np.flatnonzero(train)
    if len(indexes) < int(cfg["min_train_plan"]):
        return None
    split = max(int(len(indexes) * (1.0 - float(cfg["calibration_fraction"]))), int(cfg["min_fit_rows"]))
    split = min(split, len(indexes) - int(cfg["min_calibration_rows"]))
    if split <= 0:
        return None
    fit_ix, cal_ix = indexes[:split], indexes[split:]
    y = pool.R[:, plan].astype(float)
    hierarchy = Hierarchy(cfg["fallback_minimums"], float(cfg["shrinkage_strength"]))
    fit_mask = np.zeros(pool.n, bool)
    fit_mask[fit_ix] = True
    hierarchy.fit(pool, fit_mask, y)
    missing = np.mean(~np.isfinite(pool.F[fit_ix]), axis=0)
    variable = np.nanstd(pool.F[fit_ix], axis=0) > 1e-10
    allowed = set(cfg.get("feature_names") or pool.fnames)
    named = np.array([name in allowed for name in pool.fnames])
    columns = np.flatnonzero((missing <= float(cfg["max_feature_missing"])) & variable & named)
    if not len(columns):
        return None
    fit_context, _, _ = hierarchy.rows(pool, fit_ix)
    cal_context, _, _ = hierarchy.rows(pool, cal_ix)
    X_fit = np.column_stack([pool.F[fit_ix][:, columns], fit_context])
    X_cal = np.column_stack([pool.F[cal_ix][:, columns], cal_context])
    reg = backend.regression(X_fit, y[fit_ix])
    clf = backend.classifier(X_fit, (y[fit_ix] > 0).astype(int))
    raw = reg.predict(X_cal).astype(float)
    residual = y[cal_ix] - raw
    bias = float(np.mean(residual))
    expected = raw + bias
    probability = clf.predict_proba(X_cal)[:, 1].astype(float)
    threshold_r, threshold_p, calibration = calibrate_decision(expected, probability, y[cal_ix], cfg)
    alpha = float(cfg["uncertainty_alpha"])
    low, high = np.quantile(residual - bias, [alpha / 2, 1 - alpha / 2])
    return PlanModel(reg, clf, hierarchy, columns, bias, float(low), float(high), threshold_r, threshold_p,
                     len(indexes), calibration)


def detail_for(pool: Pool, i: int, plan: str) -> list[Any] | None:
    key = (str(pool.sym[i]), int(pool.t[i]), plan)
    for details in pool.details:
        if key in details:
            return details[key]
    return None


def minutes_between(left: str, right: str) -> int | None:
    try:
        return int((np.datetime64(right, "m") - np.datetime64(left, "m")).astype(int))
    except (TypeError, ValueError):
        return None


def realized(pool: Pool, i: int, p: int) -> dict[str, Any]:
    valid = bool(np.isfinite(pool.R[i, p]) and pool.open_end[i, p] == 0 and pool.close_ns[i, p] > 0)
    detail = detail_for(pool, i, pool.plans[p])
    reason = str(detail[5]) if detail else ""
    has_target = not pool.plans[p].endswith("TRAIL_CLOSE")
    filled = bool(pool.filled[i, p]) if valid else False
    if not valid:
        status = "UNRESOLVED" if pool.open_end[i, p] else "INELIGIBLE"
    elif filled:
        status = "FILLED"
    else:
        status = "NO_FILL"
    return {
        "status": status, "filled": int(filled), "net_r": float(pool.R[i, p]) if valid else None,
        "positive_net_r": int(pool.R[i, p] > 0) if valid else None,
        "target_before_stop": int("TARGET" in reason or "PART" in reason) if filled and has_target else None,
        "move_mfe_atr": float(pool.move_mfe_atr[i]) if np.isfinite(pool.move_mfe_atr[i]) else None,
        "move_mae_atr": float(pool.move_mae_atr[i]) if np.isfinite(pool.move_mae_atr[i]) else None,
        "minutes_to_fill": minutes_between(str(pool.times[i]), str(detail[0])) if detail else None,
        "minutes_to_exit": minutes_between(str(pool.times[i]), str(detail[4])) if detail else None,
        "minutes_in_trade": minutes_between(str(detail[0]), str(detail[4])) if detail else None,
        "exit_reason": reason or None,
    }


def confidence(source: str, count: int, interval_width: float, cfg: dict[str, Any]) -> str:
    if source == "STOCK_TIMEFRAME" and count >= int(cfg["confidence_high_n"]) and interval_width <= 1.0:
        return "HIGH"
    if source in ("STOCK_TIMEFRAME", "SECTOR_TIMEFRAME") and count >= int(cfg["confidence_medium_n"]):
        return "MEDIUM"
    return "LOW"


def decision_rows(pool: Pool, indexes: np.ndarray, models: list[PlanModel | None], cfg: dict[str, Any],
                  baseline_plan: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    predictions: list[tuple[np.ndarray, np.ndarray, np.ndarray, list[str], np.ndarray] | None] = []
    for model in models:
        predictions.append(None if model is None else model.predict(pool, indexes))
    decisions, outcomes = [], []
    for j, i in enumerate(indexes):
        candidates: list[tuple[float, int]] = []
        for p, pred in enumerate(predictions):
            if pred is None:
                continue
            expected, probability, lower, _, _ = pred
            if expected[j] >= models[p].threshold_r and probability[j] >= models[p].min_probability:
                if not cfg.get("require_positive_lower_bound") or lower[j] > 0:
                    candidates.append((float(expected[j]), p))
        chosen = max(candidates, default=(float("-inf"), -1))[1]
        base = {"symbol": str(pool.sym[i]), "sector": str(pool.sector[i]), "timeframe_minutes": int(pool.tf[i]),
                "cross_ist": str(pool.times[i]), "decision_ns": int(pool.dec_ns[i])}
        baseline = realized(pool, i, baseline_plan)
        if chosen < 0:
            decisions.append({**base, "action": "SKIP", "plan": None, "predicted_net_r": None,
                              "positive_probability": None, "lower_net_r": None, "upper_net_r": None,
                              "source": "NONE", "effective_n": 0, "confidence": "LOW",
                              "realized_status": "SKIPPED", "realized_filled": 0, "realized_net_r": None,
                              "realized_positive_net_r": None, "realized_target_before_stop": None,
                              "realized_move_mfe_atr": None, "realized_move_mae_atr": None,
                              "realized_minutes_to_fill": None, "realized_minutes_to_exit": None,
                              "realized_minutes_in_trade": None, "realized_exit_reason": None,
                              "baseline_plan": pool.plans[baseline_plan],
                              **{"baseline_" + k: v for k, v in baseline.items()}})
        else:
            expected, probability, lower, sources, counts = predictions[chosen]  # type: ignore[misc]
            model = models[chosen]
            actual = realized(pool, i, chosen)
            decisions.append({**base, "action": "TRADE", "plan": pool.plans[chosen],
                "predicted_net_r": float(expected[j]), "positive_probability": float(probability[j]),
                "lower_net_r": float(lower[j]), "upper_net_r": float(expected[j] + model.residual_high),
                "source": sources[j], "effective_n": int(counts[j]),
                "confidence": confidence(sources[j], int(counts[j]), model.residual_high-model.residual_low, cfg),
                **{"realized_" + k: v for k, v in actual.items()}, "baseline_plan": pool.plans[baseline_plan],
                **{"baseline_" + k: v for k, v in baseline.items()}})
        for p, plan in enumerate(pool.plans):
            pred = predictions[p]
            item = {**base, "plan": plan, **realized(pool, i, p)}
            item.update(predicted_net_r=None, positive_probability=None, lower_net_r=None,
                        source="NONE", effective_n=0)
            if pred is not None:
                item.update(predicted_net_r=float(pred[0][j]), positive_probability=float(pred[1][j]),
                            lower_net_r=float(pred[2][j]), source=pred[3][j], effective_n=int(pred[4][j]))
            outcomes.append(item)
    return decisions, outcomes


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    fields = list(rows[0])
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows([{k: "" if v is None else v for k, v in row.items()} for row in rows])


def _yes(value: Any) -> bool:
    return value is True or value == 1 or str(value).lower() in ("1", "true")


def metrics(rows: list[dict[str, Any]], nifty: set[str] | None = None, prefix: str = "realized_") -> dict[str, Any]:
    chosen = [r for r in rows if r["action"] == "TRADE" and (nifty is None or r["symbol"] in nifty)]
    if prefix == "baseline_":
        chosen = [r for r in rows if nifty is None or r["symbol"] in nifty]
    closed = [r for r in chosen if r[prefix + "status"] in ("FILLED", "NO_FILL")]
    filled = [r for r in closed if _yes(r[prefix + "filled"])]
    values = np.asarray([float(r[prefix + "net_r"]) for r in closed], float)
    pos, neg = values[values > 0].sum(), -values[values < 0].sum()
    curve = np.cumsum(values)
    drawdown = float(np.max(np.maximum.accumulate(np.r_[0.0, curve]) - np.r_[0.0, curve])) if len(curve) else 0.0
    by_stock: dict[str, float] = {}
    by_sector: dict[str, float] = {}
    for row in closed:
        contribution = abs(float(row[prefix + "net_r"]))
        by_stock[row["symbol"]] = by_stock.get(row["symbol"], 0.0) + contribution
        by_sector[row["sector"]] = by_sector.get(row["sector"], 0.0) + contribution
    gross = float(np.abs(values).sum())
    mean = float(values.mean()) if len(values) else None
    se = float(values.std(ddof=1) / math.sqrt(len(values))) if len(values) > 1 else None
    return {"crosses": len(rows) if nifty is None else sum(r["symbol"] in nifty for r in rows),
            "trade_decisions": len(chosen), "closed": len(closed), "filled": len(filled),
            "net_r": float(values.sum()), "net_r_per_fill": float(values.sum() / len(filled)) if filled else None,
            "profit_factor": float(pos / neg) if neg else (None if not pos else "inf"), "max_drawdown_r": drawdown,
            "mean_r": mean, "mean_r_ci90_low": mean - 1.645 * se if se is not None else None,
            "max_stock_abs_r_share": max(by_stock.values(), default=0.0) / gross if gross else None,
            "max_sector_abs_r_share": max(by_sector.values(), default=0.0) / gross if gross else None}


def load_inputs(cfg: dict[str, Any]) -> tuple[Pool, list[dict[str, str]], set[str], list[tuple[str, str]]]:
    sector_path = PROJECT / cfg["sectors"]
    with sector_path.open(encoding="utf-8-sig") as fh:
        sector_rows = list(csv.DictReader(fh))
    sectors = {r["Symbol"]: r["Industry"] for r in sector_rows}
    with (PROJECT / cfg["nifty100"]).open(encoding="utf-8-sig") as fh:
        nifty = {r["Symbol"] for r in csv.DictReader(fh)}
    datasets: dict[int, Data] = {}
    fingerprints = []
    for item in cfg["datasets"]:
        path = (PROJECT / item["path"]).resolve()
        files = sorted((path / "stocks").glob("*.npz"))
        if not files:
            raise ValueError(f"no owner-discover checkpoints in {path}")
        datasets[int(item["timeframe_minutes"])] = Data(files)
        fingerprints.extend((str(p), hashlib.sha256(p.read_bytes()).hexdigest()) for p in files)
    return build_pool(datasets, sectors, int(cfg["horizon_bars"])), sector_rows, nifty, fingerprints


def baseline_plan(pool: Pool, masks: list[np.ndarray], allowed: set[str] | None = None) -> int:
    allowed = set(pool.plans) if allowed is None else allowed
    means = [float(np.mean(pool.R[m, p])) if m.any() and pool.plans[p] in allowed else -math.inf
             for p, m in enumerate(masks)]
    if not np.isfinite(means).any():
        raise ValueError("no allowed execution plan has training outcomes")
    return int(np.argmax(means))


def run_window(pool: Pool, window: dict[str, str], cfg: dict[str, Any], backend: Backend,
               out: Path, nifty: set[str]) -> dict[str, Any]:
    cutoff, end = ist_ns(window["start"]), ist_ns(window["end"])
    train_masks = [known_plan_mask(pool, p, cutoff, int(cfg["embargo_bars"])) for p in range(len(pool.plans))]
    allowed_plans = set(cfg.get("plans") or pool.plans)
    unknown = allowed_plans - set(pool.plans)
    if unknown:
        raise ValueError(f"unknown execution plans: {sorted(unknown)}")
    models = [fit_plan(pool, p, train_masks[p], cfg, backend) if plan in allowed_plans else None
              for p, plan in enumerate(pool.plans)]
    base_plan = baseline_plan(pool, train_masks, allowed_plans)
    test_mask = (pool.dec_ns >= cutoff) & (pool.dec_ns < end)
    if cfg.get("target_universe") == "nifty100":
        test_mask &= np.isin(pool.sym, list(nifty))
    test = np.flatnonzero(test_mask)
    decisions, outcomes = decision_rows(pool, test, models, cfg, base_plan)
    write_csv(out / "decisions.csv", decisions)
    write_csv(out / "plan_outcomes.csv", outcomes)
    summary = {"window": window, "training_rows_by_plan": [int(x.sum()) for x in train_masks],
               "models_trained": sum(x is not None for x in models), "test_crosses": len(test),
               "model_calibration": [None if x is None else x.calibration for x in models],
               "baseline_plan": pool.plans[base_plan], "all_universe": metrics(decisions),
               "nifty100": metrics(decisions, nifty),
               "training_selected_baseline": metrics(decisions, prefix="baseline_"),
               "backend_evidence": backend.evidence}
    atomic_json(out / "summary.json", summary)
    return summary


def report(run: Path, summaries: list[dict[str, Any]], decisions: list[dict[str, Any]], nifty: set[str],
           cfg: dict[str, Any], manifest: dict[str, Any]) -> None:
    all_stats, nifty_stats = metrics(decisions), metrics(decisions, nifty)
    baseline_stats = metrics(decisions, prefix="baseline_")
    positive_windows = sum(float(x["all_universe"]["net_r"]) > 0 for x in summaries)
    gates = {
        "positive_net_r": all_stats["net_r"] > 0,
        "profit_factor_above": all_stats["profit_factor"] == "inf" or
            (isinstance(all_stats["profit_factor"], (int, float))
             and all_stats["profit_factor"] > float(cfg["acceptance"]["min_profit_factor"])),
        "minimum_filled": all_stats["filled"] >= int(cfg["acceptance"]["min_filled"]),
        "positive_windows": positive_windows >= int(cfg["acceptance"]["min_positive_windows"]),
        "better_than_training_selected_baseline": all_stats["net_r"] > baseline_stats["net_r"],
        "uncertainty_lower_bound_positive": all_stats["mean_r_ci90_low"] is not None
            and all_stats["mean_r_ci90_low"] > 0,
        "stock_concentration": all_stats["max_stock_abs_r_share"] is not None
            and all_stats["max_stock_abs_r_share"] <= float(cfg["acceptance"]["max_stock_share"]),
        "sector_concentration": all_stats["max_sector_abs_r_share"] is not None
            and all_stats["max_sector_abs_r_share"] <= float(cfg["acceptance"]["max_sector_share"]),
    }
    md = ["# Hierarchical EMA-cross profitability model", "",
          "Development walk-forward evidence. Post-2026-08-13 data has been inspected before and is not an untouched holdout.",
          "One frozen TRADE or SKIP decision is emitted per crossover; candidate-plan outcomes are never used for selection.", "",
          f"Backend: `{manifest['backend_evidence']['used']}` (requested `{manifest['backend_evidence']['requested']}`).", "",
          "## Monthly results", "", "| Window | Crosses | Trades | Fills | Net R | N100 net R | PF | Baseline net R / plan |",
          "|---|---:|---:|---:|---:|---:|---:|---|"]
    for item in summaries:
        m = item["all_universe"]
        md.append(f"| {item['window']['start']} to {item['window']['end']} | {m['crosses']} | {m['trade_decisions']} | "
                  f"{m['filled']} | {m['net_r']:+.3f} | {item['nifty100']['net_r']:+.3f} | {m['profit_factor']} | "
                  f"{item['training_selected_baseline']['net_r']:+.3f} / {item['baseline_plan'].replace('|', '/')} |")
    md += ["", "## Pooled results", "", "| Universe | Crosses | Trades | Fills | Net R | R/fill | PF | Max DD R |",
           "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for name, m in (("All", all_stats), ("Nifty 100", nifty_stats)):
        md.append(f"| {name} | {m['crosses']} | {m['trade_decisions']} | {m['filled']} | {m['net_r']:+.3f} | "
                  f"{m['net_r_per_fill']} | {m['profit_factor']} | {m['max_drawdown_r']:.3f} |")
    md += ["", f"Training-selected fixed-plan baseline: {baseline_stats['net_r']:+.3f} R across "
           f"{baseline_stats['filled']} fills; PF {baseline_stats['profit_factor']}."]
    md += ["", "## Suggested acceptance gates", ""]
    md.extend(f"- [{'x' if ok else ' '}] {name.replace('_', ' ')}" for name, ok in gates.items())
    md += ["", "## Label limitations", "",
           "The reused checkpoints retain plan net R, fill, close/open status and compact filled-trade details. "
           "Their saved MFE/MAE is the causal 26-bar move from next open, not simulator-native per-plan MFE/MAE. "
           "Missing plan details remain blank; they are not reconstructed.", "",
           "`decisions.csv` contains the frozen decision and realized selected-plan result. Each window's "
           "`plan_outcomes.csv` retains every plan for audit, including ineligible and unresolved status."]
    (run / "REPORT.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    atomic_json(run / "pooled_summary.json", {"all_universe": all_stats, "nifty100": nifty_stats,
                                               "training_selected_baseline": baseline_stats, "gates": gates})


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", type=Path, default=REPO / "config/research/cross_profit_model.json")
    ap.add_argument("--out", type=Path, default=REPO / "var/cross-profit-model")
    ap.add_argument("--backend", choices=("auto", "sklearn-cpu", "xgboost-cpu", "xgboost-cuda"))
    a = ap.parse_args(argv)
    cfg = json.loads(a.config.read_text(encoding="utf-8"))
    requested = a.backend or cfg["backend"]
    backend = Backend(requested, cfg["tree"])
    pool, _, nifty, fingerprints = load_inputs(cfg)
    digest = hashlib.sha256(json.dumps({"config": cfg, "inputs": fingerprints,
        "code": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), "backend": requested},
        sort_keys=True).encode()).hexdigest()[:16]
    run = a.out / digest
    run.mkdir(parents=True, exist_ok=True)
    manifest = {"run_id": digest, "config": cfg, "inputs": fingerprints,
                "backend_evidence": backend.evidence, "warning": "Development evidence; not untouched confirmation."}
    atomic_json(run / "manifest.json", manifest)
    summaries, all_decisions = [], []
    for number, window in enumerate(cfg["windows"], 1):
        out = run / f"window-{number:02d}-{window['start']}"
        out.mkdir(exist_ok=True)
        summary_path = out / "summary.json"
        if summary_path.exists() and (out / "decisions.csv").exists() and (out / "plan_outcomes.csv").exists():
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
        else:
            summary = run_window(pool, window, cfg, backend, out, nifty)
        summaries.append(summary)
        with (out / "decisions.csv").open(encoding="utf-8") as fh:
            all_decisions.extend(csv.DictReader(fh))
        print(f"{window['start']} complete", flush=True)
    merged_evidence = dict(backend.evidence)
    for summary in summaries:
        merged_evidence.update(summary.get("backend_evidence", {}))
    manifest["backend_evidence"] = merged_evidence
    atomic_json(run / "manifest.json", manifest)
    report(run, summaries, all_decisions, nifty, cfg, manifest)
    print(run / "REPORT.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Discover when a bullish EMA13 x EMA20 cross leads to a useful move, and when it can be traded after costs
(owner 2026-11-24).

    $env:PYTHONPATH="src"; python -m stock_gplm.app.owner_discover --symbol RELIANCE              (one stock: check)
    ... --stocks all --workers 20 [--device cuda]      (universe.txt; per-stock checkpoints; --fresh recomputes)

Config config/research/owner_discover.json (+ owner_plans.json for the trade simulator). Longs only.
1. MOVES (separate from trade returns): per cross and horizon, MFE / MAE from the next open in ATR and %, candles to
   the MFE, favourable-before-adverse, share of the move reachable from the executable entry; buckets FAIL / SMALL /
   BIG fixed in the config.
2. FEATURES: catalogue of decision-time indicators and price-action primitives (completed candles only).
3. PLANS: owner_plans simulator per cross (next open / EMA13 retest x swing / pullback stop x 2R / EMA200 / partial
   EMA200 + EMA20 trail / EMA20 close trail), each plan's own replay, gaps, costs, slippage.
4. SEARCH + WALK-FORWARD: per monthly cutoff, beam search of single / pair / triple conditions with thresholds from
   training quantiles, on labels known before the cutoff; rule + plan frozen and scored on the next month.
5. REPORT <reports>/tuning/owner-discover-<tf>-<SYM | poolN>/REPORT.md (+ oos_trades.csv, rules.csv, windows/).
Times = TradingView candle START (IST).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import sys
import time
from pathlib import Path
from statistics import NormalDist
from typing import Any

import numpy as np

from .owner_plans import Bars, features as pa_features, load_stock, plan_rows

REPO = Path(__file__).resolve().parents[3]
SPEC = REPO / "config" / "research" / "owner_discover.json"
CHECKPOINT_VERSION = 2
NAMED = {  # owner's named starting points, kept as explicit yes/no features
    "rsi3_gt80": "RSI(3) > 80", "rsi14_gt65": "RSI(14) > 65", "rvol_gt2": "volume > 2x 20-candle average",
    "rvol_tod_gt2": "volume > 2x same time of day", "macd_above_signal": "MACD above signal",
    "macd_hist_pos": "MACD histogram > 0", "macd_hist_rising": "MACD histogram rising",
    "macd_cross_recent": "MACD crossed up in the last 3 candles", "ema_stack": "EMA13 > 20 > 50 > 200",
}


# ====================================================================== indicators (causal arrays)
def _ema(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    a = 2.0 / (n + 1)
    idx = np.flatnonzero(np.isfinite(x))
    if not len(idx):
        return out
    s = idx[0]
    out[s] = x[s]
    for i in range(s + 1, len(x)):
        out[i] = out[i - 1] if not np.isfinite(x[i]) else a * x[i] + (1 - a) * out[i - 1]
    out[: s + n - 1] = np.nan  # warm-up
    return out


def _rma(x: np.ndarray, n: int) -> np.ndarray:
    """Wilder smoothing, seeded with the mean of the first n finite values."""
    out = np.full(len(x), np.nan)
    idx = np.flatnonzero(np.isfinite(x))
    if len(idx) < n:
        return out
    s = idx[0]
    if s + n > len(x):
        return out
    out[s + n - 1] = np.nanmean(x[s:s + n])
    for i in range(s + n, len(x)):
        out[i] = (out[i - 1] * (n - 1) + (x[i] if np.isfinite(x[i]) else out[i - 1])) / n
    return out


def rsi(c: np.ndarray, n: int) -> np.ndarray:
    d = np.diff(c, prepend=np.nan)
    au, ad = _rma(np.where(np.isfinite(d), np.maximum(d, 0), np.nan), n), \
        _rma(np.where(np.isfinite(d), np.maximum(-d, 0), np.nan), n)
    with np.errstate(divide="ignore", invalid="ignore"):
        out = 100 - 100 / (1 + au / ad)
    out[(ad == 0) & np.isfinite(au)] = 100.0
    return out


def _roll(x: np.ndarray, n: int, fn) -> np.ndarray:
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        out[n - 1:] = fn(np.lib.stride_tricks.sliding_window_view(x, n), axis=1)
    return out


def _shift(x: np.ndarray, k: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    if k < len(x):
        out[k:] = x[:len(x) - k]
    return out


def indicators(B: Bars, fc: dict[str, Any]) -> dict[str, np.ndarray]:
    """Per-candle arrays, each value known at that candle's close."""
    o, h, lo, c = B.o, B.h, B.l, B.c
    v = np.where(B.v > 0, B.v, np.nan)  # zero volume = missing, never invented
    n = len(c)
    atr = np.where(B.atr > 0, B.atr, np.nan)
    X: dict[str, np.ndarray] = {}
    r3, r14 = rsi(c, 3), rsi(c, 14)
    X.update(rsi3=r3, rsi14=r14, rsi3_chg3=r3 - _shift(r3, 3), rsi14_chg3=r14 - _shift(r14, 3))
    m = _ema(c, 12) - _ema(c, 26)
    sg = _ema(m, 9)
    hist = m - sg
    X.update(macd_atr=m / atr, macd_sig_atr=sg / atr, macd_hist_atr=hist / atr,
             macd_hist_slope=(hist - _shift(hist, 1)) / atr)
    cross_up = (m > sg) & (_shift(m, 1) <= _shift(sg, 1))
    recent = np.zeros(n, bool)
    for k in range(3):
        recent |= np.concatenate([np.zeros(k, bool), cross_up[:n - k]])
    X.update(macd_above_signal=(m > sg).astype(float), macd_hist_pos=(hist > 0).astype(float),
             macd_hist_rising=(hist > _shift(hist, 1)).astype(float), macd_cross_recent=recent.astype(float))
    for name, arr in list(X.items()):  # flags need their inputs
        if name.startswith("macd_") and arr.dtype == float:
            X[name] = np.where(np.isfinite(hist), arr, np.nan)
    # ADX / DI
    hp, lp, cp = _shift(h, 1), _shift(lo, 1), _shift(c, 1)
    up, dn = h - hp, lp - lo
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    tr = np.nanmax(np.vstack([h - lo, np.abs(h - cp), np.abs(lo - cp)]), axis=0)
    tr[0] = np.nan
    pdm[0] = mdm[0] = np.nan
    a14 = _rma(tr, 14)
    with np.errstate(divide="ignore", invalid="ignore"):
        pdi, mdi = 100 * _rma(pdm, 14) / a14, 100 * _rma(mdm, 14) / a14
        dx = 100 * np.abs(pdi - mdi) / (pdi + mdi)
    adx = _rma(dx, 14)
    X.update(adx=adx, adx_chg3=adx - _shift(adx, 3), di_spread=pdi - mdi, pdi=pdi, mdi=mdi)
    # stochastic, Bollinger, ROC, volatility
    lo14, hi14 = _roll(lo, 14, np.min), _roll(h, 14, np.max)
    sma20, sd20 = _roll(c, 20, np.mean), _roll(c, 20, np.std)
    with np.errstate(divide="ignore", invalid="ignore"):
        X["stoch_k"] = 100 * (c - lo14) / (hi14 - lo14)
        X["bb_width"] = 4 * sd20 / sma20
        X["bb_pctb"] = (c - (sma20 - 2 * sd20)) / (4 * sd20)
    X["roc10_atr"] = (c - _shift(c, 10)) / atr
    X["atr_pct"] = atr / c
    X["atr_ratio50"] = atr / _shift(_roll(atr, 50, np.mean), 1)
    ret = np.diff(np.log(c), prepend=np.nan)
    X["hv20_atr"] = _roll(ret, 20, np.std) * c / atr
    up_close = (c > _shift(c, 1)).astype(float)
    X["up_closes5"] = _roll(up_close, 5, np.sum)
    # EMA structure
    e50 = _ema(c, 50)
    X.update(sep13_20=(B.e13 - B.e20) / atr, sep20_50=(B.e20 - e50) / atr, sep50_200=(e50 - B.e200) / atr,
             d50_atr=(c - e50) / atr, slope50=(e50 - _shift(e50, 5)) / atr,
             ema_stack=((B.e13 > B.e20) & (B.e20 > e50) & (e50 > B.e200)).astype(float))
    # relative volume: last 20 candles (lagged) and same time of day over earlier sessions
    X["rvol"] = v / _shift(_roll(v, 20, np.nanmean), 1)
    tod = B.tod
    base = np.full(n, np.nan)
    L, mn = int(fc.get("tod_sessions", 20)), int(fc.get("tod_min_sessions", 5))
    for k in np.unique(tod):
        idx = np.flatnonzero(tod == k)
        vv = v[idx]
        for p in range(len(idx)):
            prev = vv[max(0, p - L):p]
            prev = prev[np.isfinite(prev)]
            if len(prev) >= mn:
                base[idx[p]] = prev.mean()
    X["rvol_tod"] = v / base
    # session context: VWAP, gap, previous days (closed daily candles), closed 60m candles
    first = np.r_[True, B.sid[1:] != B.sid[:-1]]
    last = np.r_[B.sid[1:] != B.sid[:-1], True]
    s_idx = np.cumsum(first) - 1  # session number
    tp = (h + lo + c) / 3
    pv, vv0 = np.nan_to_num(tp * v), np.nan_to_num(v)
    cpv, cv = np.zeros(n), np.zeros(n)
    for i in range(n):
        cpv[i] = pv[i] + (0 if first[i] else cpv[i - 1])
        cv[i] = vv0[i] + (0 if first[i] else cv[i - 1])
    with np.errstate(divide="ignore", invalid="ignore"):
        X["vwap_d_atr"] = (c - np.where(cv > 0, cpv / cv, np.nan)) / atr
    sc = c[last]  # session closes
    so = o[first]
    gap = np.full(len(so), np.nan)
    gap[1:] = so[1:] / sc[:-1] - 1
    X["gap_pct"] = gap[s_idx]
    d20, d50 = _ema(sc, 20), _ema(sc, 50)
    prev = lambda arr: np.r_[np.nan, arr[:-1]][s_idx]  # noqa: E731 - previous session's value
    X["d_dema20_atr"] = (c - prev(d20)) / atr
    X["d_dema50_atr"] = (c - prev(d50)) / atr
    pr = np.full(len(sc), np.nan)
    pr[1:] = sc[1:] / sc[:-1] - 1
    X["prev_day_ret"] = prev(pr)
    X["day_ret_sofar"] = c / so[s_idx] - 1
    hour_end = (tod % 4 == 3) | last
    hc = c[hour_end]
    he20, hr14 = _ema(hc, 20), rsi(hc, 14)
    hk = np.cumsum(hour_end) - 1  # last closed 60m candle at or before this candle
    ok = hk >= 0
    pick = lambda arr: np.where(ok, arr[np.maximum(hk, 0)], np.nan)  # noqa: E731
    X["h60_d_ema20_atr"] = (c - pick(he20)) / atr
    X["h60_ema20_slope3"] = (pick(he20) - pick(np.r_[np.full(3, np.nan), he20[:-3]])) / atr
    X["h60_rsi14"] = pick(hr14)
    X["tod_bar"] = tod.astype(float)
    X["dow"] = (((B.end_ns // 86_400_000_000_000) + 3) % 7).astype(float)
    # owner named flags
    X["rsi3_gt80"] = np.where(np.isfinite(r3), (r3 > 80).astype(float), np.nan)
    X["rsi14_gt65"] = np.where(np.isfinite(r14), (r14 > 65).astype(float), np.nan)
    X["rvol_gt2"] = np.where(np.isfinite(X["rvol"]), (X["rvol"] > 2).astype(float), np.nan)
    X["rvol_tod_gt2"] = np.where(np.isfinite(X["rvol_tod"]), (X["rvol_tod"] > 2).astype(float), np.nan)
    return X


def volume_profile(B: Bars, t: int, bars: int, bins: int) -> dict[str, float]:
    """Volume by price over the last `bars` completed candles up to t: POC and 70% value area."""
    a = max(0, t - bars + 1)
    v = B.v[a:t + 1].astype(float)
    nan = {"vp_d_poc_atr": np.nan, "vp_in_va": np.nan, "vp_above_vah": np.nan, "vp_d_vah_atr": np.nan}
    if v.sum() <= 0 or not np.isfinite(B.atr[t]) or B.atr[t] <= 0:
        return nan
    lo, hi = float(B.l[a:t + 1].min()), float(B.h[a:t + 1].max())
    if hi <= lo:
        return nan
    tp = (B.h[a:t + 1] + B.l[a:t + 1] + B.c[a:t + 1]) / 3
    hist, edges = np.histogram(tp, bins=bins, range=(lo, hi), weights=v)
    k = int(np.argmax(hist))
    poc = (edges[k] + edges[k + 1]) / 2
    order = np.argsort(-hist)
    keep = order[: int(np.searchsorted(np.cumsum(hist[order]), 0.7 * hist.sum())) + 1]
    val, vah = float(edges[keep.min()]), float(edges[keep.max() + 1])
    c, at = float(B.c[t]), float(B.atr[t])
    return {"vp_d_poc_atr": (c - poc) / at, "vp_in_va": float(val <= c <= vah), "vp_above_vah": float(c > vah),
            "vp_d_vah_atr": (c - vah) / at}


# ====================================================================== moves (separate from trade returns)
def move_labels(B: Bars, t: int, H: int, mc: dict[str, Any]) -> dict[str, float] | None:
    """From the next open (executable entry) over candles t+1..t+H. None when the horizon is not complete."""
    if t + H >= len(B):
        return None
    E, c, a = float(B.o[t + 1]), float(B.c[t]), float(B.atr[t])
    if not (np.isfinite(a) and a > 0):
        return None
    hh, ll = B.h[t + 1:t + H + 1], B.l[t + 1:t + H + 1]
    mfe, mae = float(hh.max() - E), float(E - ll.min())
    fav = np.flatnonzero(hh - E >= float(mc["fav_atr"]) * a)
    adv = np.flatnonzero(E - ll >= float(mc["adv_atr"]) * a)
    fb, ab = (int(fav[0]) if len(fav) else 10 ** 9), (int(adv[0]) if len(adv) else 10 ** 9)
    fav_first = float(fb < ab)  # same candle -> adverse first (conservative)
    mfe_close = float(hh.max() - c)
    return {"mfe_atr": mfe / a, "mae_atr": mae / a, "mfe_pct": mfe / E, "mae_pct": mae / E,
            "bars_to_mfe": float(int(np.argmax(hh)) + 1), "fav_first": fav_first,
            "bars_to_fav": float(fb + 1) if fb < 10 ** 9 else np.nan,
            "reach": mfe / mfe_close if mfe_close > 0 else np.nan, "gap_atr": (E - c) / a}


def bucket(mv: dict[str, float] | None, mc: dict[str, Any]) -> int:
    """-1 unknown, 0 FAIL, 1 SMALL, 2 BIG (definitions in the config, fixed before evaluation)."""
    if mv is None:
        return -1
    if mv["fav_first"] < 1 or mv["mfe_atr"] < float(mc["small_atr"]):
        return 0
    return 2 if mv["mfe_atr"] >= float(mc["big_atr"]) else 1


# ====================================================================== one stock -> checkpoint
def plan_names(pc: dict[str, Any]) -> list[str]:
    return [f"{e}|{s}|{m}" for e in ("NEXT_OPEN", "RETEST13") for s in ("SWING", "PBLOW")
            for m in pc["management"]["plans"]]


def load_cfg(path: str) -> tuple[dict[str, Any], dict[str, Any]]:
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    pc = json.loads((REPO / cfg["plans_config"]).read_text(encoding="utf-8"))
    pc["management"]["plans"] = list(cfg["plans"])
    return cfg, pc


def checkpoint_id(path: str) -> str:
    cfg, pc = load_cfg(path)
    extraction = {k: cfg.get(k) for k in ("timeframe", "plans_config", "plans", "move", "features", "data_quality")}
    payload = json.dumps({"version": CHECKPOINT_VERSION, "discover": extraction, "plans": pc}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


def checkpoint_valid(path: Path, expected: str) -> bool:
    if not path.is_file():
        return False
    try:
        with np.load(path, allow_pickle=False) as z:
            return "checkpoint_id" in z and str(z["checkpoint_id"]) == expected
    except (OSError, ValueError):
        return False


def extract(sym: str, a: argparse.Namespace, out_dir: str) -> str:
    """Every long EMA13xEMA20 cross of one stock: features, move labels, every plan's outcome -> <SYM>.npz/.json."""
    cfg, pc = load_cfg(a.spec)
    ckid = checkpoint_id(a.spec)
    d = Path(out_dir)
    o, B = load_stock(sym, a, pc)
    try:
        if B is None:
            np.savez_compressed(d / f"{sym}.npz", empty=np.array(1), checkpoint_id=np.array(ckid))
            return f"{sym}: no data"
        mc, fc, qc = cfg["move"], cfg["features"], cfg.get("data_quality") or {}
        X = indicators(B, fc)
        gap = np.zeros(len(B), bool)
        with np.errstate(divide="ignore", invalid="ignore"):
            gap[1:] = np.abs(B.c[1:] / B.c[:-1] - 1) > float(qc.get("max_abs_close_gap", .20))
        warmup = int(qc.get("clean_warmup_bars", 200))
        ts = [int(t) for t in o.sig["long"].tolist() if "EMA13xEMA20" in o.kind["long"].get(int(t), "")]
        rejected_crosses = sum(bool(gap[max(0, t - warmup + 1):t + 1].any()) for t in ts)
        ts = [t for t in ts if t >= 60 and t + 1 < len(B) and not gap[max(0, t - warmup + 1):t + 1].any()]
        P = plan_names(pc)
        H = [int(x) for x in mc["horizons"]]
        rows, R, FIL, CL, OE, MV, KN, BK, det = [], [], [], [], [], [], [], [], {}
        reject_risk = reject_gap = 0
        min_cost = float(qc.get("min_risk_cost_multiple", 3.0)) * (
            float(B.buy) + float(B.sell) + 2 * float(pc.get("costs", {}).get("slip_bps", 0)) / 1e4)
        prev = o.a0
        for t in ts:
            info, prow = plan_rows(B, t, pc)
            f = pa_features(B, t, info, prev)
            prev = t
            f.update({k: float(v[t]) for k, v in X.items()})
            f.update(volume_profile(B, t, int(fc.get("vp_bars", 125)), int(fc.get("vp_bins", 24))))
            rows.append(f)
            r, fl, cl, oe = (np.full(len(P), np.nan), np.zeros(len(P), np.int8), np.full(len(P), -1, np.int64),
                             np.zeros(len(P), np.int8))
            for p in prow:
                k = P.index(p["plan"])
                exit_j = min(int(p["exit_j"]), len(B) - 1)
                if gap[t + 1:exit_j + 1].any():
                    reject_gap += 1
                    continue
                if p["filled"] and (float(p["entry"]) - float(p["stop"])) / float(p["entry"]) < min_cost:
                    reject_risk += 1
                    continue
                r[k], fl[k], oe[k] = p["net_r"], p["filled"], p["open_end"]
                cl[k] = int(B.end_ns[exit_j])
                if p["filled"]:
                    det[f"{t}|{p['plan']}"] = [B.times[int(p["fill_j"])], round(p["entry"], 2), round(p["stop"], 2),
                                               B.times[int(p["stop_candle"])], B.times[min(int(p["exit_j"]), len(B) - 1)],
                                               p["reason"], round(p["net_r"], 3), round(p["exit_price"], 2),
                                               round(p["room200_r"], 2) if np.isfinite(p["room200_r"]) else None]
            R.append(r), FIL.append(fl), CL.append(cl), OE.append(oe)
            mrow, krow = [], []
            for h_ in H:
                mv = None if gap[t + 1:min(t + h_ + 1, len(B))].any() else move_labels(B, t, h_, mc)
                mrow.append([np.nan] * 9 if mv is None else list(mv.values()))
                krow.append(int(B.end_ns[t + h_]) if t + h_ < len(B) else -1)
                if h_ == int(mc["primary"]):
                    BK.append(bucket(mv, mc))
            MV.append(mrow), KN.append(krow)
        if not rows:
            np.savez_compressed(d / f"{sym}.npz", empty=np.array(1), checkpoint_id=np.array(ckid),
                                rejections=np.array(json.dumps({"cross_gap_warmup": rejected_crosses})))
            return f"{sym}: 0 crosses"
        names = sorted({k for r_ in rows for k in r_} - set(fc.get("exclude", [])))
        F = np.array([[r_.get(k, np.nan) for k in names] for r_ in rows], np.float32)
        np.savez_compressed(d / f"{sym}.npz", F=F, fnames=np.array(names), t=np.array(ts, np.int64),
                            dec_ns=np.array([int(B.end_ns[t]) for t in ts], np.int64),
                            times=np.array([B.times[t] for t in ts]), close=np.array([B.c[t] for t in ts]),
                            atr=np.array([B.atr[t] for t in ts]), R=np.array(R, np.float32), filled=np.array(FIL),
                            close_ns=np.array(CL), open_end=np.array(OE), plans=np.array(P),
                            MV=np.array(MV, np.float32), mv_names=np.array(["mfe_atr", "mae_atr", "mfe_pct", "mae_pct",
                                                                            "bars_to_mfe", "fav_first", "bars_to_fav",
                                                                            "reach", "gap_atr"]),
                            known_ns=np.array(KN, np.int64), horizons=np.array(H), bucket=np.array(BK, np.int8),
                            checkpoint_id=np.array(ckid), rejections=np.array(json.dumps({
                                "cross_gap_warmup": rejected_crosses, "plan_price_discontinuity": reject_gap,
                                "plan_risk_below_cost_floor": reject_risk})))
        (d / f"{sym}.json").write_text(json.dumps(det), encoding="utf-8")
        return (f"{sym}: {len(ts)} crosses, {len(names)} features; rejected {rejected_crosses} dirty crosses / "
                f"{reject_gap} discontinuity plans / {reject_risk} sub-cost-risk plans")
    finally:
        o.du.close()


# ====================================================================== pooled data
class Data:
    """All stocks' crosses in one table, sorted by decision time."""

    def __init__(self, files: list[Path]):
        parts: list[dict[str, Any]] = []
        names: set[str] = set()
        self.files_total, self.empty_files = len(files), 0
        self.rejections = {"cross_gap_warmup": 0, "plan_price_discontinuity": 0,
                           "plan_risk_below_cost_floor": 0}
        for p in files:
            z = np.load(p, allow_pickle=False)
            if "rejections" in z:
                for k, value in json.loads(str(z["rejections"])).items():
                    self.rejections[k] = self.rejections.get(k, 0) + int(value)
            if "F" not in z:
                self.empty_files += 1
                z.close()
                continue
            d = {k: z[k] for k in z.files}
            z.close()
            d["sym"] = np.array([p.stem] * len(d["t"]))
            parts.append(d)
            names |= set(d["fnames"].tolist())
        self.ok = bool(parts)
        self.files_with_crosses = len(parts)
        if not parts:
            return
        self.fnames = sorted(names)
        fi = {n: i for i, n in enumerate(self.fnames)}
        Fs = []
        for d in parts:
            F = np.full((len(d["t"]), len(self.fnames)), np.nan, np.float32)
            for j, n in enumerate(d["fnames"].tolist()):
                F[:, fi[n]] = d["F"][:, j]
            Fs.append(F)
        cat = lambda k: np.concatenate([d[k] for d in parts])  # noqa: E731
        self.plans = parts[0]["plans"].tolist()
        self.horizons = parts[0]["horizons"].tolist()
        self.mv_names = parts[0]["mv_names"].tolist()
        for d in parts[1:]:
            if d["plans"].tolist() != self.plans or d["horizons"].tolist() != self.horizons:
                raise ValueError("incompatible per-stock checkpoint; rerun with --fresh")
        F = np.concatenate(Fs)
        order = np.lexsort((cat("sym"), cat("dec_ns")))
        self.F = F[order]
        for k in ("sym", "t", "dec_ns", "times", "close", "atr", "R", "filled", "close_ns", "open_end", "MV",
                  "known_ns", "bucket"):
            setattr(self, k, cat(k)[order])
        self.month = np.array([x[:7] for x in self.times])
        self.n = len(self.t)
        self.bool_feats = {i for i, n in enumerate(self.fnames)
                           if np.isfinite(self.F[:, i]).any()
                           and np.isin(self.F[:, i][np.isfinite(self.F[:, i])], [0.0, 1.0]).all()}
        self.details: dict[tuple[str, int, str], list[Any]] = {}
        for p in files:
            q = p.with_suffix(".json")
            if not q.is_file():
                continue
            for key, value in json.loads(q.read_text(encoding="utf-8")).items():
                t, plan = key.split("|", 1)
                self.details[(p.stem, int(t), plan)] = value


def cond_mask(F: np.ndarray, c: tuple[int, str, float]) -> np.ndarray:
    x = F[:, c[0]]
    m = np.zeros(len(x), bool)
    ok = np.isfinite(x)
    m[ok] = (x[ok] >= c[2]) if c[1] == ">=" else (x[ok] <= c[2])
    return m


def rule_mask(F: np.ndarray, conds: tuple) -> np.ndarray:
    m = np.ones(len(F), bool)
    for c in conds:
        m &= cond_mask(F, c)
    return m


# ====================================================================== bounded beam search
class Search:
    """Single -> pair -> triple conditions; thresholds from the TRAINING rows only; recency-weighted lower bounds.
    numpy on the CPU by default, torch on CUDA with --device cuda (same numbers, faster column sums)."""

    def __init__(self, sc: dict[str, Any], device: str = "cpu"):
        self.sc = sc
        self.torch = None
        error = "CUDA was not requested"
        if device == "cuda":
            try:
                import torch
                if torch.cuda.is_available():
                    self.torch = torch
                else:
                    error = "torch.cuda.is_available() is False"
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"
            if self.torch is None:
                raise RuntimeError(f"--device cuda requested but CUDA is unavailable: {error}")

    def mm(self, A: np.ndarray, X: np.ndarray) -> np.ndarray:
        """A (n x M bool)^T @ X (n x K) -> M x K float64."""
        if self.torch is not None:
            T = self.torch
            a = T.from_numpy(np.ascontiguousarray(A)).to("cuda", T.float32)
            x = T.from_numpy(np.ascontiguousarray(X, dtype=np.float32)).to("cuda")
            return (a.T @ x).double().cpu().numpy()
        return A.T.astype(np.float32) @ X.astype(np.float32).astype(np.float64)

    @staticmethod
    def wilson_lcb(p: np.ndarray, n: np.ndarray, z: float) -> np.ndarray:
        with np.errstate(divide="ignore", invalid="ignore"):
            d = 1 + z * z / n
            c = p + z * z / (2 * n)
            s = z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
            return (c - s) / d

    def score_move(self, A: np.ndarray, y: np.ndarray, w: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        X = np.stack([w, w * y, w * w, np.ones_like(w)], 1)
        S = self.mm(A, X)
        with np.errstate(divide="ignore", invalid="ignore"):
            p = S[:, 1] / S[:, 0]
            neff = S[:, 0] ** 2 / S[:, 2]
        lcb = self.wilson_lcb(p, neff, float(self.sc.get("z_select", 1.0)))
        return np.nan_to_num(lcb, nan=-1), p, S[:, 3]

    def score_trade(self, A: np.ndarray, R: np.ndarray, w: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        V = np.isfinite(R)
        R0 = np.where(V, R, 0.0)
        W = w[:, None] * V
        S0, S1, S2 = self.mm(A, W), self.mm(A, W * R0), self.mm(A, W * R0 * R0)
        SW2, N = self.mm(A, (w * w)[:, None] * V), self.mm(A, V.astype(np.float32))
        with np.errstate(divide="ignore", invalid="ignore"):
            mean = S1 / S0
            var = np.maximum(S2 / S0 - mean ** 2, 1e-6)
            neff = S0 ** 2 / SW2
            lcb = mean - float(self.sc.get("z_select", 1.0)) * np.sqrt(var / neff)
        lcb[N < float(self.sc.get("min_support_trade", 40))] = -np.inf
        return np.nan_to_num(lcb, nan=-np.inf), mean, N

    def singles(self, F: np.ndarray, bool_feats: set[int], min_n: int) -> tuple[list[tuple], np.ndarray]:
        qs = self.sc.get("quantiles", [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9])
        mx = float(self.sc.get("max_frac", 0.7)) * len(F)
        conds, cols = [], []
        for d in range(F.shape[1]):
            x = F[:, d]
            ok = np.isfinite(x)
            if ok.sum() < min_n:
                continue
            if d in bool_feats:
                cands = [(">=", 1.0), ("<=", 0.0)]
            else:
                cands = [(op, float(v)) for v in np.unique(np.quantile(x[ok], qs)) for op in (">=", "<=")]
            for op, v in cands:
                m = np.zeros(len(x), bool)
                m[ok] = (x[ok] >= v) if op == ">=" else (x[ok] <= v)
                if min_n <= m.sum() <= mx:
                    conds.append(((d, op, v),))
                    cols.append(m)
        return conds, (np.array(cols).T if cols else np.zeros((len(F), 0), bool))

    def beam(self, F: np.ndarray, bool_feats: set[int], kind: str, y: np.ndarray | None = None,
             R: np.ndarray | None = None, w: np.ndarray | None = None) -> tuple[list[dict[str, Any]], int]:
        """kind 'move' (y = BIG 0/1) or 'trade' (R = net R per plan, NaN = not usable). Returns kept rules, tried."""
        sc = self.sc
        min_n = int(sc["min_support_move"] if kind == "move" else sc["min_support_trade"])
        conds, A = self.singles(F, bool_feats, min_n)
        tried = len(conds)

        def score(Am: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
            if kind == "move":
                lcb, p, n = self.score_move(Am, y, w)
                return lcb, np.zeros(len(lcb), int), p, n
            lcb, mean, N = self.score_trade(Am, R, w)
            best = np.argmax(lcb, 1)
            ix = np.arange(len(best))
            return lcb[ix, best], best, mean[ix, best], N[ix, best]

        pool: list[tuple] = []
        if not conds:
            return [], 0
        s1 = score(A)
        pool += [(conds[i], s1[0][i], s1[1][i], s1[2][i], s1[3][i]) for i in range(len(conds))]
        top = [i for i in np.argsort(-s1[0])[: int(sc.get("top_singles", 60))] if np.isfinite(s1[0][i])]
        depth = int(sc.get("max_depth", 3))
        if depth >= 2 and len(top) > 1:
            pc, pm = [], []
            for a_ in range(len(top)):
                for b_ in range(a_ + 1, len(top)):
                    i, j = top[a_], top[b_]
                    if conds[i][0][0] == conds[j][0][0]:
                        continue
                    m = A[:, i] & A[:, j]
                    if m.sum() >= min_n:
                        pc.append(conds[i] + conds[j])
                        pm.append(m)
            tried += len(pc)
            if pc:
                PM = np.array(pm).T
                s2 = score(PM)
                pool += [(pc[i], s2[0][i], s2[1][i], s2[2][i], s2[3][i]) for i in range(len(pc))]
                if depth >= 3:
                    tp = [i for i in np.argsort(-s2[0])[: int(sc.get("top_pairs", 60))] if np.isfinite(s2[0][i])]
                    tc, tm, seen = [], [], set()
                    for i in tp:
                        fs = {c[0] for c in pc[i]}
                        for j in top:
                            if conds[j][0][0] in fs:
                                continue
                            key = frozenset(pc[i] + conds[j])
                            if key in seen:
                                continue
                            seen.add(key)
                            m = PM[:, i] & A[:, j]
                            if m.sum() >= min_n:
                                tc.append(pc[i] + conds[j])
                                tm.append(m)
                    tried += len(tc)
                    if tc:
                        s3 = score(np.array(tm).T)
                        pool += [(tc[i], s3[0][i], s3[1][i], s3[2][i], s3[3][i]) for i in range(len(tc))]
        pool.sort(key=lambda x: -x[1])
        kept, sigs = [], set()
        for cd, lcb, pk, val, n in pool:
            if not np.isfinite(lcb):
                continue
            sig = (tuple(sorted((c[0], c[1], round(float(c[2]), 10)) for c in cd)), int(pk))
            if sig in sigs:
                continue
            sigs.add(sig)
            kept.append({"conds": [list(c) for c in sorted(cd, key=lambda q: (q[0], q[1]))],
                         "plan": int(pk), "lcb": float(lcb), "value": float(val),
                         "n": int(n)})
            if len(kept) >= int(sc.get("keep", 12)):
                break
        return kept, tried


# ====================================================================== chronological walk-forward
def recency_weights(times: np.ndarray, sc: dict[str, Any]) -> np.ndarray:
    """Session-based weights; only dates already present in the training slice are counted."""
    days = np.array([str(x)[:10] for x in times])
    _, ordinal = np.unique(days, return_inverse=True)
    age = ordinal.max() - ordinal
    decay = max(float(sc.get("recency_decay_sessions", 100)), 1.0)
    return (1.0 + age / decay) ** -float(sc.get("recency_power", 2))


def primary_index(D: Data, cfg: dict[str, Any]) -> int:
    return D.horizons.index(int(cfg["move"]["primary"]))


def known_training_masks(D: Data, cutoff_ns: int, cfg: dict[str, Any]) -> tuple[np.ndarray, np.ndarray]:
    """Causal label masks. A label/outcome enters training only after its own known/close timestamp."""
    hi = primary_index(D, cfg)
    move = (D.dec_ns < cutoff_ns) & (D.known_ns[:, hi] >= 0) & (D.known_ns[:, hi] < cutoff_ns) & (D.bucket >= 0)
    trade = ((D.dec_ns[:, None] < cutoff_ns) & (D.close_ns >= 0) & (D.close_ns < cutoff_ns)
             & (D.open_end == 0) & np.isfinite(D.R))
    return move, trade


def _structural(rule: dict[str, Any], D: Data, kind: str) -> str:
    conds = sorted((D.fnames[int(c[0])], str(c[1])) for c in rule["conds"])
    plan = D.plans[int(rule["plan"])] if kind == "trade" else "MOVE_BIG"
    return json.dumps([kind, conds, plan], separators=(",", ":"))


def _rule_id(signature: str) -> str:
    return hashlib.sha256(signature.encode("utf-8")).hexdigest()[:12]


def readable_rule(rule: dict[str, Any], D: Data, kind: str) -> str:
    bits = []
    for j, op, value in rule["conds"]:
        name = D.fnames[int(j)]
        if name in NAMED and float(value) in (0.0, 1.0):
            bits.append((NAMED[name] if op == ">=" else f"NOT ({NAMED[name]})"))
        else:
            bits.append(f"{name} {op} {float(value):.5g}")
    suffix = f" -> {D.plans[int(rule['plan'])]}" if kind == "trade" else " -> BIG move"
    return " AND ".join(bits) + suffix


def _mean(x: np.ndarray) -> float:
    return float(np.mean(x)) if len(x) else float("nan")


def _t_and_p(x: np.ndarray) -> tuple[float, float]:
    """One-sided mean > 0 test. scipy gives Student-t; the dependency-free fallback is conservative-normal."""
    x = np.asarray(x, float)
    if len(x) < 2 or np.std(x, ddof=1) <= 0:
        return (math.inf if len(x) and x.mean() > 0 else -math.inf), (0.0 if len(x) and x.mean() > 0 else 1.0)
    t = float(x.mean() / (x.std(ddof=1) / math.sqrt(len(x))))
    try:
        from scipy.stats import t as student_t
        return t, float(student_t.sf(t, len(x) - 1))
    except Exception:  # noqa: BLE001 - optional exact distribution
        return t, float(1.0 - NormalDist().cdf(t))


class NeuralTrainer:
    """Shallow multi-task network: BIG-move probability plus one net-R regression head per plan."""

    def __init__(self, torch_module: Any, cfg: dict[str, Any], n_plans: int, on_epoch=None):
        if torch_module is None:
            raise RuntimeError("neural training requires --device cuda")
        self.T, self.cfg, self.n_plans = torch_module, cfg, n_plans
        self.net: Any = None
        self.cols = np.zeros(0, int)
        self.mean = self.std = np.zeros(0)
        self.plan_ok = np.zeros(n_plans, bool)
        self.on_epoch = on_epoch

    def _prepare(self, F: np.ndarray, w: np.ndarray) -> np.ndarray:
        miss = np.mean(~np.isfinite(F), axis=0)
        cols = np.flatnonzero(miss <= 0.4)
        X = F[:, cols].astype(np.float64)
        wn = w / max(w.sum(), 1e-12)
        ok = np.isfinite(X)
        den = (ok * wn[:, None]).sum(0)
        mean = np.nansum(X * wn[:, None], axis=0) / np.maximum(den, 1e-12)
        var = np.nansum((X - mean) ** 2 * wn[:, None], axis=0) / np.maximum(den, 1e-12)
        good = np.sqrt(var) > 1e-8
        self.cols, self.mean, self.std = cols[good], mean[good], np.sqrt(var[good])
        return self.transform(F)

    def transform(self, F: np.ndarray) -> np.ndarray:
        X = (F[:, self.cols] - self.mean) / self.std
        return np.clip(np.nan_to_num(X, nan=0.0, posinf=0.0, neginf=0.0), -8, 8).astype(np.float32)

    def fit(self, F: np.ndarray, times: np.ndarray, y_move: np.ndarray, R: np.ndarray) -> dict[str, Any]:
        T, cfg = self.T, self.cfg
        labelled = np.isfinite(y_move) | np.isfinite(R).any(1)
        if labelled.sum() < int(cfg["min_train_move"]):
            raise ValueError("insufficient neural training rows")
        F, times, y_move, R = F[labelled], times[labelled], y_move[labelled], R[labelled]
        R = np.where(np.isfinite(R), np.clip(R, -float(cfg.get("clip_r", 4.0)),
                                             float(cfg.get("clip_r", 4.0))), np.nan)
        w = recency_weights(times, cfg)
        X = self._prepare(F, w)
        self.plan_ok = np.isfinite(R).sum(0) >= int(cfg["min_train_plan"])
        if not self.plan_ok.any():
            raise ValueError("no plan has enough closed outcomes for neural training")
        seed = int(cfg.get("seed", 17))
        T.manual_seed(seed)
        T.cuda.manual_seed_all(seed)
        sizes = [X.shape[1], *[int(x) for x in cfg["hidden"]], 1 + self.n_plans]
        layers = []
        for a, b in zip(sizes[:-2], sizes[1:-1]):
            layers += [T.nn.Linear(a, b), T.nn.ReLU()]
        layers.append(T.nn.Linear(sizes[-2], sizes[-1]))
        self.net = T.nn.Sequential(*layers).to("cuda")
        opt = T.optim.AdamW(self.net.parameters(), lr=float(cfg["learning_rate"]),
                            weight_decay=float(cfg.get("l2", 0)))
        Xt = T.as_tensor(X, device="cuda")
        ym = T.as_tensor(np.nan_to_num(y_move, nan=0.0).astype(np.float32), device="cuda")
        mm = T.as_tensor(np.isfinite(y_move), device="cuda")
        rt = T.as_tensor(np.nan_to_num(R, nan=0.0).astype(np.float32), device="cuda")
        rm_np = np.isfinite(R) & self.plan_ok[None, :]
        rm = T.as_tensor(rm_np, device="cuda")
        wt = T.as_tensor(w.astype(np.float32), device="cuda")
        positives = float(np.nansum(y_move == 1))
        negatives = float(np.nansum(y_move == 0))
        pos_weight = negatives / max(positives, 1.0)
        bs, epochs = int(cfg["batch_size"]), int(cfg["epochs"])
        last = float("nan")
        for epoch in range(epochs):
            order = T.randperm(len(X), device="cuda")
            total = 0.0
            for start in range(0, len(X), bs):
                ix = order[start:start + bs]
                z = self.net(Xt[ix])
                mw, tw = wt[ix], wt[ix, None]
                bce = T.nn.functional.binary_cross_entropy_with_logits(
                    z[:, 0], ym[ix], reduction="none", pos_weight=T.tensor(pos_weight, device="cuda"))
                mloss = (bce * mw * mm[ix]).sum() / (mw * mm[ix]).sum().clamp_min(1e-8)
                huber = T.nn.functional.smooth_l1_loss(z[:, 1:], rt[ix], reduction="none")
                tloss = (huber * tw * rm[ix]).sum() / (tw * rm[ix]).sum().clamp_min(1e-8)
                loss = mloss + float(cfg.get("trade_loss_weight", 1.0)) * tloss
                opt.zero_grad()
                loss.backward()
                opt.step()
                total += float(loss.detach().item()) * len(ix)
            last = total / len(X)
            if self.on_epoch and ((epoch + 1) % max(1, epochs // 6) == 0 or epoch + 1 == epochs):
                self.on_epoch(epoch + 1, last)
        T.cuda.synchronize()
        prob, pred_r = self.predict(F)
        threshold = float(np.quantile(prob[np.isfinite(y_move)], float(cfg["move_select_quantile"])))
        return {"rows": int(len(X)), "features": int(X.shape[1]), "epochs": epochs, "loss": last,
                "move_threshold": threshold, "plans_trained": int(self.plan_ok.sum())}

    def predict(self, F: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        T = self.T
        with T.no_grad():
            z = self.net(T.as_tensor(self.transform(F), device="cuda")).cpu().numpy()
        p = 1.0 / (1.0 + np.exp(-np.clip(z[:, 0], -40, 40)))
        r = z[:, 1:]
        r[:, ~self.plan_ok] = -np.inf
        return p, r


class WalkForward:
    """Discover on past, freeze rules, and score every kept candidate on the next calendar month."""

    def __init__(self, D: Data, cfg: dict[str, Any], device: str = "cpu", log=None):
        self.D, self.cfg = D, cfg
        self.search = Search(cfg["search"], device)
        self.records: list[dict[str, Any]] = []
        self.model_records: list[dict[str, Any]] = []
        self.windows: list[dict[str, Any]] = []
        self.primary = primary_index(D, cfg)
        self.log = log or (lambda _: None)

    def run(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        D, sc = self.D, self.cfg["search"]
        months = sorted(np.unique(D.month).tolist())
        first = int(self.cfg["walk_forward"].get("min_train_months", 3))
        rng = np.random.default_rng(int(self.cfg["survival"].get("seed", 7)))
        for wi, month in enumerate(months[first:], first):
            test = D.month == month
            if not test.any():
                continue
            cutoff = int(D.dec_ns[test].min())
            mm, tm = known_training_masks(D, cutoff, self.cfg)
            win: dict[str, Any] = {"month": month, "cutoff_ns": cutoff, "train_move": int(mm.sum()),
                                   "train_trade_rows": int(tm.sum()), "test_crosses": int(test.sum())}
            if mm.sum() < int(sc["min_support_move"]):
                win.update(move_rules=0, trade_rules=0, rules_tried=0, reason="insufficient move history")
                self.windows.append(win)
                continue
            Fm, wm = D.F[mm], recency_weights(D.times[mm], sc)
            move_rules, tried_m = self.search.beam(Fm, D.bool_feats, "move", y=(D.bucket[mm] == 2).astype(float), w=wm)
            train_rows = np.flatnonzero(D.dec_ns < cutoff)
            Rt = D.R[train_rows].copy()
            Rt[~tm[train_rows]] = np.nan
            wt = recency_weights(D.times[train_rows], sc)
            trade_rules, tried_t = self.search.beam(D.F[train_rows], D.bool_feats, "trade", R=Rt, w=wt)
            win.update(move_rules=len(move_rules), trade_rules=len(trade_rules),
                       rules_tried=int(tried_m + tried_t), reason="ok")
            mc = self.cfg.get("model") or {}
            if mc.get("enabled", True) and self.search.torch is not None:
                y_model = np.full(len(train_rows), np.nan, np.float32)
                known_local = mm[train_rows]
                y_model[known_local] = (D.bucket[train_rows[known_local]] == 2).astype(np.float32)
                trainer = NeuralTrainer(self.search.torch, mc, len(D.plans),
                                        lambda ep, loss: self.log(f"{month}: CUDA epoch {ep}/{mc['epochs']}, "
                                                                  f"loss {loss:.4f}"))
                self.log(f"{month}: CUDA training {len(train_rows):,} past crosses x {len(D.fnames)} features")
                try:
                    stats = trainer.fit(D.F[train_rows], D.times[train_rows], y_model, Rt)
                    test_idx = np.flatnonzero(test)
                    prob, predicted_r = trainer.predict(D.F[test_idx])
                    eligible = np.isfinite(D.R[test_idx])
                    predicted_r[~eligible] = -np.inf
                    plan = np.argmax(predicted_r, axis=1)
                    expected = predicted_r[np.arange(len(test_idx)), plan]
                    take = ((prob >= stats["move_threshold"]) & (expected >= float(mc["min_expected_r"]))
                            & np.isfinite(expected))
                    chosen_idx, chosen_plan = test_idx[take], plan[take]
                    closed = D.open_end[chosen_idx, chosen_plan] == 0
                    chosen_idx, chosen_plan = chosen_idx[closed], chosen_plan[closed]
                    vals = D.R[chosen_idx, chosen_plan].astype(float)
                    filled = D.filled[chosen_idx, chosen_plan].astype(bool)
                    rec = {"month": month, "stats": stats, "idx": chosen_idx, "plan": chosen_plan,
                           "values": vals, "filled": filled, "prob": prob[take][closed],
                           "expected": expected[take][closed]}
                    self.model_records.append(rec)
                    win["model"] = {**stats, "decisions": int(len(vals)), "trades": int(filled.sum()),
                                    "net_r": float(vals.sum())}
                    self.log(f"{month}: CUDA model {stats['epochs']} epochs, loss {stats['loss']:.4f}; "
                             f"OOS {len(vals)} decisions / {filled.sum()} trades / {vals.sum():+.2f}R")
                except ValueError as exc:
                    win["model"] = {"skipped": str(exc)}
            self.windows.append(win)
            for kind, rules in (("move", move_rules), ("trade", trade_rules)):
                seen_structures: set[str] = set()
                for rank, rule in enumerate(rules, 1):
                    signature = _structural(rule, D, kind)
                    if signature in seen_structures:
                        continue  # one frozen threshold set per structural rule in each test window
                    seen_structures.add(signature)
                    mask = test & rule_mask(D.F, tuple(tuple(c) for c in rule["conds"]))
                    rec: dict[str, Any] = {"kind": kind, "month": month, "rank": rank, "rule": rule,
                                           "signature": signature, "readable": readable_rule(rule, D, kind),
                                           "selected_idx": np.flatnonzero(mask), "rules_tried": int(tried_m + tried_t)}
                    if kind == "move":
                        known = mask & (D.bucket >= 0)
                        base = test & (D.bucket >= 0)
                        rec.update(values=(D.bucket[known] == 2).astype(float), baseline_values=(D.bucket[base] == 2).astype(float),
                                   buckets=D.bucket[known], move_values=D.MV[known, self.primary, :])
                    else:
                        p = int(rule["plan"])
                        eligible = mask & np.isfinite(D.R[:, p]) & (D.open_end[:, p] == 0)
                        base = test & np.isfinite(D.R[:, p]) & (D.open_end[:, p] == 0)
                        values, pool = D.R[eligible, p].astype(float), D.R[base, p].astype(float)
                        draws = int(self.cfg["survival"].get("random_draws", 300))
                        random_means = np.full(draws, np.nan)
                        if len(values) and len(pool):
                            random_means = np.array([rng.choice(pool, len(values), replace=len(pool) < len(values)).mean()
                                                     for _ in range(draws)])
                        ablations = []
                        conds = [tuple(c) for c in rule["conds"]]
                        for drop in range(len(conds)):
                            am = test & rule_mask(D.F, tuple(c for i, c in enumerate(conds) if i != drop))
                            ae = am & np.isfinite(D.R[:, p]) & (D.open_end[:, p] == 0)
                            ablations.append(D.R[ae, p].astype(float))
                        rec.update(plan=p, eligible_idx=np.flatnonzero(eligible), values=values, baseline_values=pool,
                                   filled=D.filled[eligible, p].astype(bool), random_means=random_means,
                                   ablations=ablations)
                    self.records.append(rec)
        return self.records, self.windows


# ====================================================================== pooled OOS evidence and reporting
def _leave_best_positive(values: np.ndarray, labels: np.ndarray) -> tuple[float, str]:
    if not len(values):
        return float("nan"), "-"
    totals = [(float(values[labels == x].sum()), x) for x in np.unique(labels)]
    best = max(totals)[1]
    remain = values[labels != best]
    return (_mean(remain), str(best))


def aggregate(records: list[dict[str, Any]], D: Data, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        groups.setdefault(r["signature"], []).append(r)
    trade_count = max(1, sum(1 for s in groups if json.loads(s)[0] == "trade"))
    alpha = float(cfg["survival"].get("alpha", .05)) / trade_count
    out = []
    for signature, rows in groups.items():
        kind = rows[0]["kind"]
        values = np.concatenate([r["values"] for r in rows]) if rows else np.zeros(0)
        base = np.concatenate([r["baseline_values"] for r in rows]) if rows else np.zeros(0)
        item: dict[str, Any] = {"id": _rule_id(signature), "signature": signature, "kind": kind,
                                "windows": len(rows), "n": len(values), "mean": _mean(values),
                                "baseline_mean": _mean(base), "latest_rule": rows[-1]["readable"],
                                "window_positive": float(np.mean([_mean(r["values"]) > 0 for r in rows if len(r["values"])]))
                                if any(len(r["values"]) for r in rows) else 0.0,
                                "rows": rows, "rules_tried": int(sum(r["rules_tried"] for r in rows))}
        if kind == "move":
            mv = np.concatenate([r["move_values"] for r in rows]) if rows else np.zeros((0, 9))
            bk = np.concatenate([r["buckets"] for r in rows]) if rows else np.zeros(0)
            item.update(lift=item["mean"] - item["baseline_mean"], buckets=bk, moves=mv,
                        stable=len(rows) >= int(cfg["survival"].get("min_windows", 3)) and len(values) > 0
                        and len(values) >= int(cfg["survival"].get("min_oos_trades", 30))
                        and item["mean"] > item["baseline_mean"])
        else:
            idx = np.concatenate([r["eligible_idx"] for r in rows]) if rows else np.zeros(0, int)
            t, p = _t_and_p(values)
            stock_mean, best_stock = _leave_best_positive(values, D.sym[idx])
            month_mean, best_month = _leave_best_positive(values, D.month[idx])
            random_rows = [r for r in rows if len(r["values"]) and len(r["random_means"])]
            if random_rows:
                randoms = np.vstack([r["random_means"] for r in random_rows])
                weights = np.array([len(r["values"]) for r in random_rows], float)[:, None]
                random_mean = np.nansum(randoms * weights, axis=0) / weights.sum()
                random_p = float(np.mean(random_mean >= item["mean"]))
            else:
                random_p = 1.0
            pos_share = float(np.mean([_mean(r["values"]) > 0 for r in rows if len(r["values"])])) \
                if any(len(r["values"]) for r in rows) else 0.0
            sv = cfg["survival"]
            survives = (len(rows) >= int(sv["min_windows"]) and len(values) >= int(sv["min_oos_trades"])
                        and item["mean"] > 0 and p < alpha and pos_share >= float(sv["min_positive_window_share"])
                        and stock_mean > 0 and month_mean > 0 and random_p < float(sv.get("alpha", .05)))
            abl = []
            depth = len(rows[0]["ablations"])
            for j in range(depth):
                x = np.concatenate([r["ablations"][j] for r in rows])
                name = D.fnames[int(rows[-1]["rule"]["conds"][j][0])]
                abl.append((name, len(x), _mean(x)))
            item.update(t=t, p=p, alpha=alpha, positive_window_share=pos_share, leave_best_stock=stock_mean,
                        best_stock=best_stock, leave_best_month=month_mean, best_month=best_month,
                        random_p=random_p, eligible_idx=idx,
                        trades=int(np.concatenate([r["filled"] for r in rows]).sum()),
                        stocks=int(len(np.unique(D.sym[idx]))), survives=survives,
                        ablations=abl)
        out.append(item)
    out.sort(key=lambda x: (x["kind"] != "trade", not x.get("survives", x.get("stable", False)), -x["mean"]))
    return out


class Reporter:
    def __init__(self, root: Path, D: Data, cfg: dict[str, Any], windows: list[dict[str, Any]],
                 records: list[dict[str, Any]], model_records: list[dict[str, Any]] | None = None):
        self.root, self.D, self.cfg, self.windows, self.records = root, D, cfg, windows, records
        self.model_records = model_records or []
        self.rules = aggregate(records, D, cfg)

    def write(self) -> None:
        self._windows()
        self._rules_csv()
        self._trades_csv()
        self._model_csv()
        (self.root / "REPORT.md").write_text("\n".join(self._markdown()) + "\n", encoding="utf-8")

    def _windows(self) -> None:
        d = self.root / "windows"
        d.mkdir(parents=True, exist_ok=True)
        for w in self.windows:
            (d / f"{w['month']}.json").write_text(json.dumps(w, indent=1), encoding="utf-8")

    def _rules_csv(self) -> None:
        fields = ["id", "kind", "status", "windows", "n", "mean", "baseline_mean", "t", "p", "alpha",
                  "positive_window_share", "trades", "leave_best_stock", "leave_best_month", "random_p", "rule"]
        with (self.root / "rules.csv").open("w", newline="", encoding="utf-8") as fh:
            wr = csv.DictWriter(fh, fieldnames=fields)
            wr.writeheader()
            for x in self.rules:
                wr.writerow({"id": x["id"], "kind": x["kind"],
                             "status": "SURVIVES" if x.get("survives") else ("STABLE" if x.get("stable") else "EXPLORATORY"),
                             "windows": x["windows"], "n": x["n"], "mean": x["mean"],
                             "baseline_mean": x["baseline_mean"], "t": x.get("t", ""), "p": x.get("p", ""),
                             "alpha": x.get("alpha", ""), "positive_window_share": x.get("positive_window_share", ""),
                             "trades": x.get("trades", ""), "leave_best_stock": x.get("leave_best_stock", ""),
                             "leave_best_month": x.get("leave_best_month", ""), "random_p": x.get("random_p", ""),
                             "rule": x["latest_rule"]})

    def _trades_csv(self) -> None:
        fields = ["rule_id", "window", "rank", "symbol", "cross_ist", "plan", "filled", "net_r",
                  "fill_ist", "entry", "stop", "stop_candle_ist", "exit_ist", "exit_reason", "exit_price", "room200_r"]
        with (self.root / "oos_trades.csv").open("w", newline="", encoding="utf-8") as fh:
            wr = csv.DictWriter(fh, fieldnames=fields)
            wr.writeheader()
            for r in self.records:
                if r["kind"] != "trade":
                    continue
                rid, p = _rule_id(r["signature"]), int(r["plan"])
                plan = self.D.plans[p]
                for i in r["eligible_idx"]:
                    detail = self.D.details.get((str(self.D.sym[i]), int(self.D.t[i]), plan), [])
                    row = {"rule_id": rid, "window": r["month"], "rank": r["rank"], "symbol": self.D.sym[i],
                           "cross_ist": self.D.times[i], "plan": plan, "filled": int(self.D.filled[i, p]),
                           "net_r": float(self.D.R[i, p])}
                    if detail:
                        for k, v in zip(fields[8:], detail):
                            row[k] = v
                    wr.writerow(row)

    def _model_csv(self) -> None:
        fields = ["window", "symbol", "cross_ist", "big_probability", "plan", "expected_net_r", "filled", "net_r"]
        with (self.root / "model_oos.csv").open("w", newline="", encoding="utf-8") as fh:
            wr = csv.DictWriter(fh, fieldnames=fields)
            wr.writeheader()
            for r in self.model_records:
                for k, i in enumerate(r["idx"]):
                    p = int(r["plan"][k])
                    wr.writerow({"window": r["month"], "symbol": self.D.sym[i], "cross_ist": self.D.times[i],
                                 "big_probability": float(r["prob"][k]), "plan": self.D.plans[p],
                                 "expected_net_r": float(r["expected"][k]), "filled": int(self.D.filled[i, p]),
                                 "net_r": float(self.D.R[i, p])})

    def _markdown(self) -> list[str]:
        D, cfg = self.D, self.cfg
        tried = sum(w.get("rules_tried", 0) for w in self.windows)
        md = ["# EMA13 x EMA20 bullish-cross condition discovery", "",
              f"{D.n:,} completed-candle crosses on {len(np.unique(D.sym))} stocks; {D.times[0]} to {D.times[-1]} "
              f"(TradingView candle start, IST). CPU/GPU search tried {tried:,} rule candidates across "
              f"{len(self.windows)} monthly walk-forward windows. Thresholds, conditions, and plans were fitted only "
              "from labels/outcomes known before each cutoff, then frozen for the next month.", "",
              "Move labels and executable trade returns are reported separately. FAIL/SMALL/BIG were fixed before "
              f"evaluation: SMALL starts at {cfg['move']['small_atr']} ATR and BIG at {cfg['move']['big_atr']} ATR; "
              "a same-candle favourable/adverse threshold touch is adverse-first. Trade R is net of configured costs "
              "and slippage. A condition is not called profitable unless every survival check passes.", "",
              "Data-quality exclusions (derived research only; raw files unchanged): "
              f"{D.rejections.get('cross_gap_warmup', 0):,} crosses in post-discontinuity warm-up, "
              f"{D.rejections.get('plan_price_discontinuity', 0):,} plan outcomes spanning >20% price discontinuities, "
              f"and {D.rejections.get('plan_risk_below_cost_floor', 0):,} filled plans whose risk was below the "
              "configured cost multiple. ETF-like symbols were removed before extraction.", "",
              "## Conditions predicting a BIG move (out of sample)", "",
              "| Status | Windows | Crosses | BIG rate | All-cross BIG rate | Lift | Latest frozen thresholds |",
              "|---|---:|---:|---:|---:|---:|---|"]
        move = [x for x in self.rules if x["kind"] == "move"][: int(cfg["report"].get("exploratory", 15))]
        for x in move:
            md.append(f"| {'stable' if x['stable'] else 'exploratory'} | {x['windows']} | {x['n']} | {x['mean']:.1%} | "
                      f"{x['baseline_mean']:.1%} | {x['lift']:+.1%} | {x['latest_rule']} |")
        if not move:
            md.append("| no rule had enough causal history | - | - | - | - | - | - |")
        if move:
            x = move[0]
            b = x["buckets"]
            mv = x["moves"]
            md += ["", f"Top move scenario distribution ({x['id']}): FAIL {(b == 0).mean():.1%}, SMALL {(b == 1).mean():.1%}, "
                   f"BIG {(b == 2).mean():.1%}; median MFE {np.nanmedian(mv[:, 0]):.2f} ATR / "
                   f"{np.nanmedian(mv[:, 2]):.2%}, median MAE {np.nanmedian(mv[:, 1]):.2f} ATR / "
                   f"{np.nanmedian(mv[:, 3]):.2%}, median bars-to-MFE {np.nanmedian(mv[:, 4]):.0f}, "
                   f"favourable-first {np.nanmean(mv[:, 5]):.1%}, median executable reach {np.nanmedian(mv[:, 7]):.1%}.", ""]
        md += ["## Executable plans within discovered conditions (out of sample)", "",
               "| Status | Windows | Eligible | Trades | Stocks | Net R/trade | Net R/eligible cross | Same plan all crosses | +Windows | t / p | Random p | Rule and plan |",
               "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|"]
        trade = [x for x in self.rules if x["kind"] == "trade"]
        shown = trade[: int(cfg["report"].get("exploratory", 15))]
        for x in shown:
            per_trade = x["mean"] * x["n"] / x["trades"] if x["trades"] else 0.0
            md.append(f"| {'SURVIVES' if x['survives'] else 'exploratory'} | {x['windows']} | {x['n']} | {x['trades']} | {x['stocks']} | "
                      f"{per_trade:+.3f} | {x['mean']:+.3f} | {x['baseline_mean']:+.3f} | "
                      f"{x['positive_window_share']:.0%} | {x['t']:.2f} / {x['p']:.3g} | {x['random_p']:.3g} | {x['latest_rule']} |")
        if not shown:
            md.append("| no rule had enough causal history | - | - | - | - | - | - | - | - | - | - | - |")
        survivors = [x for x in trade if x["survives"]]
        md += ["", (f"**Conclusion:** {len(survivors)} trade rule(s) survived all checks." if survivors else
                      "**Conclusion:** no trade rule survived all checks. The table shows the strongest exploratory "
                      "candidates and they must not be treated as a profitable rule."), "",
               "Survival requires the configured minimum OOS windows/trades, positive mean net R, Bonferroni-adjusted "
               "one-sided t-test, enough positive windows, positive expectancy after removing the best stock and best "
               "month, and beating comparable random selections. Skip-all is 0R.", ""]
        if shown:
            x = shown[0]
            md += [f"### Drop-one-condition check for {x['id']}", "", "| Removed | Eligible rows | Net R/eligible cross |",
                   "|---|---:|---:|"]
            for name, n, mean in x["ablations"]:
                md.append(f"| {name} | {n} | {mean:+.3f} |")
            md += ["", f"After removing the best stock ({x['best_stock']}): {x['leave_best_stock']:+.3f} R/cross; "
                   f"after removing the best month ({x['best_month']}): {x['leave_best_month']:+.3f} R/cross.", ""]
            md += self._plan_detail(x)
        md += self._model_section()
        md += self._reliance(shown)
        md += ["## Walk-forward windows", "", "| Test month | Training move labels | Closed plan outcomes | Test crosses | Rules tried |",
               "|---|---:|---:|---:|---:|"]
        for w in self.windows:
            md.append(f"| {w['month']} | {w['train_move']} | {w['train_trade_rows']} | {w['test_crosses']} | {w.get('rules_tried', 0)} |")
        md += ["", "Files: `rules.csv` has all pooled rule evidence; `oos_trades.csv` has verifiable OOS examples "
               "with IST timestamps and entry/stop/exit details; `windows/` contains each cutoff summary."]
        return md

    def _model_section(self) -> list[str]:
        md = ["## CUDA-trained walk-forward model", ""]
        if not self.model_records:
            return md + ["Not run (use `--device cuda`; CPU mode keeps only the readable rule search).", ""]
        values = np.concatenate([r["values"] for r in self.model_records])
        filled = np.concatenate([r["filled"] for r in self.model_records])
        idx = np.concatenate([r["idx"] for r in self.model_records])
        t, p = _t_and_p(values)
        per_trade = values.sum() / max(int(filled.sum()), 1)
        md += ["The shallow multi-task network was re-fitted from scratch on CUDA at every cutoff. It predicts "
               "BIG-move probability and expected net R for all 16 plans. It is an OOS benchmark, not a readable "
               "condition; the rule tables remain the interpretation layer.", "",
               f"Pooled OOS: {len(values)} decisions, {int(filled.sum())} filled trades, {len(np.unique(self.D.sym[idx]))} "
               f"stocks, {values.sum():+.2f}R total, {_mean(values):+.3f}R/decision, {per_trade:+.3f}R/trade, "
               f"t={t:.2f}, one-sided p={p:.3g}; skip-all = 0R.", "",
               "| Test month | Training rows | Features | Epochs | Threshold | Decisions | Trades | Net R |",
               "|---|---:|---:|---:|---:|---:|---:|---:|"]
        for r in self.model_records:
            s = r["stats"]
            md.append(f"| {r['month']} | {s['rows']} | {s['features']} | {s['epochs']} | "
                      f"{s['move_threshold']:.3f} | {len(r['values'])} | {int(r['filled'].sum())} | "
                      f"{r['values'].sum():+.2f} |")
        return md + ["", "Every decision is in `model_oos.csv`.", ""]

    def _plan_detail(self, x: dict[str, Any]) -> list[str]:
        """Readable execution definition, per-window evidence, and a few TradingView-verifiable examples."""
        plan = json.loads(x["signature"])[2]
        entry, stop, mgmt = plan.split("|")
        pc = json.loads((REPO / self.cfg["plans_config"]).read_text(encoding="utf-8"))
        entry_text = ("next candle open" if entry == "NEXT_OPEN" else
                      f"causal EMA13 retest, at most {pc['entry']['max_wait']} candles")
        stop_text = (f"last confirmed swing low (k={pc['stops']['swing_k']})" if stop == "SWING" else
                     "lowest low of the completed EMA13-below-EMA20 pullback")
        mg = pc["management"]
        target = {"T2R": f"fixed {mg['target_r']}R", "T200": "live EMA200",
                  "PT200": f"{mg['partial_frac']:.0%} at EMA200, remainder trailed",
                  "TRAIL_CLOSE": "none; exit next open after a close below EMA20"}[mgmt]
        trail = "EMA20 touch after partial" if mgmt == "PT200" else ("EMA20 close, then next open" if mgmt == "TRAIL_CLOSE" else "none")
        md = [f"### Recommended plan details for leading candidate {x['id']}", "",
              f"Rule: `{x['latest_rule']}`. Entry: {entry_text}. Initial stop: {stop_text}. First target: {target}. "
              f"Trail: {trail}. Results below are exploratory unless the main table says SURVIVES.", "",
              "| Test month | Frozen thresholds | Eligible | Trades | Net R/eligible | Same plan all crosses |",
              "|---|---|---:|---:|---:|---:|"]
        for r in x["rows"]:
            md.append(f"| {r['month']} | {r['readable']} | {len(r['values'])} | {int(r['filled'].sum())} | "
                      f"{_mean(r['values']):+.3f} | {_mean(r['baseline_values']):+.3f} |")
        md += ["", "Example OOS trades (TradingView candle-start timestamps, IST):", "",
               "| Stock | Cross | Fill | Entry | Initial stop | Exit | Reason | Net R |",
               "|---|---|---|---:|---:|---|---|---:|"]
        examples = 0
        for r in reversed(x["rows"]):
            p = int(r["plan"])
            for i in r["eligible_idx"]:
                if not self.D.filled[i, p]:
                    continue
                detail = self.D.details.get((str(self.D.sym[i]), int(self.D.t[i]), self.D.plans[p]))
                if not detail:
                    continue
                md.append(f"| {self.D.sym[i]} | {self.D.times[i]} | {detail[0]} | {detail[1]:.2f} | "
                          f"{detail[2]:.2f} ({detail[3]}) | {detail[4]} | {detail[5]} | {detail[6]:+.3f} |")
                examples += 1
                if examples >= int(self.cfg["report"].get("examples", 10)):
                    break
            if examples >= int(self.cfg["report"].get("examples", 10)):
                break
        if not examples:
            md.append("| No filled OOS examples for this candidate | - | - | - | - | - | - | - |")
        return md + [""]

    def _reliance(self, shown: list[dict[str, Any]]) -> list[str]:
        if "RELIANCE" not in set(self.D.sym.tolist()):
            return []
        D = self.D
        rel = D.sym == "RELIANCE"
        b = D.bucket[rel]
        b = b[b >= 0]
        md = ["## RELIANCE separately", "",
              f"{int(rel.sum())} crosses: FAIL {int((b == 0).sum())} ({(b == 0).mean():.1%}), "
              f"SMALL {int((b == 1).sum())} ({(b == 1).mean():.1%}), BIG {int((b == 2).sum())} ({(b == 2).mean():.1%}).", "",
              "Fixed plans on all RELIANCE crosses (descriptive, not walk-forward selection):", "",
              "| Plan | Eligible | Filled | Total net R | Net R/eligible | Net R/trade |",
              "|---|---:|---:|---:|---:|---:|"]
        for p, name in enumerate(D.plans):
            eligible = rel & np.isfinite(D.R[:, p]) & (D.open_end[:, p] == 0)
            filled = eligible & (D.filled[:, p] > 0)
            values = D.R[eligible, p]
            md.append(f"| {name} | {int(eligible.sum())} | {int(filled.sum())} | {values.sum():+.2f} | "
                      f"{_mean(values):+.3f} | {values.sum() / max(int(filled.sum()), 1):+.3f} |")
        if not shown:
            return md + ["", "No OOS trade candidate had enough history.", ""]
        md += ["", "RELIANCE membership in the leading pooled OOS rules:", "",
               "| Rule | Eligible crosses | Trades | Net R/eligible cross |", "|---|---:|---:|---:|"]
        for x in shown[:5]:
            idx = x["eligible_idx"]
            m = self.D.sym[idx] == "RELIANCE"
            vals = np.concatenate([r["values"] for r in x["rows"]])
            fills = np.concatenate([r["filled"] for r in x["rows"]])
            md.append(f"| {x['id']} | {int(m.sum())} | {int(fills[m].sum())} | {_mean(vals[m]):+.3f} |")
        return md + [""]


# ====================================================================== orchestration + CLI
class Research:
    def __init__(self, a: argparse.Namespace):
        from .discover import Discoverer
        from .walk_forward import read_stocks
        self.a = a
        self.cfg, _ = load_cfg(a.spec)
        a.tf = a.tf or self.cfg.get("timeframe", "15m")
        universe_file = REPO / "deploy" / "oracle" / "live" / "universe.txt"
        universe = read_stocks(a.stocks if a.stocks and a.stocks.startswith("@") else "@" + str(universe_file))
        if not a.stocks:
            stocks: list[str] = []
        elif a.stocks.lower() == "all" or a.stocks.startswith("@"):
            stocks = universe
        else:
            stocks = universe[:int(a.stocks)]
        sym = a.symbol.upper().removesuffix("-EQ")
        self.stocks = list(dict.fromkeys(([sym] if sym else []) + stocks))
        self.etf_excluded: list[str] = []
        if (self.cfg.get("data_quality") or {}).get("exclude_etf_heuristic", True):
            from ..m37.run import etf_classes
            classes, _ = etf_classes(self.stocks, REPO / "config" / "m37" / "etf-symbol-heuristic.json")
            self.etf_excluded = [s for s in self.stocks if classes.get(s) == "ETF"]
            self.stocks = [s for s in self.stocks if classes.get(s) != "ETF"]
        self.ckid = checkpoint_id(a.spec)
        import tempfile
        tmp = Path(tempfile.gettempdir()) / "owner_discover_stocks.txt"
        tmp.write_text("\n".join(self.stocks) + "\n", encoding="utf-8")
        name = f"owner-discover-{a.tf}-" + (sym if len(self.stocks) == 1 else f"pool{len(self.stocks)}")
        cfgj = json.loads(Path(a.config).read_text(encoding="utf-8"))
        self.du = Discoverer(a.tf, name, cfgj, "@" + str(tmp), 1)
        self.root, self.log = self.du.root, self.du.log
        self.sdir = self.root / "stocks"
        self.sdir.mkdir(parents=True, exist_ok=True)

    def collect(self) -> None:
        if self.etf_excluded:
            self.log(f"cash-equity scope: excluded {len(self.etf_excluded)} ETF-like symbols using the versioned heuristic")
        todo = [s for s in self.stocks if self.a.fresh or not checkpoint_valid(self.sdir / f"{s}.npz", self.ckid)]
        self.log(f"{len(self.stocks)} stocks: {len(self.stocks) - len(todo)} checkpointed, {len(todo)} to extract")
        t0 = time.monotonic()
        if self.a.workers <= 1 or len(todo) <= 1:
            for k, sym in enumerate(todo, 1):
                try:
                    msg = extract(sym, self.a, str(self.sdir))
                except Exception as exc:  # noqa: BLE001 - one bad stock does not discard completed checkpoints
                    msg = f"{sym}: FAILED {type(exc).__name__}: {exc}"
                self.log(f"[{k}/{len(todo)}] {msg} ({time.monotonic() - t0:.0f}s)")
            return
        from concurrent.futures import ProcessPoolExecutor, as_completed
        with ProcessPoolExecutor(max_workers=self.a.workers) as pool:
            futures = {pool.submit(extract, s, self.a, str(self.sdir)): s for s in todo}
            for k, future in enumerate(as_completed(futures), 1):
                sym = futures[future]
                try:
                    msg = future.result()
                except Exception as exc:  # noqa: BLE001
                    msg = f"{sym}: FAILED {type(exc).__name__}: {exc}"
                elapsed = time.monotonic() - t0
                self.log(f"[{k}/{len(todo)}] {msg} ({elapsed:.0f}s, ~{elapsed / k * (len(todo) - k):.0f}s left)")

    def run(self) -> int:
        self.collect()
        D = Data([self.sdir / f"{s}.npz" for s in self.stocks
                  if checkpoint_valid(self.sdir / f"{s}.npz", self.ckid)])
        if not D.ok:
            self.log("no completed crosses found")
            return 1
        wf = WalkForward(D, self.cfg, self.a.device, self.log)
        actual_device = "CUDA" if wf.search.torch is not None else "CPU"
        self.log(f"walk-forward search on {D.n:,} crosses / {len(D.fnames)} features / {len(D.plans)} plans ({actual_device})")
        records, windows = wf.run()
        Reporter(self.root, D, self.cfg, windows, records, wf.model_records).write()
        self.log(f"report {self.root / 'REPORT.md'}")
        return 0


def main(argv: list[str] | None = None) -> int:
    from .tune import CONFIG
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--symbol", default="RELIANCE", help="verification symbol, always included; empty disables")
    ap.add_argument("--tf", default=None)
    ap.add_argument("--stocks", default=None, help="N, all, or @file; verification symbol is also included")
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    ap.add_argument("--spec", default=str(SPEC))
    ap.add_argument("--config", default=str(REPO / CONFIG))
    ap.add_argument("--fresh", action="store_true", help="ignore per-stock extraction checkpoints")
    a = ap.parse_args(argv)
    research = Research(a)
    try:
        return research.run()
    finally:
        research.du.close()


if __name__ == "__main__":
    sys.exit(main())

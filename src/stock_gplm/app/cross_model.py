"""S59 pooled EMA13 x EMA20 condition, exit, and stop research tool.

This module builds research artefacts only.  It never edits provider data and it
does not place orders.  Phase one is resumable per symbol/timeframe; phase two
uses development-only chronological CV and opens the embargoed test window once.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import itertools
import json
import math
import os
import sys
import time
from collections import deque
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

from . import cross_lab, minute_sources
from .compute import Backend, resolve
from .gate_stats import benjamini_hochberg, hypothesis_seed

REPO = Path(__file__).resolve().parents[3]
DEFAULT_CONFIG = REPO / "config/research/cross_model.json"
CONTRACT = "stock-gplm.cross-model.v1"
SIDES = {"long": 1, "short": -1}


def _path(value: str | Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else (REPO / path).resolve()


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    tmp.replace(path)


def _atomic_csv_gz(path: Path, frame: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    frame.to_csv(tmp, index=False, compression="gzip")
    tmp.replace(path)


@contextmanager
def _file_lock(path: Path, stale_seconds: float) -> Iterable[None]:
    """Small cross-process lock; an abandoned lock is reclaimable on resume."""
    path.parent.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {time.time()}\n".encode())
            os.close(fd)
            break
        except (FileExistsError, PermissionError):
            # Windows raises PermissionError while another process is deleting the lock.
            try:
                if time.time() - path.stat().st_mtime > stale_seconds:
                    path.unlink(missing_ok=True)
                    continue
            except (FileNotFoundError, PermissionError):
                time.sleep(0.1)
                continue
            time.sleep(0.1)
    try:
        yield
    finally:
        for _ in range(50):
            try:
                path.unlink(missing_ok=True)
                break
            except PermissionError:
                time.sleep(0.1)


def load_config(path: Path = DEFAULT_CONFIG) -> dict[str, Any]:
    cfg = json.loads(path.read_text(encoding="utf-8"))
    if cfg.get("contract") != CONTRACT:
        raise ValueError(f"{path}: expected contract {CONTRACT!r}")
    return cfg


def config_hash(cfg: Mapping[str, Any]) -> str:
    payload = json.dumps(cfg, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:20]


def backend_evidence(backend: Backend) -> dict[str, Any]:
    return {"name": backend.name, "label": backend.label, "reason": backend.reason,
            "stats": dict(backend.stats), "memory": backend.memory() if backend.is_gpu else {}}


def expand_plans(cfg: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return the complete entry x exit x stop grid with stable identifiers."""
    grid = cfg["plan_grid"]
    entries: list[dict[str, Any]] = ([{"entry": "next_open"}] if grid["entry"].get("next_open", False) else [])
    entries += [{"entry": "pullback", "near_atr": float(x)} for x in grid["entry"].get("pullback_near_atr", [])]
    exits: list[dict[str, Any]] = []
    exits += [{"exit": "owner", "e200_atr": float(x)} for x in grid["exit"].get("owner_e200_atr", [])]
    exits += [{"exit": str(name)} for name in grid["exit"].get("fixed", [])]
    exits += [{"exit": "rr", "rr": float(x)} for x in grid["exit"].get("rr", [])]
    exits += [{"exit": "atr_trail", "trail_atr": float(x)} for x in grid["exit"].get("atr_trail", [])]
    exits += [{"exit": "be_e20", "be_trigger_r": float(x),
               **({"be_cover_costs": True} if grid["exit"].get("be_cover_costs", False) else {})}
              for x in grid["exit"].get("be_e20_trigger_r", [])]
    stops: list[dict[str, Any]] = []
    stops += [{"stop": "swing", "swing_offset_atr": float(x)} for x in grid["stop"].get("swing_offset_atr", [])]
    stops += [{"stop": "atr", "stop_atr": float(x)} for x in grid["stop"].get("atr", [])]
    plans: list[dict[str, Any]] = []
    for entry, exit_, stop in itertools.product(entries, exits, stops):
        plan = {**entry, **exit_, **stop}
        bits = [plan["entry"]]
        if "near_atr" in plan:
            bits.append(f"near{plan['near_atr']:g}")
        bits.append(plan["exit"])
        for key in ("e200_atr", "rr", "trail_atr"):
            if key in plan:
                bits.append(f"{key}{plan[key]:g}")
        if "be_trigger_r" in plan:
            bits.append(f"trig{plan['be_trigger_r']:g}")
        bits.append(plan["stop"])
        if plan["stop"] == "swing":
            bits.append(f"off{plan['swing_offset_atr']:g}")
        else:
            bits.append(f"atr{plan['stop_atr']:g}")
        plan["plan_id"] = "__".join(bits)
        plans.append(plan)
    if len({p["plan_id"] for p in plans}) != len(plans):
        raise ValueError("plan grid produced duplicate identifiers")
    return plans


def _rma(series: pd.Series, n: int) -> pd.Series:
    return series.ewm(alpha=1 / n, adjust=False).mean()


def _liquidity(frame: pd.DataFrame, cfg: Mapping[str, Any]) -> tuple[pd.Series, pd.Series]:
    traded = (frame.close * frame.volume).rolling(20, min_periods=1).mean()
    buckets = sorted(cfg["liquidity_buckets"], key=lambda x: float(x["min_traded_value_inr"]), reverse=True)
    names = np.full(len(frame), str(buckets[-1]["name"]), dtype=object)
    bps = np.full(len(frame), float(buckets[-1]["bps"]), dtype=float)
    remaining = np.ones(len(frame), dtype=bool)
    for item in buckets:
        hit = remaining & (traded.to_numpy(float) >= float(item["min_traded_value_inr"]))
        names[hit], bps[hit], remaining[hit] = str(item["name"]), float(item["bps"]), False
    return pd.Series(names, frame.index), pd.Series(bps, frame.index)


def event_features(
    bars: pd.DataFrame,
    minutes: pd.DataFrame,
    tf_minutes: int,
    daily: pd.DataFrame | None,
    cfg: Mapping[str, Any],
    market_bars: pd.DataFrame | None = None,
    market_daily: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Causal bar features and every EMA13x20 cross (one row per side event)."""
    dstates = cross_lab.daily_states(daily if daily is not None else pd.DataFrame(), minutes)
    feat = cross_lab.features(bars, minutes, tf_minutes, 13, 20, dstates)
    c, h, l = bars.close, bars.high, bars.low
    feat["dist_e20_atr"] = (c - feat.e20) / feat.atr
    feat["plus_di"] = 100 * _rma(pd.Series(np.where((h.diff() > -l.diff()) & (h.diff() > 0), h.diff(), 0.0), index=bars.index), 14) / feat.atr
    feat["minus_di"] = 100 * _rma(pd.Series(np.where((-l.diff() > h.diff()) & (-l.diff() > 0), -l.diff(), 0.0), index=bars.index), 14) / feat.atr
    crossed = (feat.ef > feat.es).astype(int).diff().fillna(0).ne(0)
    feat["crosses_50"] = crossed.rolling(50).sum()
    up = (feat.ef > feat.es).to_numpy(bool)
    swing = np.full(len(bars), np.nan)
    for i in np.flatnonzero(crossed.to_numpy()):
        j = i - 1
        while j > 0 and up[j] != up[i]:
            j -= 1
        swing[i] = bars.low.iloc[j + 1:i + 1].min() if up[i] else bars.high.iloc[j + 1:i + 1].max()
    feat["swing"] = swing
    side = np.where(up, 1, -1)
    feat["swing_stop_atr"] = (c.to_numpy() - swing) * side / feat.atr.to_numpy()
    feat["e200_ahead_atr"] = (feat.e200.to_numpy() - c.to_numpy()) * side / feat.atr.to_numpy()
    liquidity, slip = _liquidity(bars, cfg)
    feat["liquidity_bucket"] = liquidity
    bucket_order = {str(item["name"]): i for i, item in enumerate(reversed(cfg["liquidity_buckets"]))}
    feat["liquidity_bucket_code"] = liquidity.map(bucket_order).astype(float)
    feat["slippage_bps"] = slip
    feat = add_rsi_divergence_features(feat, bars, side)
    feat = add_market_features(feat, bars, market_bars, market_daily, tf_minutes)
    events = feat.loc[crossed].copy()
    events.insert(0, "side", side[crossed.to_numpy()])
    events.insert(0, "i", np.flatnonzero(crossed.to_numpy()))
    events.insert(0, "signal", events.index)
    # Directional values have the same interpretation for long and short.
    for col in (set(cross_lab.DIRECTIONAL) | {"dist_e20_atr", "rsi_pivot_gap"}) & set(events.columns):
        events[col] = events[col].to_numpy(float) * events.side.to_numpy(float)
    for col in cross_lab.MIRRORED & set(events.columns):
        events[col] = np.where(events.side.eq(1), events[col], 100 - events[col])
    events["timeframe_minutes"] = tf_minutes
    return feat, events.reset_index(drop=True)


def add_rsi_divergence_features(feat: pd.DataFrame, bars: pd.DataFrame, side: np.ndarray) -> pd.DataFrame:
    """Add confirmed, causal RSI(14) pivot divergences for each bar."""
    out = feat.copy()
    rsi = cross_lab._rsi(bars.close.astype(float), 14).to_numpy(float)
    low, high = bars.low.to_numpy(float), bars.high.to_numpy(float)
    n = len(bars)
    bull_regular = np.zeros(n, dtype=float)
    bull_hidden = np.zeros(n, dtype=float)
    bear_regular = np.zeros(n, dtype=float)
    bear_hidden = np.zeros(n, dtype=float)
    age = np.full(n, np.nan)
    gap = np.full(n, np.nan)
    low_pivots: deque[int] = deque()
    high_pivots: deque[int] = deque()
    for i in range(n):
        p = i - 3
        if p >= 3:
            if np.isfinite(low[p]) and low[p] == np.nanmin(low[p - 3:p + 4]):
                low_pivots.append(p)
            if np.isfinite(high[p]) and high[p] == np.nanmax(high[p - 3:p + 4]):
                high_pivots.append(p)
        while low_pivots and low_pivots[0] < i - 79:
            low_pivots.popleft()
        while high_pivots and high_pivots[0] < i - 79:
            high_pivots.popleft()
        recent_lows = [x for x in low_pivots if np.isfinite(rsi[x])][-2:]
        recent_highs = [x for x in high_pivots if np.isfinite(rsi[x])][-2:]
        if len(recent_lows) == 2:
            a, b = recent_lows
            bull_regular[i] = float(low[b] < low[a] and rsi[b] > rsi[a])
            bull_hidden[i] = float(low[b] > low[a] and rsi[b] < rsi[a])
        if len(recent_highs) == 2:
            a, b = recent_highs
            bear_regular[i] = float(high[b] > high[a] and rsi[b] < rsi[a])
            bear_hidden[i] = float(high[b] < high[a] and rsi[b] > rsi[a])
        pivots = recent_lows if side[i] == 1 else recent_highs
        if len(pivots) == 2:
            a, b = pivots
            age[i] = i - b
            gap[i] = rsi[b] - rsi[a]
    out["rsi_div_bull_regular"] = bull_regular
    out["rsi_div_bull_hidden"] = bull_hidden
    out["rsi_div_bear_regular"] = bear_regular
    out["rsi_div_bear_hidden"] = bear_hidden
    out["rsi_div_age_bars"] = age
    out["rsi_pivot_gap"] = gap
    out["div_with_trade"] = np.where(side == 1, bull_regular, bear_regular)
    out["div_hidden_with_trade"] = np.where(side == 1, bull_hidden, bear_hidden)
    out["div_against_trade"] = np.where(side == 1, bear_regular, bull_regular)
    return out


def add_market_features(feat: pd.DataFrame, bars: pd.DataFrame, market_bars: pd.DataFrame | None,
                        market_daily: pd.DataFrame | None, tf_minutes: int) -> pd.DataFrame:
    """Attach causal NIFTY 50 regime values at each stock signal bar."""
    out = feat.copy()
    names = ("nifty_tf_close_e20", "nifty_tf_close_e200", "nifty_daily_close_e20",
             "nifty_daily_close_e200", "nifty_vol20_pct", "nifty_day_change")
    for name in names:
        out[name] = np.nan
    if market_bars is not None and len(market_bars):
        nc = market_bars.close.astype(float)
        same_tf = pd.DataFrame(index=market_bars.index)
        same_tf["nifty_tf_close_e20"] = nc / nc.ewm(span=20, adjust=False).mean() - 1
        same_tf["nifty_tf_close_e200"] = nc / nc.ewm(span=200, adjust=False).mean() - 1
        first = market_bars.open.groupby(market_bars.index.normalize()).transform("first")
        same_tf["nifty_day_change"] = nc / first - 1
        same_tf["_source_ts"] = market_bars.index
        aligned = same_tf.reindex(bars.index, method="ffill")
        # Never carry a value from a later timestamp or a prior intraday session.
        if tf_minutes < cross_lab.SESSION_MINUTES:
            same_day = pd.DatetimeIndex(aligned["_source_ts"]).normalize() == bars.index.normalize()
            aligned.loc[~same_day, [x for x in same_tf if x != "_source_ts"]] = np.nan
        for name in (x for x in same_tf if x != "_source_ts"):
            out[name] = aligned[name].to_numpy()
    if market_daily is not None and len(market_daily):
        daily_close = market_daily.close.astype(float)
        prior = daily_close.shift(1)
        d = pd.DataFrame(index=market_daily.index)
        d["nifty_daily_close_e20"] = prior / daily_close.ewm(span=20, adjust=False).mean().shift(1) - 1
        d["nifty_daily_close_e200"] = prior / daily_close.ewm(span=200, adjust=False).mean().shift(1) - 1
        vol = daily_close.pct_change().rolling(20, min_periods=5).std().shift(1)
        d["nifty_vol20_pct"] = vol.expanding(min_periods=5).rank(pct=True)
        key = bars.index.normalize()
        aligned_daily = d.reindex(key, method="ffill")
        aligned_daily.index = bars.index
        for name in d:
            out[name] = aligned_daily[name].to_numpy()
    return out


def eligible_events(events: pd.DataFrame, tf: str) -> pd.DataFrame:
    """Apply market-structure eligibility that is independent of a plan."""
    return events[events.side.eq(1)].reset_index(drop=True) if tf == "1d" else events.reset_index(drop=True)


def random_entry_events(
    bars: pd.DataFrame, feat: pd.DataFrame, crosses: pd.DataFrame, tf: str, cfg: Mapping[str, Any], seed_key: str
) -> pd.DataFrame:
    """Deterministic eligible non-cross entries used only for the final null."""
    if crosses.empty:
        return crosses.copy()
    up = (feat.ef > feat.es).to_numpy(bool)
    crossed = np.r_[False, up[1:] != up[:-1]]
    hm = np.array([x.strftime("%H:%M") for x in bars.index])
    short_limit = (bars["_short_last_entry"].astype(str).to_numpy() if "_short_last_entry" in bars
                   else np.full(len(bars), str(cfg["session"].get("short_last_entry", "14:45")), dtype=object))
    day = bars.index.normalize().to_numpy()
    rng = np.random.default_rng(hypothesis_seed(seed_key))
    picked: list[pd.DataFrame] = []
    multiplier = int(cfg.get("random_entry_pool_multiplier", 2))
    for side in tuple(int(x) for x in cfg.get("sides", [1, -1])):
        if side == -1 and tf == "1d":
            continue
        candidates = np.arange(201, len(bars) - 1)
        candidates = candidates[(~crossed[candidates]) & np.isfinite(feat.atr.to_numpy(float)[candidates])]
        if side == 1:
            candidates = candidates[up[candidates]]
        else:
            ok = (~up[candidates]) & (hm[candidates] <= short_limit[candidates])
            ok &= day[candidates + 1] == day[candidates]
            candidates = candidates[ok]
        wanted = multiplier * int(crosses.side.eq(side).sum())
        if wanted <= 0 or not len(candidates):
            continue
        chosen = np.sort(rng.choice(candidates, min(wanted, len(candidates)), replace=False))
        rows = feat.iloc[chosen].copy()
        rows.insert(0, "side", side)
        rows.insert(0, "i", chosen)
        rows.insert(0, "signal", rows.index)
        # At a non-cross bar, the analogous swing is the extreme of the last
        # completed opposite EMA run, known at this bar.
        swing = []
        for i in chosen:
            regime_start = i
            while regime_start > 0 and up[regime_start - 1] == up[i]:
                regime_start -= 1
            prior_start = regime_start - 1
            while prior_start > 0 and up[prior_start - 1] != up[i]:
                prior_start -= 1
            if regime_start <= 0:
                swing.append(np.nan)
            elif side == 1:
                swing.append(float(bars.low.iloc[prior_start:regime_start].min()))
            else:
                swing.append(float(bars.high.iloc[prior_start:regime_start].max()))
        rows["swing"] = swing
        rows["swing_stop_atr"] = (bars.close.iloc[chosen].to_numpy() - np.asarray(swing)) * side / rows.atr.to_numpy()
        rows["e200_ahead_atr"] = (rows.e200.to_numpy() - bars.close.iloc[chosen].to_numpy()) * side / rows.atr.to_numpy()
        for col in (set(cross_lab.DIRECTIONAL) | {"dist_e20_atr", "rsi_pivot_gap"}) & set(rows.columns):
            rows[col] = rows[col].to_numpy(float) * side
        for col in cross_lab.MIRRORED & set(rows.columns):
            rows[col] = rows[col] if side == 1 else 100 - rows[col]
        rows["timeframe_minutes"] = cross_lab.tf_minutes(tf)
        picked.append(rows.reset_index(drop=True))
    return pd.concat(picked, ignore_index=True) if picked else crosses.iloc[0:0].copy()


def _entry_indices(
    bars: pd.DataFrame, feat: pd.DataFrame, events: pd.DataFrame, plans: Sequence[Mapping[str, Any]], settings: Mapping[str, Any]
) -> np.ndarray:
    n_events, n_plans = len(events), len(plans)
    out = np.full((n_events, n_plans), -1, dtype=np.int64)
    o, h, l, c = (bars[x].to_numpy(float) for x in ("open", "high", "low", "close"))
    del o
    e13, ef, es, atr = (feat[x].to_numpy(float) for x in ("e13", "ef", "es", "atr"))
    up = ef > es
    days = bars.index.normalize().to_numpy()
    hm = np.array([x.strftime("%H:%M") for x in bars.index])
    last_short = (bars["_short_last_entry"].astype(str).to_numpy() if "_short_last_entry" in bars
                  else np.full(len(bars), str(settings.get("short_last_entry", "14:45")), dtype=object))
    for e, (_, row) in enumerate(events.iterrows()):
        i, side = int(row.i), int(row.side)
        for p, plan in enumerate(plans):
            q = i
            if plan["entry"] == "pullback" and abs(c[i] - e13[i]) > float(plan["near_atr"]) * atr[i]:
                q = -1
                max_wait = int(settings.get("pullback_max_wait", 400))
                for k in range(i + 1, min(len(bars) - 1, i + 1 + max_wait)):
                    if up[k] != up[i] or (side == -1 and (days[k] != days[i] or hm[k] > last_short[k])):
                        break
                    if (side == 1 and l[k] <= e13[k] and c[k] > e13[k]) or (side == -1 and h[k] >= e13[k] and c[k] < e13[k]):
                        q = k
                        break
            if q < 0 or q + 1 >= len(bars):
                continue
            ei = q + 1
            if side == -1 and (days[ei] != days[q] or hm[q] > last_short[q] or hm[ei] > last_short[ei]):
                continue
            out[e, p] = ei
    return out


@dataclass(frozen=True)
class SimulationArrays:
    entry_i: np.ndarray
    exit_i: np.ndarray
    entry: np.ndarray
    stop: np.ndarray
    exit: np.ndarray
    net_r: np.ndarray
    reason: np.ndarray


def _simulate_grid(
    bars: pd.DataFrame,
    feat: pd.DataFrame,
    events: pd.DataFrame,
    plans: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any],
    costs: tuple[float, float],
    *,
    backend: Backend,
) -> SimulationArrays:
    """Vectorise state over event x plan; the time axis is scanned once."""
    shape = (len(events), len(plans))
    entry_i = _entry_indices(bars, feat, events, plans, settings)
    exit_i = np.full(shape, -1, np.int64)
    entry = np.full(shape, np.nan)
    stop = np.full(shape, np.nan)
    exit_price = np.full(shape, np.nan)
    net_r = np.full(shape, np.nan)
    reason = np.full(shape, "", dtype=object)
    if not shape[0] or not shape[1]:
        return SimulationArrays(entry_i, exit_i, entry, stop, exit_price, net_r, reason)
    o, h, l, c = (bars[x].to_numpy(float) for x in ("open", "high", "low", "close"))
    atr, e20, e200, ef, es = (feat[x].to_numpy(float) for x in ("atr", "e20", "e200", "ef", "es"))
    sides = events.side.to_numpy(int)[:, None]
    sig_i = events.i.to_numpy(int)[:, None]
    plan_stop_atr = np.array([float(p.get("stop_atr", np.nan)) for p in plans])[None, :]
    plan_swing_off = np.array([float(p.get("swing_offset_atr", 0)) for p in plans])[None, :]
    swing_kind = np.array([p["stop"] == "swing" for p in plans])[None, :]
    plan_exit = np.array([p["exit"] for p in plans], dtype=object)[None, :]
    rr = np.array([float(p.get("rr", np.nan)) for p in plans])[None, :]
    trail_mult = np.array([float(p.get("trail_atr", np.nan)) for p in plans])[None, :]
    owner_dist = np.array([float(p.get("e200_atr", np.nan)) for p in plans])[None, :]
    be_trigger = np.array([float(p.get("be_trigger_r", np.nan)) for p in plans])[None, :]
    be_cover_costs = np.array([bool(p.get("be_cover_costs", False)) for p in plans])[None, :]
    max_bars = np.array([int(settings["max_bars"].get(str(settings["timeframe"]), settings["max_bars"]["default"])) for _ in plans])[None, :]
    rows, cols = np.indices(shape)
    valid = entry_i >= 0
    entry[valid] = o[entry_i[valid]]
    q = np.maximum(entry_i - 1, 0)
    # Cross events carry the same swing as feat.swing at their signal bar, while
    # random_entry_events computes a causal swing for each non-cross bar.
    event_swing = (events["swing"].to_numpy(float) if "swing" in events
                   else feat.swing.to_numpy(float)[events.i.to_numpy(int)])[:, None]
    q_atr = atr[q]
    stop[:, :] = np.where(swing_kind, event_swing - sides * plan_swing_off * q_atr, entry - sides * plan_stop_atr * q_atr)
    risk = (entry - stop) * sides
    valid &= np.isfinite(risk) & (risk > 0)
    entry_i[~valid] = -1
    stop[~valid] = np.nan
    target = entry + sides * rr * risk
    owner_target = (e200[q] - entry) * sides >= owner_dist * q_atr
    active = np.zeros(shape, dtype=bool)
    best = entry.copy()
    current_stop = stop.copy()
    armed = np.zeros(shape, dtype=bool)
    day = bars.index.normalize().to_numpy()
    hm = np.array([x.strftime("%H:%M") for x in bars.index])
    squareoff = (bars["_squareoff"].astype(str).to_numpy() if "_squareoff" in bars
                 else np.full(len(bars), str(settings.get("squareoff", "15:15")), dtype=object))
    long_overnight = bool(settings.get("long_overnight", True))

    use_gpu = backend.is_gpu  # recorded only; the compacted loop runs on NumPy
    # Rows (events) that start a trade at bar k, and the last bar any plan of a row enters.
    start_rows: dict[int, set[int]] = {}
    vr, vc = np.nonzero(valid)
    for r, k0 in zip(vr.tolist(), entry_i[vr, vc].tolist()):
        start_rows.setdefault(int(k0), set()).add(int(r))
    last_entry = np.where(valid, entry_i, -1).max(axis=1)
    live: set[int] = set()
    for k in range(len(bars)):
        new_rows = start_rows.get(k)
        if new_rows:
            live.update(new_rows)
        if not live:
            continue
        R = np.fromiter(sorted(live), dtype=np.int64)
        sd = sides[R]
        ei = entry_i[R]
        A = active[R] | (valid[R] & (ei == k))
        ex_px, ex_i, ex_rs = exit_price[R], exit_i[R], reason[R]
        cs, bst, tgt, ot, arm = current_stop[R], best[R], target[R], owner_target[R], armed[R]
        sub_shape = A.shape
        if A.any():
            same_day = (sd == -1) | (not long_overnight)
            e_days = day[np.maximum(ei, 0)]
            sq = A & same_day & ((day[k] != e_days) | (hm[k] >= squareoff[k]))
            if sq.any():
                px = np.broadcast_to(np.where(day[k] == e_days, o[k], c[max(k - 1, 0)]), sub_shape)
                ex_px[sq], ex_i[sq], ex_rs[sq], A[sq] = px[sq], k, "squareoff", False
        if A.any():
            hit_stop = A & np.where(sd > 0, l[k] <= cs, h[k] >= cs)
            if hit_stop.any():
                px = np.where(sd > 0, np.minimum(o[k], cs), np.maximum(o[k], cs))
                stop_reason = np.where(arm, "breakeven", "stop")
                ex_px[hit_stop], ex_i[hit_stop], ex_rs[hit_stop], A[hit_stop] = (
                    px[hit_stop], k, stop_reason[hit_stop], False)
        if A.any():
            be_mask = A & (plan_exit == "be_e20") & arm
            ep20 = e20[max(k - 1, 0)]
            hit_be = be_mask & np.where(sd > 0, l[k] <= ep20, h[k] >= ep20)
            if hit_be.any():
                px = np.where(sd > 0, np.minimum(o[k], ep20), np.maximum(o[k], ep20))
                px = np.broadcast_to(px, sub_shape)
                ex_px[hit_be], ex_i[hit_be], ex_rs[hit_be], A[hit_be] = px[hit_be], k, "be_e20", False
        if A.any():
            reverse = (ef[k] > es[k]) != (sd > 0)
            ep = e200[max(k - 1, 0)]
            predicates = {
                "ema20": (c[k] - e20[k]) * sd < 0,
                "reverse_cross": reverse,
                "ema200_only": np.where(sd > 0, h[k] >= ep, l[k] <= ep),
                "rr": np.where(sd > 0, h[k] >= tgt, l[k] <= tgt),
                "owner": np.where(ot, np.where(sd > 0, h[k] >= ep, l[k] <= ep), (c[k] - e20[k]) * sd < 0),
            }
            for kind, pred in predicates.items():
                hit = A & (plan_exit == kind) & pred
                if not hit.any():
                    continue
                if kind == "rr":
                    px = np.where(sd > 0, np.maximum(o[k], tgt), np.minimum(o[k], tgt))
                elif kind in {"ema20", "reverse_cross"}:
                    px = np.full(sub_shape, c[k])
                elif kind == "owner":
                    target_px = np.where(sd > 0, np.maximum(o[k], ep), np.minimum(o[k], ep))
                    px = np.where(ot, target_px, c[k])
                else:
                    px = np.where(sd > 0, np.maximum(o[k], ep), np.minimum(o[k], ep))
                px = np.broadcast_to(px, sub_shape)
                ex_px[hit], ex_i[hit], ex_rs[hit], A[hit] = px[hit], k, kind, False
        if A.any():
            trigger = entry[R] + sd * be_trigger * risk[R]
            arm_now = A & (plan_exit == "be_e20") & ~arm & np.where(sd > 0, h[k] >= trigger, l[k] <= trigger)
            if arm_now.any():
                slip_rate = costs[0] + 2 * (events.slippage_bps.to_numpy(float)[R, None]
                                                - float(settings.get("base_slippage_bps", 5.0))) / 1e4
                covered = entry[R] + sd * entry[R] * slip_rate
                new_stop = np.where(be_cover_costs, covered, entry[R])
                cs = np.where(arm_now, new_stop, cs)
                arm |= arm_now
            trail_mask = A & (plan_exit == "atr_trail")
            if trail_mask.any():
                bst = np.where(trail_mask, np.where(sd > 0, np.maximum(bst, h[k]), np.minimum(bst, l[k])), bst)
                proposed = np.where(sd > 0, bst - trail_mult * atr[k], bst + trail_mult * atr[k])
                cs = np.where(trail_mask, np.where(sd > 0, np.maximum(cs, proposed), np.minimum(cs, proposed)), cs)
            timed = A & ((k - ei) >= max_bars)
            if timed.any():
                ex_px[timed], ex_i[timed], ex_rs[timed], A[timed] = c[k], k, "max_bars", False
        exit_price[R], exit_i[R], reason[R] = ex_px, ex_i, ex_rs
        active[R], current_stop[R], best[R], armed[R] = A, cs, bst, arm
        finished = R[~A.any(axis=1) & (last_entry[R] <= k)]
        if len(finished):
            live.difference_update(finished.tolist())
    done = exit_i >= 0
    overnight = np.zeros(shape, dtype=bool)
    overnight[done] = day[exit_i[done]] != day[entry_i[done]]
    slip = events.slippage_bps.to_numpy(float)[:, None]
    base_slip = float(settings.get("base_slippage_bps", 5.0))
    intraday_cost = costs[0] + 2 * (slip - base_slip) / 1e4
    delivery_cost = costs[1] + 2 * (slip - base_slip) / 1e4
    rate = np.where(overnight, delivery_cost, intraday_cost)
    gross = (exit_price - entry) * sides
    net_r[done] = ((gross - rate * entry) / risk)[done]
    if use_gpu:
        backend.sync()
        backend.stats["gpu_calls"] += 1
    return SimulationArrays(entry_i, exit_i, entry, stop, exit_price, net_r, reason)


def simulate_plan_grid_numpy(
    bars: pd.DataFrame, feat: pd.DataFrame, events: pd.DataFrame, plans: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any], costs: tuple[float, float]
) -> SimulationArrays:
    return _simulate_grid(bars, feat, events, plans, settings, costs, backend=Backend("cpu", "cpu (NumPy)", "test"))


def simulate_plan_grid_torch(
    bars: pd.DataFrame, feat: pd.DataFrame, events: pd.DataFrame, plans: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any], costs: tuple[float, float], device: str = "gpu"
) -> SimulationArrays:
    return _simulate_grid(bars, feat, events, plans, settings, costs, backend=resolve(device))


def outcomes_frame(events: pd.DataFrame, plans: Sequence[Mapping[str, Any]], sim: SimulationArrays, symbol: str, tf: str) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    feature_cols = [c for c in events.columns if c not in {"i", "signal"}]
    for e, event in events.iterrows():
        for p, plan in enumerate(plans):
            row = {"symbol": symbol, "timeframe": tf, "signal": event.signal, "signal_i": int(event.i),
                   "plan_id": plan["plan_id"], "entry_i": int(sim.entry_i[e, p]), "exit_i": int(sim.exit_i[e, p]),
                   "entry_price": sim.entry[e, p], "stop_price": sim.stop[e, p], "exit_price": sim.exit[e, p],
                   "net_r": sim.net_r[e, p], "exit_reason": sim.reason[e, p],
                   "outcome_status": ("closed" if np.isfinite(sim.net_r[e, p]) else
                                      "not_entered" if sim.entry_i[e, p] < 0 else "open_at_data_end"),
                   "entry_type": plan["entry"], "exit_type": plan["exit"], "stop_type": plan["stop"]}
            row.update({c: event[c] for c in feature_cols})
            rows.append(row)
    return pd.DataFrame(rows)


def compact_paths(cache_dir: Path, symbol: str, tf: str) -> dict[str, Path]:
    prefix = cache_dir / f"{symbol}__{tf}"
    return {"events": prefix.with_suffix(".events.csv.gz"), "outcomes": prefix.with_suffix(".outcomes.npy"),
            "plans": prefix.with_suffix(".plans.json"), "done": prefix.with_suffix(".done.json")}


def write_compact_unit(cache_dir: Path, symbol: str, tf: str, events: pd.DataFrame,
                       plans: Sequence[Mapping[str, Any]], outcomes: np.ndarray) -> dict[str, Path]:
    """Atomically store one event row plus one float32 outcome per plan."""
    if outcomes.shape != (len(events), len(plans)):
        raise ValueError("compact outcome matrix shape does not match events x plans")
    paths = compact_paths(cache_dir, symbol, tf)
    _atomic_csv_gz(paths["events"], events)
    tmp = paths["outcomes"].with_name(paths["outcomes"].name + ".tmp")
    with tmp.open("wb") as handle:
        np.save(handle, np.asarray(outcomes, dtype=np.float32), allow_pickle=False)
    tmp.replace(paths["outcomes"])
    _atomic_json(paths["plans"], {"plan_ids": [str(x["plan_id"]) for x in plans]})
    return paths


def read_compact_unit(events_path: Path, plan_ids: Sequence[str] | None = None) -> pd.DataFrame:
    stem = str(events_path)[:-len(".events.csv.gz")]
    outcome_path, plans_path = Path(stem + ".outcomes.npy"), Path(stem + ".plans.json")
    events = pd.read_csv(events_path, low_memory=False)
    stored = json.loads(plans_path.read_text(encoding="utf-8"))["plan_ids"]
    wanted = list(stored if plan_ids is None else plan_ids)
    indices = [stored.index(x) for x in wanted if x in stored]
    matrix = np.load(outcome_path, mmap_mode="r", allow_pickle=False)
    pieces: list[pd.DataFrame] = []
    for plan_id, col in zip([x for x in wanted if x in stored], indices, strict=True):
        part = events.copy()
        part["plan_id"] = plan_id
        part["net_r"] = np.asarray(matrix[:, col], dtype=np.float32)
        pieces.append(part)
    return pd.concat(pieces, ignore_index=True) if pieces else events.iloc[0:0].copy()


def split_by_date(frame: pd.DataFrame, tf: str, cfg: Mapping[str, Any]) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    dates = pd.to_datetime(frame.signal).dt.normalize()
    split = cfg["split"]
    cutoff = pd.Timestamp(split.get("development_end", split.get("daily_cutoff" if tf == "1d" else "minute_cutoff", "2023-12-31")))
    test_start = pd.Timestamp(split["test_start"]) if "test_start" in split else cutoff + pd.Timedelta("1D")
    dev = frame[dates <= cutoff].copy()
    after = sorted(d for d in dates[dates >= test_start].unique())
    embargo_dates = set(after[:int(cfg["split"].get("embargo_sessions", 1))])
    embargo = frame[dates.isin(embargo_dates)].copy()
    test = frame[(dates >= test_start) & ~dates.isin(embargo_dates)].copy()
    dev_keys = set(zip(dev.symbol, pd.to_datetime(dev.signal).dt.normalize())) if len(dev) else set()
    test_keys = set(zip(test.symbol, pd.to_datetime(test.signal).dt.normalize())) if len(test) else set()
    if dev_keys & test_keys:
        raise AssertionError("symbol-date leaked across development and test")
    return dev, embargo, test


def chronological_date_folds(frame: pd.DataFrame, folds: int) -> list[tuple[np.ndarray, np.ndarray]]:
    normalized = pd.to_datetime(frame.signal).dt.normalize()
    dates = pd.DatetimeIndex(normalized.unique()).sort_values().to_numpy(dtype="datetime64[ns]")
    if len(dates) < 3:
        return []
    blocks = [x for x in np.array_split(dates, min(folds + 1, len(dates))) if len(x)]
    row_dates = normalized.to_numpy(dtype="datetime64[ns]")
    out = []
    for i in range(1, len(blocks)):
        train_dates = np.concatenate(blocks[:i])
        train = np.flatnonzero(np.isin(row_dates, train_dates))
        valid = np.flatnonzero(np.isin(row_dates, blocks[i]))
        if len(train) and len(valid):
            out.append((train, valid))
    return out


def deterministic_random_baseline(values: Sequence[float], count: int, samples: int, rule_id: str) -> dict[str, Any]:
    """Deterministic same-frequency empirical baseline (gate_stats seed convention)."""
    array = np.asarray(values, dtype=float)
    if samples <= 0 or count < 0 or count > len(array):
        raise ValueError("invalid random baseline dimensions")
    rng = np.random.default_rng(hypothesis_seed(rule_id))
    means = [float(np.mean(rng.choice(array, count, replace=False))) if count else math.nan for _ in range(samples)]
    return {"seed": hypothesis_seed(rule_id), "means": means}


def deterministic_random_resamples(values: Sequence[float], count: int, samples: int, rule_id: str) -> dict[str, Any]:
    """Deterministic empirical resamples, replacing only when the pool is smaller."""
    array = np.asarray(values, dtype=float)
    if samples <= 0 or count < 0 or (count > 0 and not len(array)):
        raise ValueError("invalid random resample dimensions")
    rng = np.random.default_rng(hypothesis_seed(rule_id))
    replace = count > len(array)
    means = [float(np.mean(rng.choice(array, count, replace=replace))) if count else math.nan
             for _ in range(samples)]
    return {"seed": hypothesis_seed(rule_id), "means": means}


def block_bootstrap_ci(frame: pd.DataFrame, samples: int, seed: int) -> tuple[float | None, float | None]:
    if frame.empty:
        return None, None
    by_date = frame.assign(_date=pd.to_datetime(frame.signal).dt.normalize()).groupby("_date").net_r.mean().to_numpy(float)
    rng = np.random.default_rng(seed)
    means = np.array([rng.choice(by_date, len(by_date), replace=True).mean() for _ in range(max(samples, 1))])
    return float(np.quantile(means, .025)), float(np.quantile(means, .975))


def _feature_columns(frame: pd.DataFrame, cfg: Mapping[str, Any]) -> list[str]:
    return [x for x in cfg["features"] if x != "timeframe_minutes" and x in frame
            and pd.api.types.is_numeric_dtype(frame[x])]


def _encode(frame: pd.DataFrame, feature_cols: Sequence[str], plan_ids: Sequence[str]) -> pd.DataFrame:
    x = frame[list(feature_cols)].astype("float32")
    x = x.mask(~np.isfinite(x.to_numpy()))
    plan = pd.Categorical(frame.plan_id, categories=list(plan_ids))
    x = x.assign(plan_code=plan, timeframe_minutes=frame.timeframe_minutes.astype("float32"))
    return x


def _fit_lgbm(x: pd.DataFrame, y: np.ndarray, cfg: Mapping[str, Any], workers: int) -> Any:
    try:
        from lightgbm import LGBMRegressor
    except ImportError as exc:
        raise RuntimeError("LightGBM is required for phase 2; install the declared m35 research extra") from exc
    params = dict(cfg["model"]["lightgbm"])
    params.update(n_jobs=max(1, workers), verbosity=-1, random_state=int(cfg["model"]["seed"]))
    model = LGBMRegressor(**params)
    model.fit(x, y)
    return model


def _tree_rule(x: pd.DataFrame, take: np.ndarray, cfg: Mapping[str, Any]) -> tuple[Any, str]:
    from sklearn.tree import DecisionTreeClassifier, export_text
    tree = DecisionTreeClassifier(max_depth=min(3, int(cfg["model"]["rule_tree_depth"])),
                                  min_samples_leaf=max(1, int(cfg["model"]["rule_tree_min_leaf"])),
                                  random_state=int(cfg["model"]["seed"]))
    clean = x.copy()
    for col in clean.select_dtypes(include="category"):
        clean[col] = clean[col].cat.codes.astype(float)
    clean = clean.fillna(clean.median()).fillna(0)
    tree.fit(clean, take.astype(int))
    return tree, export_text(tree, feature_names=list(clean.columns)).strip()


def _metrics(frame: pd.DataFrame) -> dict[str, Any]:
    if frame.empty:
        return {"n": 0, "mean_r": None, "profit_factor_r": None, "effective_symbol_dates": 0}
    pos = frame.net_r[frame.net_r > 0].sum()
    neg = -frame.net_r[frame.net_r < 0].sum()
    return {"n": int(len(frame)), "mean_r": float(frame.net_r.mean()),
            "profit_factor_r": float(pos / neg) if neg > 0 else None,
            "effective_symbol_dates": int(frame.assign(_d=pd.to_datetime(frame.signal).dt.normalize())[["symbol", "_d"]].drop_duplicates().shape[0])}


def _robustness_metrics(frame: pd.DataFrame) -> dict[str, Any]:
    """Concentration and calendar stability metrics for a selected trade set."""
    empty = {"mean_of_daily_means": None, "n_days": 0,
             "share_of_total_net_r_from_top_5pct_days": None,
             "mean_r_excluding_top_10_days": None, "per_calendar_year": {},
             "share_of_months_with_positive_total_net_r": None}
    if frame.empty:
        return empty
    dated = frame.assign(_date=pd.to_datetime(frame.signal).dt.normalize())
    daily = dated.groupby("_date", sort=True).net_r.agg(["sum", "mean"])
    top_count = max(1, int(math.ceil(len(daily) * .05)))
    total = float(daily["sum"].sum())
    top_dates = daily.nlargest(min(10, len(daily)), "sum").index
    remaining = dated[~dated._date.isin(top_dates)]
    annual: dict[str, Any] = {}
    for year, group in dated.groupby(dated._date.dt.year, sort=True):
        pos = float(group.net_r[group.net_r > 0].sum())
        neg = float(-group.net_r[group.net_r < 0].sum())
        annual[str(int(year))] = {"n": int(len(group)), "mean_r": float(group.net_r.mean()),
                                  "profit_factor": (float(pos / neg) if neg > 0 else None)}
    monthly = dated.groupby(dated._date.dt.to_period("M")).net_r.sum()
    return {"mean_of_daily_means": float(daily["mean"].mean()), "n_days": int(len(daily)),
            "share_of_total_net_r_from_top_5pct_days": (
                float(daily.nlargest(top_count, "sum")["sum"].sum() / total) if total != 0 else None),
            "mean_r_excluding_top_10_days": (float(remaining.net_r.mean()) if len(remaining) else None),
            "per_calendar_year": annual,
            "share_of_months_with_positive_total_net_r": float((monthly > 0).mean())}


def _write_selected_trades(path: Path, frame: pd.DataFrame, encoded: pd.DataFrame,
                           top_features: Sequence[str]) -> None:
    columns = ["symbol", "signal", "side", "plan_id", "net_r", "prediction"]
    output = frame[columns].copy()
    for name in top_features[:12]:
        if name in encoded:
            output[name] = encoded.loc[frame.index, name].to_numpy()
    _atomic_csv_gz(path, output)


def model_group(frame: pd.DataFrame, random_frame: pd.DataFrame, side: int, tf: str, cfg: Mapping[str, Any], workers: int, samples: int,
                ledger: list[dict[str, Any]], run_dir: Path | None = None) -> tuple[dict[str, Any] | None, pd.DataFrame]:
    lane = frame[(frame.side == side) & (frame.timeframe == tf)].copy()
    dev, embargo, test = split_by_date(lane, tf, cfg)
    if dev.empty or test.empty:
        return None, pd.DataFrame()
    plans = sorted(dev.plan_id.unique())
    features = _feature_columns(dev, cfg)
    xdev = _encode(dev, features, plans)
    folds = chronological_date_folds(dev, int(cfg["model"]["cv_folds"]))
    if not folds:
        return None, pd.DataFrame()
    oof = np.full(len(dev), np.nan)
    for fold, (tr, va) in enumerate(folds):
        model = _fit_lgbm(xdev.iloc[tr], dev.net_r.to_numpy(float)[tr], cfg, workers)
        oof[va] = model.predict(xdev.iloc[va])
        ledger.append({"kind": "model", "side": side, "timeframe": tf, "fold": fold,
                       "configuration": json.dumps(cfg["model"]["lightgbm"], sort_keys=True)})
    valid = np.isfinite(oof)
    best: tuple[float, str, float, np.ndarray] | None = None
    for plan in plans:
        pm = valid & dev.plan_id.eq(plan).to_numpy()
        if pm.sum() < int(cfg["model"]["min_dev_trades"]):
            continue
        for qv in cfg["model"]["take_threshold_quantiles"]:
            threshold = float(np.quantile(oof[pm], float(qv)))
            take = pm & (oof >= threshold)
            score = float(dev.net_r.to_numpy(float)[take].mean()) if take.any() else -math.inf
            ledger.append({"kind": "threshold", "side": side, "timeframe": tf, "plan_id": plan,
                           "configuration": json.dumps({"prediction_quantile": qv, "threshold": threshold}), "dev_cv_mean_r": score})
            candidate = (score, plan, threshold, take)
            if best is None or candidate[0] > best[0]:
                best = candidate
    if best is None:
        return None, pd.DataFrame()
    score, plan, threshold, take = best
    final = _fit_lgbm(xdev, dev.net_r.to_numpy(float), cfg, workers)
    chosen_valid = valid & dev.plan_id.eq(plan).to_numpy()
    tree_x = xdev.drop(columns=["plan_code"])
    tree, rule_text = _tree_rule(tree_x.loc[chosen_valid], oof[chosen_valid] >= threshold, cfg)
    clean_tree_x = tree_x.fillna(tree_x.median()).fillna(0)
    rule_mask = valid & tree.predict(clean_tree_x).astype(bool) & dev.plan_id.eq(plan).to_numpy()
    model_edge = float(dev.net_r.to_numpy(float)[take].mean()) if take.any() else math.nan
    rule_edge = float(dev.net_r.to_numpy(float)[rule_mask].mean()) if rule_mask.any() else math.nan
    xtest = _encode(test, features, plans)
    pred = final.predict(xtest)
    selected = test[(test.plan_id == plan) & (pred >= threshold)].copy()
    selected["prediction"] = pred[(test.plan_id == plan).to_numpy() & (pred >= threshold)]
    baseline = test[test.plan_id == plan].copy()
    rule_id = f"{side}:{tf}:{plan}:{threshold:.12g}"
    random_lane = random_frame[(random_frame.side == side) & (random_frame.timeframe == tf)
                               & (random_frame.plan_id == plan)]
    # Compare with random entries from the same embargoed test window only (not development dates).
    _, _, random_test = split_by_date(random_lane, tf, cfg) if len(random_lane) else (None, None, random_lane)
    random_pool = random_test.net_r.dropna().to_numpy(float)
    random_plan_test = random_test[(random_test.plan_id == plan) & random_test.net_r.notna()].copy()
    xrandom = _encode(random_plan_test, features, plans)
    random_prediction = (final.predict(xrandom) if len(xrandom) else np.empty(0, dtype=float))
    filtered_random = random_plan_test[random_prediction >= threshold].copy()
    filtered_random["prediction"] = random_prediction[random_prediction >= threshold]
    filtered_random_pool = filtered_random.net_r.to_numpy(float)
    observed = float(selected.net_r.mean()) if len(selected) else -math.inf
    min_test = int(cfg.get("statistics", {}).get("min_test_trades", 30))
    if len(selected) < min_test:
        # Too few test trades to claim anything: never significant.
        null = {"seed": hypothesis_seed(rule_id + ":filtered"), "means": []}
        p_value, null_kind = 1.0, "too_few_test_trades"
    elif len(filtered_random_pool) >= min_test:
        null = deterministic_random_resamples(filtered_random_pool, len(selected), samples, rule_id + ":filtered")
        p_value = (1 + sum(x >= observed for x in null["means"])) / (samples + 1)
        null_kind = "filtered_non_cross_random_entries"
    else:
        null = {"seed": hypothesis_seed(rule_id + ":filtered"), "means": []}
        p_value, null_kind = 1.0, "insufficient_filtered_random"
    if len(selected) < min_test:
        unfiltered_null = {"seed": hypothesis_seed(rule_id), "means": []}
        p_value_unfiltered, unfiltered_kind = 1.0, "too_few_test_trades"
    elif len(random_pool) >= len(selected):
        unfiltered_null = deterministic_random_baseline(
            random_pool, len(selected), samples, rule_id)
        p_value_unfiltered = (1 + sum(x >= observed for x in unfiltered_null["means"])) / (samples + 1)
        unfiltered_kind = "non_cross_random_entries"
    else:
        unfiltered_null = {"seed": hypothesis_seed(rule_id), "means": []}
        p_value_unfiltered, unfiltered_kind = 1.0, "insufficient_random_entry_outcomes"
    ci = block_bootstrap_ci(selected, int(cfg["statistics"]["bootstrap_samples"]), hypothesis_seed(rule_id))
    importance = sorted(((name, int(value)) for name, value in
                         zip(features + ["plan_code", "timeframe_minutes"], final.feature_importances_, strict=True)),
                        key=lambda x: -x[1])
    plan_row = dev[dev.plan_id == plan].iloc[0]
    shap_top = _write_shap_outputs(final, xdev, dev, xtest, test, plan, side, tf, run_dir)
    top_features = [item["feature"] for item in shap_top[:12]]
    if run_dir is not None:
        label = "long" if side == 1 else "short"
        _write_selected_trades(run_dir / f"selected_test_trades_{label}_{tf}.csv.gz",
                               selected, xtest, top_features)
        _write_selected_trades(run_dir / f"filtered_random_test_{label}_{tf}.csv.gz",
                               filtered_random, xrandom, top_features)
    dev_metrics = {**_metrics(dev[rule_mask]), **_robustness_metrics(dev[rule_mask])}
    test_metrics = {**_metrics(selected), **_robustness_metrics(selected)}
    result = {"rule_id": rule_id, "side": "long" if side == 1 else "short", "timeframe": tf, "plan_id": plan,
              "entry_type": plan_row.get("entry_type", "unknown"), "exit_type": plan_row.get("exit_type", "unknown"),
              "stop_type": plan_row.get("stop_type", "unknown"),
              "take_threshold": threshold, "plain_rule": rule_text, "dev_cv_mean_r": model_edge,
              "rule_dev_mean_r": rule_edge, "rule_edge_retained": (rule_edge / model_edge if model_edge else None),
              "dev": dev_metrics, "test": test_metrics, "all_crosses_same_plan_test": _metrics(baseline),
              "random_p_value": p_value, "random_seed": null["seed"], "random_baseline": null_kind,
              "random_p_value_unfiltered": p_value_unfiltered,
              "random_baseline_unfiltered": unfiltered_kind,
              "random_seed_unfiltered": unfiltered_null["seed"],
              "random_pool_outcomes": int(len(random_pool)),
              "filtered_random_pool_size": int(len(filtered_random_pool)),
              "filtered_random_pool_mean_r": (float(filtered_random_pool.mean()) if len(filtered_random_pool) else None),
              "test_mean_r_ci95": ci,
              "embargo_rows": int(len(embargo)), "feature_importance": importance[:20], "shap_top": shap_top,
              "dev_cv_bins": _bin_reports(dev[take])}
    selected["rule_id"] = rule_id
    return result, selected


def _write_shap_outputs(final: Any, xdev: pd.DataFrame, dev: pd.DataFrame, xtest: pd.DataFrame,
                        test: pd.DataFrame, plan: str, side: int, tf: str,
                        run_dir: Path | None) -> list[dict[str, Any]]:
    """Write built-in LightGBM contribution summaries for the chosen plan."""
    dm = dev.plan_id.eq(plan).to_numpy()
    tm = test.plan_id.eq(plan).to_numpy()
    names = list(xdev.columns)
    dcontrib = (np.asarray(final.predict(xdev.loc[dm], pred_contrib=True), dtype=float)[:, :len(names)]
                if dm.any() else np.empty((0, len(names))))
    tcontrib = (np.asarray(final.predict(xtest.loc[tm], pred_contrib=True), dtype=float)[:, :len(names)]
                if tm.any() else np.empty((0, len(names))))
    dmean = np.mean(np.abs(dcontrib), axis=0) if len(dcontrib) else np.zeros(len(names))
    tmean = np.mean(np.abs(tcontrib), axis=0) if len(tcontrib) else np.zeros(len(names))
    order = np.argsort(-dmean, kind="stable")
    top = [{"feature": names[j], "mean_abs_shap_dev": float(dmean[j])} for j in order[:15]]
    if run_dir is None:
        return top
    label = "long" if side == 1 else "short"
    importance = pd.DataFrame({"feature": [names[j] for j in order],
                               "mean_abs_shap_dev": dmean[order], "mean_abs_shap_test": tmean[order],
                               "rank": np.arange(1, len(names) + 1)})
    importance.to_csv(run_dir / f"shap_{label}_{tf}_importance.csv", index=False)
    dep_rows: list[dict[str, Any]] = []
    dplan, tplan = dev.loc[dm], test.loc[tm]
    for j in order[:12]:
        name = names[j]
        def numeric_values(series: pd.Series) -> np.ndarray:
            if isinstance(series.dtype, pd.CategoricalDtype):
                values = series.cat.codes.to_numpy(float)
                values[values < 0] = np.nan
                return values
            return pd.to_numeric(series, errors="coerce").to_numpy(float)
        dv = numeric_values(xdev.loc[dm, name])
        tv = numeric_values(xtest.loc[tm, name])
        finite = dv[np.isfinite(dv)]
        edges = np.unique(np.quantile(finite, np.linspace(0, 1, 11))) if len(finite) else np.array([])
        if len(edges) < 2:
            edges = np.array([-np.inf, np.inf])
        else:
            edges[0], edges[-1] = -np.inf, np.inf
        for b in range(len(edges) - 1):
            last = b == len(edges) - 2
            dsel = np.isfinite(dv) & (dv >= edges[b]) & ((dv <= edges[b + 1]) if last else (dv < edges[b + 1]))
            tsel = np.isfinite(tv) & (tv >= edges[b]) & ((tv <= edges[b + 1]) if last else (tv < edges[b + 1]))
            def mean(a: np.ndarray) -> float | None:
                return float(np.mean(a)) if len(a) else None
            dep_rows.append({"feature": name, "decile_bin": f"[{edges[b]:.6g}, {edges[b + 1]:.6g}{']' if last else ')'}",
                             "dev_n": int(dsel.sum()), "dev_mean_feature": mean(dv[dsel]),
                             "dev_mean_shap": mean(dcontrib[dsel, j]),
                             "dev_mean_net_r": mean(dplan.net_r.to_numpy(float)[dsel]),
                             "test_n": int(tsel.sum()), "test_mean_feature": mean(tv[tsel]),
                             "test_mean_shap": mean(tcontrib[tsel, j]),
                             "test_mean_net_r": mean(tplan.net_r.to_numpy(float)[tsel])})
    pd.DataFrame(dep_rows).to_csv(run_dir / f"shap_{label}_{tf}_dependence.csv", index=False)
    return top


def _bin_reports(frame: pd.DataFrame) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for col in ("dist_e13_atr", "e200_ahead_atr", "exit_type", "stop_type"):
        if col not in frame or frame.empty:
            continue
        if pd.api.types.is_numeric_dtype(frame[col]):
            try:
                labels = pd.qcut(frame[col], 5, duplicates="drop")
            except ValueError:
                labels = frame[col]
        else:
            labels = frame[col]
        result[col] = {str(k): _metrics(v) for k, v in frame.groupby(labels, observed=True)}
    return result


def phase2(cache_dir: Path, run_dir: Path, cfg: Mapping[str, Any], workers: int, samples: int) -> dict[str, Any]:
    compact_files = sorted(cache_dir.glob("*.events.csv.gz"))
    legacy_files = sorted(p for p in cache_dir.glob("*.csv.gz") if not p.name.endswith(".events.csv.gz"))
    if not compact_files and not legacy_files:
        raise RuntimeError(f"no completed phase-1 units in {cache_dir}")
    top_k = int(cfg["model"].get("top_plans_per_lane", 8))
    chunk = int(cfg["model"].get("read_chunk_rows", 250_000))
    ledger: list[dict[str, Any]] = []
    for plan in expand_plans(cfg):
        ledger.append({"kind": "plan", "plan_id": plan["plan_id"], "configuration": json.dumps(plan, sort_keys=True)})
    rules: list[dict[str, Any]] = []
    selected: list[pd.DataFrame] = []
    context: list[pd.DataFrame] = []

    def _reader(p: Path):
        if p.stat().st_size <= 40:
            return
        for part in pd.read_csv(p, chunksize=chunk, low_memory=False):
            if "event_kind" not in part:
                part["event_kind"] = "cross"
            yield part

    plan_lookup = {p["plan_id"]: p for p in expand_plans(cfg)}

    for tf in cfg["timeframes"]:
        tf_compact = [p for p in compact_files if p.name.endswith(f"__{tf}.events.csv.gz")]
        tf_legacy = [p for p in legacy_files if p.name.endswith(f"__{tf}.csv.gz")]
        if not tf_compact and not tf_legacy:
            continue
        split = cfg["split"]
        cutoff = pd.Timestamp(split.get("development_end", split.get("daily_cutoff" if tf == "1d" else "minute_cutoff", "2023-12-31")))
        # Pass 1: per side x plan development sums over cross events only (no test dates).
        sums: dict[tuple[int, str], list[float]] = {}
        n_cross_events = n_random_events = 0
        for p in tf_compact:
            events = pd.read_csv(p, low_memory=False)
            n_cross_events += int((events.event_kind == "cross").sum())
            n_random_events += int((events.event_kind == "random").sum())
            mask = ((events.event_kind == "cross").to_numpy() &
                    (pd.to_datetime(events.signal).dt.normalize() <= cutoff).to_numpy())
            stored = json.loads(Path(str(p)[:-len(".events.csv.gz")] + ".plans.json").read_text(encoding="utf-8"))["plan_ids"]
            matrix = np.load(Path(str(p)[:-len(".events.csv.gz")] + ".outcomes.npy"), mmap_mode="r", allow_pickle=False)
            sides = events.side.to_numpy(int)
            for col, plan in enumerate(stored):
                values = np.asarray(matrix[:, col], dtype=np.float32)
                for side in (1, -1):
                    take = mask & (sides == side) & np.isfinite(values)
                    if take.any():
                        acc = sums.setdefault((side, str(plan)), [0.0, 0])
                        acc[0] += float(values[take].sum(dtype=np.float64))
                        acc[1] += int(take.sum())
        for p in tf_legacy:
            for part in _reader(p):
                part = part[(part.event_kind == "cross") & part.net_r.notna()]
                dev = part[pd.to_datetime(part.signal).dt.normalize() <= cutoff]
                for (side, plan), g in dev.groupby(["side", "plan_id"]):
                    acc = sums.setdefault((int(side), str(plan)), [0.0, 0])
                    acc[0] += float(g.net_r.sum())
                    acc[1] += int(len(g))
        keep: dict[int, set[str]] = {}
        for side in tuple(int(x) for x in cfg.get("sides", [1, -1])):
            ranked = sorted(((s / n, plan) for (sd, plan), (s, n) in sums.items()
                             if sd == side and n >= int(cfg["model"]["min_dev_trades"])), reverse=True)
            keep[side] = {plan for _, plan in ranked[:top_k]}
            for rank, (mean_r, plan) in enumerate(ranked):
                ledger.append({"kind": "plan_screen", "side": side, "timeframe": tf, "plan_id": plan,
                               "configuration": json.dumps({"dev_mean_r": mean_r, "rank": rank, "kept": rank < top_k}),
                               "dev_cv_mean_r": mean_r})
        wanted = keep.get(1, set()) | keep.get(-1, set())
        if not wanted:
            continue
        cap_c = int(cfg["model"].get("max_events_per_lane", 400_000))
        cap_r = int(cfg["model"].get("max_random_events_per_lane", 400_000))
        frac_c = 1.0 if n_cross_events <= cap_c else cap_c / n_cross_events
        frac_r = 1.0 if n_random_events <= cap_r else cap_r / n_random_events
        ledger.append({"kind": "sampling", "timeframe": tf, "configuration": json.dumps({
            "cross_events": n_cross_events, "cross_fraction": frac_c,
            "random_events": n_random_events, "random_fraction": frac_r,
            "method": "deterministic hash of (symbol, signal); same rule for development and test"})})

        def _sample(part: pd.DataFrame) -> pd.DataFrame:
            if frac_c >= 1.0 and frac_r >= 1.0:
                return part
            key = part.symbol.astype(str) + "|" + part.signal.astype(str)
            h = pd.util.hash_pandas_object(key, index=False).to_numpy() % 1_000_000
            frac = np.where(part.event_kind.to_numpy() == "random", frac_r, frac_c)
            return part[h < frac * 1_000_000]
        # Pass 2: load only the kept plans (cross and random rows), floats as float32.
        parts: list[pd.DataFrame] = []
        for p in tf_compact:
            part = _sample(read_compact_unit(p, sorted(wanted)))
            part = part[((part.side == 1) & part.plan_id.isin(keep.get(1, set()))) |
                        ((part.side == -1) & part.plan_id.isin(keep.get(-1, set())))]
            for col, key in (("entry_type", "entry"), ("exit_type", "exit"), ("stop_type", "stop")):
                part[col] = part.plan_id.map(lambda x: plan_lookup[str(x)][key])
            if not part.empty:
                floats = part.select_dtypes(include="float64").columns
                part[floats] = part[floats].astype("float32")
                parts.append(part)
        for p in tf_legacy:
            for part in _reader(p):
                part = _sample(part[part.plan_id.isin(wanted)])
                part = part[((part.side == 1) & part.plan_id.isin(keep.get(1, set()))) |
                            ((part.side == -1) & part.plan_id.isin(keep.get(-1, set())))]
                if part.empty:
                    continue
                floats = part.select_dtypes(include="float64").columns
                part[floats] = part[floats].astype("float32")
                parts.append(part)
        if not parts:
            continue
        lane_all = pd.concat(parts, ignore_index=True)
        del parts
        lane_all["signal"] = pd.to_datetime(lane_all.signal)
        lane_all["net_r"] = lane_all.net_r.astype("float64")
        random_data = lane_all[lane_all.event_kind == "random"]
        data = lane_all[(lane_all.event_kind == "cross") & lane_all.net_r.notna()]
        context.append(data[["timeframe", "symbol", "net_r"]])
        for side in tuple(int(x) for x in cfg.get("sides", [1, -1])):
            if side == -1 and tf == "1d":
                continue
            if data[data.side == side].empty:
                continue
            rule, rows = model_group(data, random_data, side, tf, cfg, workers, samples, ledger, run_dir)
            if rule is not None:
                rule["plans_screened_on_dev"] = len([1 for (sd, _p) in sums if sd == side])
                rule["plans_kept"] = sorted(keep[side])
                rules.append(rule)
                selected.append(rows)
        del lane_all, random_data, data
    data = pd.concat(context, ignore_index=True) if context else pd.DataFrame(columns=["timeframe", "symbol", "net_r"])
    decisions = benjamini_hochberg([float(x["random_p_value"]) for x in rules], float(cfg["statistics"]["fdr_q"]))
    for rule, passed in zip(rules, decisions, strict=True):
        rule["bh_significant"] = bool(passed)
        rule["claim"] = "profitable on test" if passed and (rule["test"]["mean_r"] or 0) > 0 else "not proven profitable"
    ledger_path = run_dir / "ledger.csv"
    pd.DataFrame(ledger).to_csv(ledger_path, index=False, encoding="utf-8", lineterminator="\n")
    flat = [{k: (json.dumps(v, sort_keys=True) if isinstance(v, (dict, list, tuple)) else v) for k, v in r.items()} for r in rules]
    pd.DataFrame(flat).to_csv(run_dir / "rules.csv", index=False, encoding="utf-8", lineterminator="\n")
    chosen = pd.concat(selected, ignore_index=True) if selected else pd.DataFrame()
    chosen_groups = ({f"{tf}|{symbol}": _metrics(group) for (tf, symbol), group in
                      chosen.groupby(["timeframe", "symbol"], observed=True)} if not chosen.empty else {})
    summary = {"contract": CONTRACT, "run_id": run_dir.name, "hypotheses_tried": len(ledger), "rules": rules,
               "dev_cv_bins": {r["rule_id"]: r["dev_cv_bins"] for r in rules},
               "selected_test": _metrics(chosen), "selected_test_by_timeframe_stock": chosen_groups,
               "warning": "Test profit is claimed only where the recorded test window is positive and BH-significant."}
    _atomic_json(run_dir / "summary.json", summary)
    write_report(run_dir / "report.md", summary, data)
    return summary


def write_report(path: Path, summary: Mapping[str, Any], data: pd.DataFrame) -> None:
    lines = ["# EMA13 x EMA20 pooled cross model", "", summary["warning"], "",
             f"Hypotheses/configurations recorded: **{summary['hypotheses_tried']}**.", "", "## What to take", ""]
    rules = summary["rules"]
    if not rules:
        lines.append("No lane had enough development and embargoed test data to produce a rule.")
    for r in rules:
        lines += [f"### {r['side']} {r['timeframe']}", "",
                  f"- Result: **{r['claim']}**", f"- Plan: `{r['plan_id']}`",
                  f"- Entry / exit / stop: {r['entry_type']} / {r['exit_type']} / {r['stop_type']}",
                  f"- Take rule: `{r['plain_rule']}`",
                  f"- Dev-CV mean R: {r['dev_cv_mean_r']:.4f}; test mean R: {r['test']['mean_r']}",
                  f"- Same-plan all-cross test mean R: {r['all_crosses_same_plan_test']['mean_r']}",
                  f"- Filtered random-entry p: {r['random_p_value']:.4g} ({r['random_baseline']}); BH significant: {r['bh_significant']}",
                  f"- Unfiltered random-entry p: {r['random_p_value_unfiltered']:.4g} ({r['random_baseline_unfiltered']})",
                  f"- Filtered random pool: {r['filtered_random_pool_size']} trades; mean R: {r['filtered_random_pool_mean_r']}",
                  f"- Effective test sample: {r['test']['effective_symbol_dates']} distinct symbol-dates", ""]
        for label, metrics in (("Dev rule selection", r["dev"]), ("Selected test trades", r["test"])):
            lines += [f"#### {label} robustness", "",
                      f"- Days: {metrics['n_days']}; mean of daily means: {metrics['mean_of_daily_means']}",
                      f"- Share of total net R from top 5% days: {metrics['share_of_total_net_r_from_top_5pct_days']}",
                      f"- Mean R excluding top 10 days: {metrics['mean_r_excluding_top_10_days']}",
                      f"- Share of positive-total months: {metrics['share_of_months_with_positive_total_net_r']}",
                      f"- Calendar years: `{json.dumps(metrics['per_calendar_year'], sort_keys=True)}`", ""]
        if r.get("shap_top"):
            lines += ["#### SHAP explanations", ""]
            for item in r["shap_top"]:
                lines.append(f"- {item['feature']}: dev mean |SHAP| {item['mean_abs_shap_dev']:.6g}")
            dep_path = path.parent / f"shap_{r['side']}_{r['timeframe']}_dependence.csv"
            if dep_path.exists():
                dep = pd.read_csv(dep_path)
                lines += ["", "Best/worst mean net R bins (dev / test):", ""]
                for feature, group in dep.groupby("feature", sort=False):
                    valid_dev = group.dropna(subset=["dev_mean_net_r"])
                    valid_test = group.dropna(subset=["test_mean_net_r"])
                    db = valid_dev.loc[valid_dev.dev_mean_net_r.idxmax()] if len(valid_dev) else None
                    dw = valid_dev.loc[valid_dev.dev_mean_net_r.idxmin()] if len(valid_dev) else None
                    tb = valid_test.loc[valid_test.test_mean_net_r.idxmax()] if len(valid_test) else None
                    tw = valid_test.loc[valid_test.test_mean_net_r.idxmin()] if len(valid_test) else None
                    lines.append(f"- {feature}: dev best/worst {db.decile_bin if db is not None else '-'} / "
                                 f"{dw.decile_bin if dw is not None else '-'}; test best/worst "
                                 f"{tb.decile_bin if tb is not None else '-'} / {tw.decile_bin if tw is not None else '-'}")
    lines += ["## Per timeframe and stock", ""]
    if summary["selected_test_by_timeframe_stock"]:
        for key, metric in summary["selected_test_by_timeframe_stock"].items():
            tf, symbol = key.split("|", 1)
            marker = " **RELIANCE**" if symbol == "RELIANCE" else ""
            lines.append(f"- {tf} {symbol}{marker}: {metric['n']} selected test trades, mean {metric['mean_r']:+.4f} R")
    else:
        lines.append("- No selected test trades. All resolved cross-plan outcomes by stock are shown for context:")
        table = data.groupby(["timeframe", "symbol"], observed=True).net_r.agg(["count", "mean"]).reset_index()
        for _, row in table.iterrows():
            marker = " **RELIANCE**" if row.symbol == "RELIANCE" else ""
            lines.append(f"- {row.timeframe} {row.symbol}{marker}: {int(row['count'])} outcomes, mean {row['mean']:+.4f} R")
    lines += ["", "## Caveats", "", "- Crosses and nearby timeframes overlap; effective sample size is therefore reported as distinct symbol-dates.",
              "- Survivorship caveat: today's configured index constituent list is applied to all historical years.",
              "- The primary random baseline applies the chosen model and threshold to same-plan non-cross test entries; the unfiltered baseline is reported secondarily.",
              "- Costs include the configured intraday/delivery schedule and the event's liquidity/slippage bucket.",
              "- This is research output, not a live strategy or investment recommendation.", ""]
    path.write_text("\n".join(lines), encoding="utf-8")


def _daily_bars(symbol: str, cfg: Mapping[str, Any]) -> pd.DataFrame:
    return cross_lab.load_daily(symbol, _path(cfg["daily_root"]), _path(cfg["corporate_actions_root"]))


def build_unit(symbol: str, tf: str, cfg: Mapping[str, Any], cache_dir: str, device: str) -> dict[str, Any]:
    paths = compact_paths(Path(cache_dir), symbol, tf)
    legacy = Path(cache_dir) / f"{symbol}__{tf}.csv.gz"
    legacy_done = legacy.with_suffix(legacy.suffix + ".done.json")
    if ((paths["events"].exists() and paths["outcomes"].exists() and paths["plans"].exists() and paths["done"].exists())
            or (legacy.exists() and legacy_done.exists())):
        return {"symbol": symbol, "timeframe": tf, "status": "skipped", "path": str(paths["events"])}
    source = str(cfg.get("_source", "kite"))
    minute_cache = Path(cache_dir) / "minute"
    with _file_lock(minute_cache / f"{symbol}.lock", float(cfg.get("cache_lock_stale_seconds", 7200))):
        minutes, info = minute_sources.load_minutes(symbol, source, cfg, minute_cache)
    _atomic_json(Path(cache_dir) / "quality" / f"{symbol}.json", info)
    if symbol == "NIFTY 50":
        market_minutes, market_info = minutes, info
    else:
        with _file_lock(minute_cache / "NIFTY_50.lock", float(cfg.get("cache_lock_stale_seconds", 7200))):
            market_minutes, market_info = minute_sources.load_minutes("NIFTY 50", source, cfg, minute_cache)
        _atomic_json(Path(cache_dir) / "quality" / "NIFTY_50.json", market_info)
    daily = (minute_sources.daily_from_minutes(minutes, symbol, cfg, inferred_dates=info.get("inferred_fo_dates", []))
             if source == "kite" else _daily_bars(symbol, cfg))
    market_daily = (minute_sources.daily_from_minutes(market_minutes, "NIFTY 50", cfg,
                                                      inferred_dates=market_info.get("inferred_fo_dates", []))
                    if source == "kite" else _daily_bars("NIFTY 50", cfg))
    if tf == "1d":
        bars, tm, feature_minutes = daily, cross_lab.SESSION_MINUTES, pd.DataFrame(columns=minutes.columns)
        market_bars = market_daily
    else:
        tm, feature_minutes = cross_lab.tf_minutes(tf), minutes
        inferred = info.get("inferred_fo_dates", [])
        market_inferred = market_info.get("inferred_fo_dates", [])
        bars = (minute_sources.resample(minutes, tm, symbol, cfg, inferred_dates=inferred)
                if source == "kite" else cross_lab.resample(minutes, tm))
        market_bars = (minute_sources.resample(market_minutes, tm, "NIFTY 50", cfg, inferred_dates=market_inferred)
                       if source == "kite" else cross_lab.resample(market_minutes, tm))
    if len(bars) < int(cfg["minimum_bars"]):
        plans = expand_plans(cfg)
        empty_events = pd.DataFrame(columns=["symbol", "timeframe", "signal", "side", "event_kind"])
        write_compact_unit(Path(cache_dir), symbol, tf, empty_events, plans, np.empty((0, len(plans)), np.float32))
        _atomic_json(paths["done"], {"status": "empty", "bars": len(bars), "source": info})
        return {"symbol": symbol, "timeframe": tf, "status": "empty", "bars": len(bars)}
    feat, events = event_features(bars, feature_minutes, tm, daily, cfg, market_bars, market_daily)
    events = eligible_events(events, tf)
    events = events[events.side.isin([int(x) for x in cfg.get("sides", [1, -1])])].reset_index(drop=True)
    plans = expand_plans(cfg)
    settings = {**cfg["session"], "long_overnight": cfg["long_overnight"], "pullback_max_wait": cfg["pullback_max_wait"],
                "max_bars": cfg["max_bars"], "timeframe": tf, "base_slippage_bps": cfg["base_slippage_bps"]}
    lock = (_file_lock(Path(cache_dir) / "gpu.lock", float(cfg.get("cache_lock_stale_seconds", 7200)))
            if device == "gpu" else nullcontext())
    with lock:
        backend = resolve(device)
        sim = _simulate_grid(bars, feat, events, plans, settings, cross_lab.round_trip_costs(cfg), backend=backend)
        event_rows = events.copy()
        event_rows.insert(0, "timeframe", tf)
        event_rows.insert(0, "symbol", symbol)
        event_rows["event_kind"] = "cross"
        matrices = [sim.net_r]
        random_events = random_entry_events(bars, feat, events, tf, cfg, f"{symbol}:{tf}:random-entries")
        if len(random_events):
            random_sim = _simulate_grid(bars, feat, random_events, plans, settings, cross_lab.round_trip_costs(cfg), backend=backend)
            random_rows = random_events.copy()
            random_rows.insert(0, "timeframe", tf)
            random_rows.insert(0, "symbol", symbol)
            random_rows["event_kind"] = "random"
            event_rows = pd.concat([event_rows, random_rows], ignore_index=True)
            matrices.append(random_sim.net_r)
    matrix = np.concatenate(matrices, axis=0).astype(np.float32, copy=False)
    write_compact_unit(Path(cache_dir), symbol, tf, event_rows, plans, matrix)
    _atomic_json(paths["done"], {"status": "complete", "bars": len(bars), "events": len(events), "outcomes": int(np.isfinite(matrix).sum()),
                        "source": info, "backend": backend_evidence(backend)})
    return {"symbol": symbol, "timeframe": tf, "status": "complete", "events": len(events), "outcomes": int(np.isfinite(matrix).sum())}


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--universe", default="nifty200", choices=("nifty100", "nifty200", "nifty500", "total"))
    ap.add_argument("--tf", default=None, help="comma-separated: 3m,5m,15m,30m,60m,1d")
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 1) - 4))
    ap.add_argument("--device", choices=("auto", "gpu", "cpu"), default="auto")
    ap.add_argument("--source", choices=("kite", "shoonya"), default="kite",
                    help="Kite is the research source; Shoonya is cross-reference only")
    ap.add_argument("--symbols")
    ap.add_argument("--limit-units", type=int)
    ap.add_argument("--build-only", action="store_true")
    ap.add_argument("--model-only", action="store_true")
    ap.add_argument("--samples", type=int, default=1000)
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--run-id")
    ap.add_argument("--quiet", action="store_true")
    return ap


def _log(path: Path, text: str, quiet: bool) -> None:
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"{stamp} {text}\n")
    if not quiet:
        print(text, flush=True)


def write_data_quality(cache_dir: Path, run_dir: Path) -> None:
    rows: list[dict[str, Any]] = []
    for path in sorted((cache_dir / "quality").glob("*.json")) if (cache_dir / "quality").exists() else []:
        value = json.loads(path.read_text(encoding="utf-8"))
        rows.append({k: json.dumps(v, separators=(",", ":")) if isinstance(v, (list, dict)) else v
                     for k, v in value.items()})
    pd.DataFrame(rows).to_csv(run_dir / "data_quality.csv", index=False, encoding="utf-8", lineterminator="\n")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.build_only and args.model_only:
        raise SystemExit("--build-only and --model-only are mutually exclusive")
    if args.workers < 1 or args.samples < 1:
        raise SystemExit("--workers and --samples must be positive")
    cfg = load_config(args.config)
    cfg = json.loads(json.dumps(cfg))
    cfg["_source"] = args.source
    cfg["timeframes"] = [x.strip() for x in (args.tf.split(",") if args.tf else cfg["timeframes"]) if x.strip()]
    bad = set(cfg["timeframes"]) - {"3m", "5m", "15m", "30m", "60m", "1d"}
    if bad:
        raise SystemExit(f"unsupported timeframe(s): {sorted(bad)}")
    # Resolve once in the parent so an explicit unusable GPU fails before workers start.
    backend = resolve(args.device)
    hash_ = config_hash(cfg)
    cache_dir = _path(cfg["cache_root"]) / hash_
    run_id = args.run_id or datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + hash_[:8]
    run_dir = _path(cfg["out_root"]) / run_id
    cache_dir.mkdir(parents=True, exist_ok=True)
    run_dir.mkdir(parents=True, exist_ok=True)
    log = run_dir / "progress.log"
    _atomic_json(run_dir / "run.json", {"run_id": run_id, "config_hash": hash_, "config": cfg,
                                         "requested_device": args.device, "backend": backend_evidence(backend),
                                         "test_window_policy": "opened once after dev selection"})
    ns = argparse.Namespace(symbols=args.symbols, universe=args.universe)
    symbols = cross_lab.universe(ns, cfg)
    units = list(itertools.product(symbols, cfg["timeframes"]))
    if args.limit_units is not None:
        units = units[:max(0, args.limit_units)]
    if not args.model_only:
        _log(log, f"phase 1: {len(units)} units, {args.workers} workers, {backend.label}", args.quiet)
        if args.workers == 1:
            for number, (symbol, tf) in enumerate(units, 1):
                item = build_unit(symbol, tf, cfg, str(cache_dir), backend.name)
                _log(log, f"[{number}/{len(units)}] {symbol} {tf}: {item['status']}", args.quiet)
        else:
            with ProcessPoolExecutor(max_workers=args.workers) as pool:
                futures = {pool.submit(build_unit, s, tf, cfg, str(cache_dir), backend.name): (s, tf) for s, tf in units}
                for number, future in enumerate(as_completed(futures), 1):
                    s, tf = futures[future]
                    item = future.result()
                    _log(log, f"[{number}/{len(units)}] {s} {tf}: {item['status']}", args.quiet)
    write_data_quality(cache_dir, run_dir)
    if args.build_only:
        _log(log, "phase 1 complete; --build-only requested", args.quiet)
        return 0
    _log(log, "phase 2: development CV, final rules, one test evaluation", args.quiet)
    phase2(cache_dir, run_dir, cfg, args.workers, args.samples)
    _log(log, f"complete: {run_dir / 'report.md'}", args.quiet)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

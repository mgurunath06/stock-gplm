"""Cross lab: find WHEN an EMA fast x slow crossover is worth taking, per stock and per timeframe.

Owner request 2026-11-25: "EMA13 x EMA20 on any timeframe gives a good move, but not all crossovers do -
find which extra conditions (RSI3, RSI14, ATR, ADX, MACD, ...) separate the good ones, for RELIANCE 15m
first, then across stocks and timeframes; may use the local LLM or the configured APIs".

Run (PowerShell):
    cd H:\\Guru\\Learning\\StockGLPM\\app; $env:PYTHONPATH="src"; $py="E:\\Guru\\Learning\\Alekhya\\venv\\Scripts\\python.exe"
    & $py -m stock_gplm.app.cross_lab --symbols RELIANCE --tf 15m
    & $py -m stock_gplm.app.cross_lab --universe nifty100 --tf 5m,15m,30m,60m --workers 16
    & $py -m stock_gplm.app.cross_lab --universe nifty100 --tf 15m --llm local        (adds LLM-proposed rules)
    options: --config config/research/cross_lab.json  --run NAME  --llm none|local|cloud|both  --rebuild
Owner rules 2026-11-25 ("owner2" exit family): near the cross -> buy next open; far from EMA13 (> near_atr ATR) ->
wait for a candle that dips to EMA13 and closes back above it, buy next open; EMA200 is the target only when it
lies ahead by >= e200_atr ATR, else trail until a close beyond EMA20. near_atr and e200_atr are learned on dev.
Repeat the identical command to resume: finished stock x timeframe pieces are not recomputed.

What it does, for every stock x timeframe x exit plan x side:
 1. Builds candles from the raw Shoonya minute files (both roots, only files with a .done marker; raw files are
    never touched; bad candles are dropped and counted, never repaired). Minute data is cached under
    state/cross_lab/cache.
 2. Takes every EMA fast x slow cross (signal on the cross candle's close, entry at the next candle's open),
    simulates the exit plan with costs from config/app/gplm.json, and records ~30 indicator values at the signal
    (RSI3/RSI14, ATR%, ADX/DI, MACD, EMA slopes and distances, VWAP, Bollinger width, chop, volume, gap, 11 daily trend states,
    time of day, real 60m trend, prior-day trend, ...). Directional values are flipped for shorts so that
    "high = in the trade's direction".
 3. Checks whether the cross carries information at all: the share of crosses that run +2 ATR before -1 ATR,
    against the same share for random candles.
 4. Searches every single condition and every pair of conditions (dev window only, thresholds = dev quantiles),
    ranks them by the lower confidence bound of the average R, and requires both halves of dev to be positive.
 5. A permutation test (R shuffled inside dev, whole search repeated) gives the chance that the best rule is
    luck - this is the multiple-testing guard.
 6. The chosen rule is then measured ONCE on the test window (after the cutoff). Acceptance gates are in the config.
 7. Optional: the local / cloud LLM sees only AGGREGATE dev statistics (no candles, no test window) and proposes
    extra rules; they are evaluated exactly like the scanned ones (LLM output is a hypothesis, nothing more).

Outputs <state>/reports/cross_lab/<run>/: REPORT.md, leaderboard.csv, candidates.json (strategy bundle,
enabled=false - the owner decides), trades/<tf>/<SYM>.csv.gz, progress.log, state.json.
Times are TradingView candle START times (IST).
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[3]
DEFAULT_CONFIG = REPO / "config" / "research" / "cross_lab.json"
MAX_GZ_BYTES = 50_000_000
SESSION_START_MIN = 9 * 60 + 15
SESSION_MINUTES = 375

# Features whose sign is flipped for shorts so that "high = in the trade's direction".
DIRECTIONAL = {"rsi14_slope", "di_diff", "macd_hist_atr", "macd_atr", "spread_atr", "e20_slope_atr", "e50_slope_atr",
               "e200_slope_atr", "dist_e13_atr", "dist_e200_atr", "dist_e50_atr", "body_pct", "dist_vwap_atr",
               "day_chg_pct", "gap_pct", "daily_trend", "htf_trend", "ret_8", "ret_26"} | set([
    "d_close_e20", "d_close_e50", "d_close_e200", "d_e20_e50", "d_e50_e200", "d_e20_rising", "d_e13_e20", "d_ret20",
    "d_di_adx20", "d_close_e50_e200", "d_close_e20_rising"])
MIRRORED = {"rsi3", "rsi14"}  # short: 100 - value


# ============================================================================ config / helpers
def load_config(path: Path) -> dict[str, Any]:
    cfg = json.loads(path.read_text(encoding="utf-8"))
    if cfg.get("contract") != "stock-gplm.cross-lab.v1":
        raise SystemExit(f"{path}: unexpected contract {cfg.get('contract')}")
    cfg["exits"], cfg["exit_family"] = expand_exits(cfg["exits"])
    return cfg


def expand_exits(exits: Mapping[str, Mapping[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """A plan whose values are lists is a grid: one variant per combination, named family[key=value,...].
    The variant to use is LEARNED on the dev window (report section 2b); test is looked at once afterwards."""
    import itertools
    out: dict[str, dict[str, Any]] = {}
    family: dict[str, str] = {}
    for name, plan in exits.items():
        if name.startswith("_"):
            continue
        grid = {k: v for k, v in plan.items() if isinstance(v, list)}
        if not grid:
            out[name], family[name] = dict(plan), name
            continue
        keys = list(grid)
        for combo in itertools.product(*(grid[k] for k in keys)):
            p = {**plan, **dict(zip(keys, combo))}
            vname = f"{name}[" + ",".join(f"{k}={v}" for k, v in zip(keys, combo)) + "]"
            out[vname], family[vname] = p, name
    return out, family


def rpath(p: str) -> Path:
    q = Path(p)
    return q if q.is_absolute() else (REPO / q).resolve()


def tf_minutes(tf: str) -> int:
    tf = tf.strip().lower()
    if tf in ("1d", "d", "day"):
        return SESSION_MINUTES
    if tf.endswith("m") and tf[:-1].isdigit():
        return int(tf[:-1])
    if tf.endswith("h") and tf[:-1].isdigit():
        return int(tf[:-1]) * 60
    raise SystemExit(f"bad timeframe {tf!r} (use 5m, 15m, 30m, 60m, 75m, 1d ...)")


def round_trip_costs(cfg: Mapping[str, Any]) -> tuple[float, float]:
    """(intraday, delivery) round-trip cost as a fraction of price, from config/app/gplm.json costs."""
    c = cfg.get("costs", {})
    try:
        app = json.loads(rpath(c.get("from", "config/app/gplm.json")).read_text(encoding="utf-8"))["costs"]
        def rt(x: Mapping[str, float]) -> float:
            return (2 * x["commission_bps"] + 2 * x["slippage_bps"] + x["buy_statutory_bps"] + x["sell_statutory_bps"]) / 1e4
        return rt(app["intraday"]), rt(app["delivery"])
    except (OSError, KeyError, ValueError):
        return float(c.get("intraday_bps", 19.6)) / 1e4, float(c.get("delivery_bps", 39.3)) / 1e4


def universe(args: argparse.Namespace, cfg: Mapping[str, Any]) -> list[str]:
    if args.symbols:
        return [s.strip().upper().removesuffix("-EQ") for s in args.symbols.split(",") if s.strip()]
    name = args.universe or "nifty100"
    src = cfg["universes"].get(name, name)
    p = rpath(src)
    if p.suffix.lower() == ".csv":
        df = pd.read_csv(p)
        col = "Symbol" if "Symbol" in df.columns else df.columns[0]
        return [str(s).strip().upper() for s in df[col].dropna()]
    return [ln.strip().upper().removesuffix("-EQ") for ln in p.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.startswith("#")]


# ============================================================================ data
def minute_files(sym: str, roots: Sequence[Path]) -> dict[str, Path]:
    """Session date -> raw file. Earlier roots win. Only files with a .done publication marker."""
    files: dict[str, Path] = {}
    for r in reversed(roots):
        d = r / f"{sym}-EQ"
        if not d.is_dir():
            continue
        for f in d.iterdir():
            if f.name.endswith(".json.gz") and (d / (f.name + ".done")).exists():
                files[f.name[:10]] = f
    return dict(sorted(files.items()))


def load_minutes(sym: str, roots: Sequence[Path], cache: Path) -> tuple[pd.DataFrame, dict[str, int]]:
    files = minute_files(sym, roots)
    sig = hashlib.sha256(json.dumps([(k, str(v), v.stat().st_size) for k, v in files.items()]).encode()).hexdigest()[:16]
    cpath = cache / f"{sym}.npz"
    if cpath.exists():
        z = np.load(cpath, allow_pickle=False)
        if str(z["sig"]) == sig:
            df = pd.DataFrame(z["ohlcv"], columns=["open", "high", "low", "close", "volume"])
            df.index = pd.to_datetime(z["ts"], unit="s", utc=True).tz_convert("Asia/Kolkata").tz_localize(None)
            return df, {"files": len(files), "rejected": int(z["rejected"]), "cached": 1}
    rows: list[tuple[int, float, float, float, float, float]] = []
    rejected = 0
    for _, p in files.items():
        with gzip.open(p, "rb") as fh:
            raw = fh.read(MAX_GZ_BYTES + 1)
        if len(raw) > MAX_GZ_BYTES:
            rejected += 1
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            rejected += 1
            continue
        for x in data if isinstance(data, list) else []:
            try:
                rows.append((int(x["ssboe"]), float(x["into"]), float(x["inth"]), float(x["intl"]),
                             float(x["intc"]), float(x["intv"])))
            except (KeyError, TypeError, ValueError):
                rejected += 1
    if not rows:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"]), {"files": len(files), "rejected": rejected}
    a = np.array(rows, dtype=np.float64)
    a = a[np.argsort(a[:, 0], kind="stable")]
    a = a[np.concatenate(([True], np.diff(a[:, 0]) != 0))]
    o, h, l, c = a[:, 1], a[:, 2], a[:, 3], a[:, 4]
    bad = (h < np.maximum(o, c)) | (l > np.minimum(o, c)) | (l <= 0) | ~np.isfinite(a[:, 1:]).all(axis=1)
    rejected += int(bad.sum())
    a = a[~bad]
    cache.mkdir(parents=True, exist_ok=True)
    tmp = cpath.with_suffix(".tmp.npz")
    np.savez_compressed(tmp, ts=a[:, 0].astype(np.int64), ohlcv=a[:, 1:], sig=np.array(sig), rejected=np.array(rejected))
    tmp.replace(cpath)
    df = pd.DataFrame(a[:, 1:], columns=["open", "high", "low", "close", "volume"])
    df.index = pd.to_datetime(a[:, 0].astype(np.int64), unit="s", utc=True).tz_convert("Asia/Kolkata").tz_localize(None)
    return df, {"files": len(files), "rejected": rejected, "cached": 0}


def resample(m: pd.DataFrame, tf: int) -> pd.DataFrame:
    """IST session candles aligned to 09:15. Incomplete candles are dropped (never filled)."""
    mod = m.index.hour * 60 + m.index.minute
    m = m[(mod >= SESSION_START_MIN) & (mod < SESSION_START_MIN + SESSION_MINUTES)]
    mod = m.index.hour * 60 + m.index.minute
    key_day = m.index.normalize()
    key_bin = (mod - SESSION_START_MIN) // tf
    g = m.groupby([key_day, key_bin])
    b = g.agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"),
              volume=("volume", "sum"), n=("open", "size"))
    b.index = [pd.Timestamp(d) + pd.offsets.Minute(SESSION_START_MIN + int(k) * tf) for d, k in b.index]
    full = np.minimum(tf, SESSION_START_MIN + SESSION_MINUTES - (np.array([t.hour * 60 + t.minute for t in b.index])))
    need = np.where(tf >= SESSION_MINUTES, 300, np.maximum(1, (0.8 * full).astype(int)))
    return b[b.n.values >= need]


DAILY_STATES = sorted(DIRECTIONAL & {"d_close_e20", "d_close_e50", "d_close_e200", "d_e20_e50", "d_e50_e200",
                                     "d_e20_rising", "d_e13_e20", "d_ret20", "d_di_adx20", "d_close_e50_e200",
                                     "d_close_e20_rising"})


def load_daily(sym: str, root: Path, actions_root: Path) -> pd.DataFrame:
    """Shoonya daily candles (.done files only). A corporate-action factor (bonus/split) is applied only when the raw
    series still shows the jump on the ex-date (some raw files are already adjusted)."""
    d = root / f"{sym}-EQ"
    rows: dict[pd.Timestamp, tuple[float, ...]] = {}
    if d.is_dir():
        for f in sorted(d.iterdir()):
            if not f.name.endswith(".json.gz") or not (d / (f.name + ".done")).exists():
                continue
            with gzip.open(f, "rb") as fh:
                raw = fh.read(MAX_GZ_BYTES + 1)
            if len(raw) > MAX_GZ_BYTES:
                continue
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            for x in data if isinstance(data, list) else []:
                try:
                    x = json.loads(x) if isinstance(x, str) else x
                    rows[pd.to_datetime(x["time"], format="%d-%b-%Y")] = (
                        float(x["into"]), float(x["inth"]), float(x["intl"]), float(x["intc"]), float(x["intv"]))
                except (KeyError, TypeError, ValueError):
                    continue
    df = pd.DataFrame.from_dict(rows, orient="index", columns=["open", "high", "low", "close", "volume"]).sort_index()
    p = actions_root / f"{sym}.json"
    if len(df) and p.exists():
        try:
            acts = json.loads(p.read_text(encoding="utf-8")).get("actions", [])
        except (OSError, ValueError):
            acts = []
        for a in acts:
            fct = float(a.get("adjustmentFactor", 1) or 1)
            if fct == 1 or fct <= 0:
                continue
            ex = pd.Timestamp(a["exDate"])
            pre, post = df.close[df.index < ex], df.close[df.index >= ex]
            if len(pre) and len(post) and abs(post.iloc[0] / pre.iloc[-1] - fct) < 0.15 * fct:
                m = df.index < ex
                df.loc[m, ["open", "high", "low", "close"]] *= fct
                df.loc[m, "volume"] /= fct
    return df


def daily_states(daily: pd.DataFrame, minutes: pd.DataFrame) -> pd.DataFrame:
    """Daily trend states (+1 bullish, -1 bearish, 0 neither) known at the START of each session (previous close).
    Days missing from the daily files are filled from the minute candles of that day (real data, not invented)."""
    if len(minutes):
        m = minutes[(minutes.index.hour * 60 + minutes.index.minute >= SESSION_START_MIN)]
        g = m.groupby(m.index.normalize()).agg(open=("open", "first"), high=("high", "max"), low=("low", "min"),
                                               close=("close", "last"), volume=("volume", "sum"))
        daily = pd.concat([daily, g[g.index > daily.index.max()]]) if len(daily) else g
    if len(daily) < 60:
        return pd.DataFrame(columns=DAILY_STATES)
    c, h, l = daily.close, daily.high, daily.low
    e13, e20, e50, e200 = _ema(c, 13), _ema(c, 20), _ema(c, 50), _ema(c, 200)
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr = _rma(tr, 14)
    um, dm = h.diff(), -l.diff()
    pdi = 100 * _rma(pd.Series(np.where((um > dm) & (um > 0), um, 0.0), index=daily.index), 14) / atr
    mdi = 100 * _rma(pd.Series(np.where((dm > um) & (dm > 0), dm, 0.0), index=daily.index), 14) / atr
    adx = _rma(100 * (pdi - mdi).abs() / (pdi + mdi), 14)
    sg = lambda x: np.sign(x).astype(float)  # noqa: E731
    rising = e20 > e20.shift(5)
    falling = e20 < e20.shift(5)
    S = pd.DataFrame(index=daily.index)
    S["d_close_e20"], S["d_close_e50"], S["d_close_e200"] = sg(c - e20), sg(c - e50), sg(c - e200)
    S["d_e20_e50"], S["d_e50_e200"] = sg(e20 - e50), sg(e50 - e200)
    S["d_e20_rising"], S["d_e13_e20"], S["d_ret20"] = sg(e20 - e20.shift(5)), sg(e13 - e20), sg(c - c.shift(20))
    S["d_di_adx20"] = np.where(adx > 20, sg(pdi - mdi), 0.0)
    S["d_close_e50_e200"] = np.where((c > e50) & (e50 > e200), 1.0, np.where((c < e50) & (e50 < e200), -1.0, 0.0))
    S["d_close_e20_rising"] = np.where((c > e20) & rising, 1.0, np.where((c < e20) & falling, -1.0, 0.0))
    S.loc[S.index[:min(len(S), 200)], ["d_close_e200", "d_e50_e200", "d_close_e50_e200"]] = np.nan  # EMA200 warm-up
    S.loc[S.index[:min(len(S), 50)]] = np.nan
    return S.shift(1)


# ============================================================================ indicators
def _ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def _rma(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(alpha=1 / n, adjust=False).mean()


def _rsi(c: pd.Series, n: int) -> pd.Series:
    d = c.diff()
    up, dn = _rma(d.clip(lower=0), n), _rma((-d).clip(lower=0), n)
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def features(b: pd.DataFrame, minutes: pd.DataFrame, tf: int, fast: int, slow: int,
             dstates: pd.DataFrame | None = None) -> pd.DataFrame:
    c, h, l, o, v = b.close, b.high, b.low, b.open, b.volume
    f = pd.DataFrame(index=b.index)
    f["ef"], f["es"] = _ema(c, fast), _ema(c, slow)
    for n in (13, 20, 50, 200):
        f[f"e{n}"] = _ema(c, n)
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    f["atr"] = _rma(tr, 14)
    f["atr_pct"] = f.atr / c * 100
    f["rsi3"], f["rsi14"] = _rsi(c, 3), _rsi(c, 14)
    f["rsi14_slope"] = f.rsi14.diff(3)
    um, dm = h.diff(), -l.diff()
    pdm = pd.Series(np.where((um > dm) & (um > 0), um, 0.0), index=b.index)
    mdm = pd.Series(np.where((dm > um) & (dm > 0), dm, 0.0), index=b.index)
    pdi, mdi = 100 * _rma(pdm, 14) / f.atr, 100 * _rma(mdm, 14) / f.atr
    f["adx"] = _rma(100 * (pdi - mdi).abs() / (pdi + mdi), 14)
    f["di_diff"], f["adx_slope"] = pdi - mdi, f.adx.diff(3)
    macd = _ema(c, 12) - _ema(c, 26)
    f["macd_hist_atr"], f["macd_atr"] = (macd - _ema(macd, 9)) / f.atr, macd / f.atr
    f["spread_atr"] = (f.ef - f.es) / f.atr
    f["e20_slope_atr"] = (f.e20 - f.e20.shift(4)) / f.atr
    f["e50_slope_atr"] = (f.e50 - f.e50.shift(8)) / f.atr
    f["e200_slope_atr"] = (f.e200 - f.e200.shift(10)) / f.atr
    f["dist_e13_atr"], f["dist_e50_atr"], f["dist_e200_atr"] = (c - f.e13) / f.atr, (c - f.e50) / f.atr, (c - f.e200) / f.atr
    f["vol_ratio"] = v / v.rolling(20).mean()
    f["body_pct"] = (c - o) / (h - l).replace(0, np.nan)
    f["range_atr"] = (h - l) / f.atr
    f["bb_width"] = 4 * c.rolling(20).std() / c.rolling(20).mean() * 100
    f["bbw_rank"] = f.bb_width.rolling(100).rank(pct=True)
    up = (f.ef > f.es).astype(int)
    cross = up.diff().fillna(0) != 0
    f["crosses_20"] = cross.rolling(20).sum()
    last = pd.Series(np.where(cross, np.arange(len(b)), np.nan), index=b.index).ffill().shift()
    f["bars_since_prev_cross"] = np.arange(len(b)) - last
    f["chop"] = 100 * np.log10(tr.rolling(14).sum() / (h.rolling(14).max() - l.rolling(14).min())) / np.log10(14)
    f["minute_of_day"] = b.index.hour * 60 + b.index.minute
    day = pd.Series(b.index.normalize(), index=b.index)
    tp = (h + l + c) / 3
    f["dist_vwap_atr"] = (c - (tp * v).groupby(day).cumsum() / v.groupby(day).cumsum()) / f.atr
    dd = b.groupby(day).agg(dh=("high", "max"), dl=("low", "min"), dc=("close", "last"), do=("open", "first"))
    pdc = dd.dc.shift()
    f["gap_pct"] = day.map((dd.do / pdc - 1) * 100)
    f["day_chg_pct"] = (c / day.map(pdc) - 1) * 100
    f["daily_trend"] = day.map(np.sign(dd.dc.shift() - _ema(dd.dc, 20).shift()))  # known before the session
    f["ret_8"], f["ret_26"] = (c / c.shift(8) - 1) * 100, (c / c.shift(26) - 1) * 100
    # real 60m trend (EMA13 vs EMA20 of completed hourly candles), only for timeframes below 60m
    if tf < 60 and len(minutes):
        hb = resample(minutes, 60)
        if len(hb):
            ht = np.sign(_ema(hb.close, 13) - _ema(hb.close, 20))
            hend = pd.Series(ht.values, index=hb.index + pd.Timedelta(minutes=60))
            bend = b.index + pd.Timedelta(minutes=tf)
            pos = hend.index.searchsorted(bend, side="right") - 1
            f["htf_trend"] = np.where(pos >= 0, hend.values[np.clip(pos, 0, None)], np.nan)
        else:
            f["htf_trend"] = np.nan
    else:
        f["htf_trend"] = np.nan
    for col in DAILY_STATES:  # daily trend states, previous close, mapped to each session
        f[col] = day.map(dstates[col]).to_numpy(float) if dstates is not None and col in dstates else np.nan
    return f


# ============================================================================ trades
def simulate(b: pd.DataFrame, f: pd.DataFrame, plan: Mapping[str, Any], *, intraday_tf: bool, sides: Sequence[int],
             short_last: str, squareoff: str, long_overnight: bool, costs: tuple[float, float]) -> pd.DataFrame:
    """Every fast x slow cross -> one trade under the exit plan. One open position per side at a time."""
    o, h, l, c = (b[x].to_numpy(float) for x in ("open", "high", "low", "close"))
    ef, es, e20, e200, atr = (f[x].to_numpy(float) for x in ("ef", "es", "e20", "e200", "atr"))
    idx = b.index
    day = idx.normalize().to_numpy()
    hm = np.array([t.strftime("%H:%M") for t in idx])
    n = len(b)
    e13 = f["e13"].to_numpy(float)
    up = ef > es
    stop_kind, exit_kind = str(plan.get("stop", "swing")), str(plan.get("exit", "owner"))
    rr, trail, max_bars = float(plan.get("rr", 2.0)), float(plan.get("trail", 2.0)), int(plan.get("max_bars", 100000))
    pullback = str(plan.get("entry", "next_open")) == "pullback"
    near_atr, max_wait = float(plan.get("near_atr", 0.75)), int(plan.get("max_wait", 400))
    t200, e200_atr = str(plan.get("target200", "side")), float(plan.get("e200_atr", 2.0))
    out: list[tuple[Any, ...]] = []
    busy = {1: -1, -1: -1}
    for i in range(201, n - 1):
        if up[i] == up[i - 1] or not np.isfinite(atr[i]):
            continue
        s = 1 if up[i] else -1
        if s not in sides or i <= busy[s]:
            continue
        same_day = intraday_tf and (s == -1 or not long_overnight)
        if s == -1 and not intraday_tf:
            continue  # cash shorts are same-day only
        if same_day and (hm[i] > short_last or day[i + 1] != day[i]):
            continue
        if stop_kind == "swing":
            j = i - 1
            while j > 0 and up[j] != up[i]:
                j -= 1
            st = l[j + 1:i + 1].min() if s == 1 else h[j + 1:i + 1].max()
        q = i  # candle after which we enter (next open)
        if pullback and abs(c[i] - e13[i]) > near_atr * atr[i]:
            # far from EMA13: wait for a candle that dips to EMA13 and closes back on the trade side (owner 2026-11-25)
            q = -1
            for k in range(i + 1, min(n - 1, i + 1 + max_wait)):
                if up[k] != up[i] or (same_day and (day[k] != day[i] or hm[k] > short_last)):
                    break
                if (l[k] <= e13[k] and c[k] > e13[k]) if s == 1 else (h[k] >= e13[k] and c[k] < e13[k]):
                    q = k
                    break
            if q < 0:
                continue
        ei = q + 1
        if same_day and day[ei] != day[q]:
            continue
        e = o[ei]
        if stop_kind != "swing":
            st = e - s * float(stop_kind.removeprefix("atr")) * atr[q]
        risk = (e - st) * s
        if not risk > 0:
            continue
        if t200 == "distance":  # EMA200 is the target only when it lies ahead by at least e200_atr ATR
            mode = "target200" if (e200[q] - e) * s >= e200_atr * atr[q] else "trail20"
        else:
            mode = "target200" if (c[i] - e200[i]) * s < 0 else "trail20"
        tgt, best, cur = e + s * rr * risk, e, st
        k, ex, why = ei, None, ""
        while k < n:
            if same_day and (day[k] != day[ei] or hm[k] >= squareoff):
                ex, why = (o[k] if day[k] == day[ei] else c[k - 1]), "squareoff"
                break
            if (l[k] <= cur) if s == 1 else (h[k] >= cur):
                ex, why = (min(o[k], cur) if s == 1 else max(o[k], cur)), "stop"
                break
            if exit_kind == "owner":
                if mode == "target200" and ((h[k] >= e200[k - 1]) if s == 1 else (l[k] <= e200[k - 1])):
                    ex, why = (max(o[k], e200[k - 1]) if s == 1 else min(o[k], e200[k - 1])), "ema200"
                    break
                if mode == "trail20" and (c[k] - e20[k]) * s < 0:
                    ex, why = c[k], "ema20"
                    break
            elif exit_kind == "opp_cross":
                if up[k] != up[i]:
                    ex, why = c[k], "opp_cross"
                    break
            elif exit_kind == "rr":
                if (h[k] >= tgt) if s == 1 else (l[k] <= tgt):
                    ex, why = (max(o[k], tgt) if s == 1 else min(o[k], tgt)), "target"
                    break
            elif exit_kind == "trail":
                best = max(best, h[k]) if s == 1 else min(best, l[k])
                cur = max(cur, best - trail * atr[k]) if s == 1 else min(cur, best + trail * atr[k])
            if k - ei >= max_bars:
                ex, why = c[k], "time"
                break
            k += 1
        if ex is None:
            break  # still open at the end of data: not counted
        busy[s] = k
        overnight = day[k] != day[ei]
        gross = (ex - e) * s
        net = gross - (costs[1] if overnight else costs[0]) * e
        out.append((idx[i], s, i, e, st, ex, why, idx[k], k - ei, risk / e * 100, net / risk, net / e * 100, gross / risk,
                    int(overnight), idx[ei], int(q > i)))
    return pd.DataFrame(out, columns=["signal", "side", "i", "entry", "stop", "exit", "why", "exit_candle", "bars",
                                      "risk_pct", "R", "ret_pct", "R_gross", "overnight", "entry_candle", "pullback"])


def move_hit(o: np.ndarray, h: np.ndarray, l: np.ndarray, atr: np.ndarray, i: int, s: int,
             up_atr: float, dn_atr: float, horizon: int) -> int:
    e, a = o[i + 1], atr[i]
    for k in range(i + 1, min(i + 1 + horizon, len(o))):
        if ((e - l[k]) if s == 1 else (h[k] - e)) >= dn_atr * a:
            return 0
        if ((h[k] - e) if s == 1 else (e - l[k])) >= up_atr * a:
            return 1
    return 0


def information_check(b: pd.DataFrame, f: pd.DataFrame, lab: Mapping[str, Any], seed: int = 7) -> dict[str, Any]:
    """Share of crosses that run +up ATR before -down ATR vs the same share for random candles."""
    o, h, l = (b[x].to_numpy(float) for x in ("open", "high", "low"))
    atr = f.atr.to_numpy(float)
    up = (f.ef > f.es).to_numpy()
    ua, da, hz = float(lab["up_atr"]), float(lab["down_atr"]), int(lab["horizon_bars"])
    rng = np.random.default_rng(seed)
    cross: dict[int, list[int]] = {1: [], -1: []}
    rand: dict[int, list[int]] = {1: [], -1: []}
    for i in range(201, len(b) - hz - 1):
        if not np.isfinite(atr[i]):
            continue
        if up[i] != up[i - 1]:
            s = 1 if up[i] else -1
            cross[s].append(move_hit(o, h, l, atr, i, s, ua, da, hz))
        if rng.random() < 0.25:
            s = 1 if rng.random() < 0.5 else -1
            rand[s].append(move_hit(o, h, l, atr, i, s, ua, da, hz))
    return {f"{k}_{s}": [len(v[s]), float(np.mean(v[s])) if v[s] else None]
            for k, v in (("cross", cross), ("random", rand)) for s in (1, -1)}


# ============================================================================ per-symbol worker
def process_symbol(sym: str, tfs: Sequence[str], cfg: Mapping[str, Any], run_dir: str) -> dict[str, Any]:
    t0 = time.monotonic()
    roots = [rpath(r) for r in cfg["data_roots"]]
    minutes, info = load_minutes(sym, roots, rpath(cfg["cache_root"]) / "minute")
    res: dict[str, Any] = {"sym": sym, "info": info, "tf": {}}
    if len(minutes) < int(cfg.get("min_minutes", 20000)):
        res["skipped"] = f"only {len(minutes)} minute candles"
        return res
    daily = load_daily(sym, rpath(cfg.get("daily_root", "../data/raw/shoonya/NSE")),
                       rpath(cfg.get("corporate_actions_root", "../data/reference/corporate-actions")))
    dstates = daily_states(daily, minutes)
    res["info"]["daily_candles"] = int(len(daily))
    costs = round_trip_costs(cfg)
    ses = cfg["session"]
    side_map = {"long": 1, "short": -1}
    sides = [side_map[s] for s in cfg["sides"]]
    for tf in tfs:
        out = Path(run_dir) / "trades" / tf / f"{sym}.csv.gz"
        if out.exists():
            res["tf"][tf] = json.loads((out.with_name(f"{sym}.info.json")).read_text(encoding="utf-8"))
            continue
        tm = tf_minutes(tf)
        b = resample(minutes, tm) if tm < SESSION_MINUTES else resample(minutes, SESSION_MINUTES)
        parts, tinfo = [], {"candles": len(b)}
        for fast, slow in cfg["crosses"]:
            f = features(b, minutes, tm, int(fast), int(slow), dstates)
            tinfo[f"info_{fast}x{slow}"] = information_check(b, f, cfg["move_label"])
            fr = f.reset_index(drop=True)
            for ename, plan in cfg["exits"].items():
                t = simulate(b, f, plan, intraday_tf=tm < SESSION_MINUTES, sides=sides, short_last=ses["short_last_entry"],
                             squareoff=ses["squareoff"], long_overnight=bool(cfg.get("long_overnight", True)), costs=costs)
                if t.empty:
                    continue
                t = t.join(fr[[x for x in cfg["features"] if x in fr.columns]], on="i")  # risk_pct comes from the trade
                for col in DIRECTIONAL & set(cfg["features"]):
                    t[col] = t[col] * t.side
                for col in MIRRORED & set(cfg["features"]):
                    t[col] = np.where(t.side == 1, t[col], 100 - t[col])
                t.insert(0, "exit_plan", ename)
                t.insert(0, "cross", f"{fast}x{slow}")
                parts.append(t)
        out.parent.mkdir(parents=True, exist_ok=True)
        df = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
        tmp = out.with_suffix(".tmp")
        df.to_csv(tmp, index=False, compression="gzip")
        tmp.replace(out)
        tinfo["trades"] = len(df)
        out.with_name(f"{sym}.info.json").write_text(json.dumps(tinfo), encoding="utf-8")
        res["tf"][tf] = tinfo
    res["seconds"] = round(time.monotonic() - t0, 1)
    return res


# ============================================================================ rule search
Cond = tuple[str, str, float]


def conditions(dev: pd.DataFrame, feats: Sequence[str], qs: Sequence[float]) -> list[Cond]:
    cs: list[Cond] = []
    for c in feats:
        v = dev[c].dropna() if c in dev else pd.Series(dtype=float)
        if len(v) < 10:
            continue
        if v.nunique() <= 3:
            cs += [(c, "==", float(u)) for u in sorted(v.unique())]
            continue
        for q in qs:
            th = float(np.round(v.quantile(q), 4))
            cs += [(c, ">=", th), (c, "<=", th)]
    return list(dict.fromkeys(cs))


def cmask(df: pd.DataFrame, cd: Cond) -> np.ndarray:
    c, op, th = cd
    x = df[c].to_numpy(float)
    with np.errstate(invalid="ignore"):
        return (x >= th) if op == ">=" else (x <= th) if op == "<=" else (x == th)


def rule_mask(df: pd.DataFrame, rule: Sequence[Cond]) -> np.ndarray:
    m = np.ones(len(df), dtype=bool)
    for cd in rule:
        m &= cmask(df, cd)
    return m


def rule_text(rule: Sequence[Cond]) -> str:
    return " and ".join(f"{c} {op} {th:g}" for c, op, th in rule) if rule else "(no filter)"


class Scan:
    """Vectorised scan of all single conditions and all pairs (different features) on the dev window."""

    def __init__(self, dev: pd.DataFrame, conds: list[Cond], min_n: int, z: float):
        self.conds, self.min_n, self.z = conds, min_n, z
        self.C = np.vstack([cmask(dev, c) for c in conds]).astype(np.float32) if conds else np.zeros((0, len(dev)), np.float32)
        n = len(dev)
        self.h = (np.arange(n) < n // 2).astype(np.float32)  # dev is in time order
        feat = np.array([c[0] for c in conds])
        k = len(conds)
        self.valid_pair = (feat[:, None] != feat[None, :]) & np.triu(np.ones((k, k), dtype=bool), 1)
        self.n1, self.n2 = self.C.sum(1), self.C @ self.C.T
        Ch = self.C * self.h
        self.n1a, self.n2a = Ch.sum(1), Ch @ self.C.T
        self.n1b, self.n2b = self.n1 - self.n1a, self.n2 - self.n2a

    def scores(self, R: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        R = R.astype(np.float32)
        CR, CR2 = self.C * R, self.C * R * R
        out = []
        for sub, n, na, nb in ((None, self.n1, self.n1a, self.n1b), ("pair", self.n2, self.n2a, self.n2b)):
            if sub is None:
                s, q, sa = CR.sum(1), CR2.sum(1), (CR * self.h).sum(1)
            else:
                s, q, sa = CR @ self.C.T, CR2 @ self.C.T, (CR * self.h) @ self.C.T
            sb = s - sa
            with np.errstate(invalid="ignore", divide="ignore"):
                mean = s / n
                sd = np.sqrt(np.maximum(q / n - mean * mean, 0))
                lcb = mean - self.z * sd / np.sqrt(n)
                ok = (n >= self.min_n) & (na >= self.min_n / 4) & (nb >= self.min_n / 4) & (sa / na > 0) & (sb / nb > 0)
            if sub == "pair":
                ok &= self.valid_pair
            out.append(np.where(ok, lcb, -np.inf))
        return out[0], out[1]

    def best(self, R: np.ndarray, top: int) -> list[tuple[tuple[Cond, ...], float]]:
        s1, s2 = self.scores(R)
        found: list[tuple[tuple[Cond, ...], float]] = []
        for i in np.argsort(-s1)[:top]:
            if np.isfinite(s1[i]):
                found.append(((self.conds[i],), float(s1[i])))
        flat = np.argsort(-s2, axis=None)[:top]
        for f_ in flat:
            i, j = divmod(int(f_), s2.shape[1])
            if np.isfinite(s2[i, j]):
                found.append(((self.conds[i], self.conds[j]), float(s2[i, j])))
        return sorted(found, key=lambda x: -x[1])[:top]

    def max_score(self, R: np.ndarray) -> float:
        s1, s2 = self.scores(R)
        return float(max(s1.max(initial=-np.inf), s2.max(initial=-np.inf)))


def recency_w(days: pd.Series, decay: float) -> np.ndarray:
    d = pd.to_datetime(days).dt.normalize()
    sessions = pd.Series(sorted(d.unique()))
    rank = d.map({v: i for i, v in enumerate(sessions)}).to_numpy(float)
    age = rank.max() - rank if len(rank) else rank
    return (1 + age / decay) ** -2


def measure(x: pd.DataFrame, decay: float) -> dict[str, Any]:
    if len(x) == 0:
        return {"n": 0}
    R, ret = x.R.to_numpy(float), x.ret_pct.to_numpy(float)
    loss = -ret[ret <= 0].sum()
    w = recency_w(x.signal, decay)
    months = x.groupby(pd.to_datetime(x.signal).dt.to_period("M")).R.mean()
    return {"n": int(len(x)), "win": round(float((R > 0).mean()), 3), "avg_R": round(float(R.mean()), 3),
            "avg_R_w": round(float((R * w).sum() / w.sum()), 3), "avg_R_gross": round(float(x.R_gross.mean()), 3),
            "ret_pct": round(float(ret.sum()), 2),
            "pf": round(float(ret[ret > 0].sum() / loss), 2) if loss > 0 else 99.0,
            "months_pos": f"{int((months > 0).sum())}/{len(months)}"}


def search_one(df: pd.DataFrame, cfg: Mapping[str, Any], scope: str, extra_rules: Sequence[Sequence[Cond]] = ()
               ) -> dict[str, Any]:
    """Dev scan -> best rule -> permutation p -> one look at test. scope = 'stock' or 'pooled'."""
    se, acc = cfg["search"], cfg["acceptance"][scope]
    cut = pd.Timestamp(cfg["cutoff"]) + pd.Timedelta(hours=23, minutes=59)
    df = df.sort_values("signal").reset_index(drop=True)
    sig = pd.to_datetime(df.signal)
    dev, test = df[sig <= cut].reset_index(drop=True), df[sig > cut].reset_index(drop=True)
    decay = float(cfg.get("recency_decay", 100))
    min_n = int(se[f"min_dev_trades_{scope}"])
    out: dict[str, Any] = {"base_dev": measure(dev, decay), "base_test": measure(test, decay), "rules": []}
    if len(dev) < min_n:
        out["note"] = f"too few dev trades ({len(dev)} < {min_n})"
        return out
    conds = conditions(dev, cfg["features"], se["quantiles"])
    scan = Scan(dev, conds, min_n, float(se.get("lcb_z", 1.0)))
    R = dev.R.to_numpy(float)
    top = scan.best(R, int(se.get("top_k_report", 10)))
    out["tested_rules"] = int(len(conds) + scan.valid_pair.sum())
    perms = int(se[f"permutations_{scope}"])
    null: list[float] = []
    if top and perms:
        rng = np.random.default_rng(11)
        null = [scan.max_score(rng.permutation(R)) for _ in range(perms)]
    cands = [(tuple(r), s, "scan") for r, s in top] + [(tuple(r), np.nan, "llm") for r in extra_rules]
    for rank, (rule, score, origin) in enumerate(cands):
        md, mt = rule_mask(dev, rule), rule_mask(test, rule)
        d, t = measure(dev[md], decay), measure(test[mt], decay)
        if origin == "scan":
            p = (1 + sum(v >= score for v in null)) / (1 + len(null)) if null else None
        else:  # single pre-registered hypothesis: own permutation of the dev mean, Bonferroni over LLM rules
            rr = R[md]
            if len(rr) >= min_n:
                rng = np.random.default_rng(13)
                nb = [rng.permutation(R)[:len(rr)].mean() for _ in range(max(perms, 200))]
                p = min(1.0, (1 + sum(v >= rr.mean() for v in nb)) / (1 + len(nb)) * max(1, len(extra_rules)))
            else:
                p = None
        passed = bool(t.get("n", 0) >= acc["min_test_trades"] and t.get("avg_R", -9) >= acc["min_test_avg_r"]
                      and t.get("pf", 0) >= acc["min_test_pf"] and p is not None and p <= acc["max_perm_p"]
                      and d.get("n", 0) >= min_n)
        out["rules"].append({"rank": rank + 1, "origin": origin, "rule": [list(c) for c in rule], "text": rule_text(rule),
                             "dev_score_lcb": None if not np.isfinite(score) else round(float(score), 4),
                             "perm_p": None if p is None else round(float(p), 3), "dev": d, "test": t, "passed": passed})
    return out


# ============================================================================ LLM proposals (aggregate dev stats only)
LLM_SYSTEM = (
    "You are a careful quantitative researcher. An EMA fast x slow crossover is the mandatory trigger on NSE cash "
    "equities. You see ONLY aggregate development-window statistics of past crossovers: for each indicator, the "
    "average R (after costs) and the share of 'good moves' in its lower / middle / upper third. Propose simple, "
    "economically sensible filters (1 to 3 conditions each) that keep enough trades and should lift average R. "
    "Use ONLY the listed feature names and ops >=, <=, ==. Reply with ONE JSON object, no prose outside it.")
LLM_SCHEMA = ('{"rules": [{"label": "<= 6 words", "rationale": "one sentence", '
              '"conditions": [{"feature": "<name>", "op": ">=|<=|==", "value": <number>}]}]}')


def tercile_table(dev: pd.DataFrame, feats: Sequence[str]) -> list[dict[str, Any]]:
    rows = []
    for c in feats:
        v = dev[c]
        if v.notna().sum() < 30:
            continue
        try:
            q = pd.qcut(v, 3, labels=False, duplicates="drop", retbins=True)
        except ValueError:
            continue
        lab, edges = q
        for k in sorted(lab.dropna().unique()):
            x = dev[lab == k]
            rows.append({"feature": c, "third": int(k), "from": round(float(edges[int(k)]), 3),
                         "to": round(float(edges[int(k) + 1]), 3), "n": int(len(x)), "avg_R": round(float(x.R.mean()), 3),
                         "win": round(float((x.R > 0).mean()), 3)})
    return rows


def llm_rules(dev: pd.DataFrame, cfg: Mapping[str, Any], mode: str, label: str, log: Any, spent: list[float]
              ) -> list[list[Cond]]:
    if mode == "none" or len(dev) < 60:
        return []
    from ..llm.registry import load_registry
    from . import tune_llm as tl
    reg = load_registry(rpath(cfg["llm"].get("providers_file", "config/research/providers.json")))
    lc = cfg["llm"]
    prompt = json.dumps({
        "context": label, "costs": "round trip ~0.2% intraday, ~0.39% overnight",
        "base_dev": measure(dev, float(cfg.get("recency_decay", 100))),
        "feature_meaning": "directional features are already flipped for shorts (high = with the trade); "
                           "rsi values for shorts are 100-rsi",
        "features": list(cfg["features"]), "terciles": tercile_table(dev, cfg["features"]),
        "ask": f"Propose up to {int(lc.get('rules_per_call', 8))} rules.", "schema": LLM_SCHEMA}, separators=(",", ":"))
    tiers = (["local"] if mode in ("local", "both") else []) + (["cloud"] if mode in ("cloud", "both") else [])
    rules: list[list[Cond]] = []
    feats = set(cfg["features"])
    for tier in tiers:
        tcfg = lc[tier]
        for pname in tcfg["providers"]:
            p = reg.providers.get(pname)
            if p is None:
                continue
            if not p.local:
                price = p.pricing or {}
                worst = (len(prompt) / 4 * float(price.get("input_per_1k", 0.003)) + 3000 * float(price.get("output_per_1k", 0.015))) / 1000
                if spent[0] + worst > float(lc.get("max_cloud_usd", 2.0)):
                    log(f"    LLM cloud spend cap reached (${spent[0]:.2f}); skip")
                    continue
            try:
                reply = tl.call(p, tcfg["model"], LLM_SYSTEM, prompt, temperature=float(tcfg.get("temperature", 0.4)))
                spent[0] += float(reply.get("usd", 0.0))
                obj = tl.parse_json(reply["text"])
            except Exception as exc:  # provider down / bad JSON: the scan still runs
                log(f"    LLM {pname} failed: {str(exc)[:160]}")
                continue
            got = 0
            for r in obj.get("rules", [])[: int(lc.get("rules_per_call", 8))]:
                try:
                    cs = [(str(c["feature"]), str(c["op"]), float(c["value"])) for c in r.get("conditions", [])]
                except (KeyError, TypeError, ValueError):
                    continue
                if 1 <= len(cs) <= 3 and all(c[0] in feats and c[1] in (">=", "<=", "==") and math.isfinite(c[2]) for c in cs):
                    rules.append(cs)
                    got += 1
            log(f"    LLM {pname} ({tcfg['model']}): {got} valid rules, {reply.get('seconds')}s, ${reply.get('usd', 0)}")
            break  # first working provider of the tier
    uniq: dict[str, list[Cond]] = {rule_text(r): r for r in rules}
    return list(uniq.values())


# ============================================================================ main
class Lab:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.cfg = load_config(Path(args.config) if args.config else DEFAULT_CONFIG)
        self.syms = universe(args, self.cfg)
        self.tfs = [t.strip() for t in (args.tf or ",".join(self.cfg["timeframes"])).split(",") if t.strip()]
        tag = args.run or ("-".join(self.tfs) + "-" + (self.syms[0] if len(self.syms) == 1 else (args.universe or "nifty100")))
        self.dir = rpath(self.cfg["out_root"]) / tag
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.dir / "state.json"
        self.state: dict[str, Any] = (json.loads(self.state_path.read_text(encoding="utf-8"))
                                      if self.state_path.exists() and not args.rebuild else {"symbols": {}, "llm_usd": 0.0})
        (self.dir / "config.used.json").write_text(json.dumps(self.cfg, indent=1), encoding="utf-8")

    def log(self, msg: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        print(line, flush=True)
        with (self.dir / "progress.log").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def save(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1, default=str), encoding="utf-8")
        tmp.replace(self.state_path)

    # ---------------------------------------------------------------- phase 1
    def build(self) -> None:
        if self.args.rebuild:
            for tf in self.tfs:
                for p in (self.dir / "trades" / tf).glob("*"):
                    p.unlink()
        todo = [s for s in self.syms if not all((self.dir / "trades" / tf / f"{s}.csv.gz").exists() for tf in self.tfs)]
        self.log(f"phase 1: {len(self.syms)} stocks x {self.tfs}; {len(todo)} to build, workers={self.args.workers}")
        t0, done = time.monotonic(), 0
        if self.args.workers <= 1:
            for s in todo:
                self._record(process_symbol(s, self.tfs, self.cfg, str(self.dir)))
                done += 1
                self._eta(done, len(todo), t0)
        else:
            with ProcessPoolExecutor(max_workers=self.args.workers) as ex:
                futs = {ex.submit(process_symbol, s, self.tfs, self.cfg, str(self.dir)): s for s in todo}
                for fu in as_completed(futs):
                    try:
                        self._record(fu.result())
                    except Exception as exc:
                        self.log(f"  {futs[fu]} FAILED: {str(exc)[:200]}")
                    done += 1
                    self._eta(done, len(todo), t0)
        self.save()

    def _record(self, r: Mapping[str, Any]) -> None:
        self.state["symbols"][r["sym"]] = {k: v for k, v in r.items() if k != "sym"}
        msg = r.get("skipped") or ", ".join(f"{tf}: {v.get('trades', 0)} trades" for tf, v in r.get("tf", {}).items())
        self.log(f"  {r['sym']}: {msg} (files {r['info'].get('files')}, rejected {r['info'].get('rejected')})")

    def _eta(self, done: int, total: int, t0: float) -> None:
        if done % 10 == 0 or done == total:
            el = time.monotonic() - t0
            self.log(f"  progress {done}/{total}, {el:.0f}s elapsed, ~{el / done * (total - done):.0f}s left")
            self.save()

    # ---------------------------------------------------------------- phase 2
    def load_tf(self, tf: str) -> pd.DataFrame:
        parts = []
        for s in self.syms:
            p = self.dir / "trades" / tf / f"{s}.csv.gz"
            if p.exists() and p.stat().st_size > 30:
                try:
                    d = pd.read_csv(p, compression="gzip")
                except (pd.errors.EmptyDataError, OSError):
                    continue
                if len(d):
                    d["sym"] = s
                    parts.append(d)
        return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()

    def analyse(self) -> None:
        results: dict[str, Any] = {}
        board: list[dict[str, Any]] = []
        spent = [float(self.state.get("llm_usd", 0.0))]
        for tf in self.tfs:
            a = self.load_tf(tf)
            if a.empty:
                self.log(f"phase 2 {tf}: no trades")
                continue
            self.log(f"phase 2 {tf}: {len(a)} trades from {a.sym.nunique()} stocks")
            results[tf] = {}
            for (cross, plan, side), g in a.groupby(["cross", "exit_plan", "side"]):
                key = f"{tf} {cross} {plan} {'long' if side == 1 else 'short'}"
                r: dict[str, Any] = {}
                cut = pd.Timestamp(self.cfg["cutoff"]) + pd.Timedelta(hours=23, minutes=59)
                extra: list[list[Cond]] = []
                if a.sym.nunique() > 1:
                    if self.args.llm != "none" and plan in self.cfg["llm"].get("exit_plans", [plan]):
                        dev = g[pd.to_datetime(g.signal) <= cut]
                        extra = llm_rules(dev, self.cfg, self.args.llm, key, self.log, spent)
                        self.state["llm_usd"] = spent[0]
                    r["pooled"] = search_one(g, self.cfg, "pooled", extra)
                    self._board(board, key, "POOLED", r["pooled"])
                r["stocks"] = {}
                for sym, gs in g.groupby("sym"):
                    xr: list[list[Cond]] = []
                    if a.sym.nunique() == 1 and self.args.llm != "none" and plan in self.cfg["llm"].get("exit_plans", [plan]):
                        xr = llm_rules(gs[pd.to_datetime(gs.signal) <= cut], self.cfg, self.args.llm, key + " " + sym,
                                       self.log, spent)
                        self.state["llm_usd"] = spent[0]
                    if "pooled" in r:  # pooled rules are fixed before the stock's test window is looked at
                        xr += [[tuple(c) for c in x["rule"]] for x in r["pooled"]["rules"][:3]]
                    rs = search_one(gs, self.cfg, "stock", xr)
                    r["stocks"][sym] = rs
                    self._board(board, key, sym, rs)
                results[tf][f"{cross} {plan} {side}"] = r
                npass = sum(x["passed"] for v in r["stocks"].values() for x in v["rules"])
                pp = sum(x["passed"] for x in r.get("pooled", {}).get("rules", []))
                self.log(f"  {key}: base dev R {r.get('pooled', next(iter(r['stocks'].values())))['base_dev'].get('avg_R')}, "
                         f"passing rules: pooled {pp}, stock-level {npass}")
            self.save()
        self.learned = self.learn_settings(results)
        (self.dir / "results.json").write_text(json.dumps(results, indent=1, default=str), encoding="utf-8")
        (self.dir / "learned_settings.json").write_text(json.dumps(self.learned, indent=1, default=str), encoding="utf-8")
        pd.DataFrame(board).to_csv(self.dir / "leaderboard.csv", index=False)
        self.report(results, board)

    def learn_settings(self, results: Mapping[str, Any]) -> list[dict[str, Any]]:
        """For every grid family (e.g. owner2 near_atr x e200_atr) pick the variant with the best DEV average R,
        pooled and per stock, then show that variant's test result. Unfiltered trades only."""
        fam = self.cfg["exit_family"]
        min_n = int(self.cfg["search"]["min_dev_trades_stock"])
        rows: list[dict[str, Any]] = []
        for tf, rr in results.items():
            groups: dict[tuple[str, str, str], list[tuple[str, Mapping[str, Any]]]] = {}
            for k, r in rr.items():
                cross, plan, side = k.split()
                if fam.get(plan, plan) != plan:
                    groups.setdefault((cross, fam[plan], side), []).append((plan, r))
            for (cross, family, side), vs in groups.items():
                scopes = (["POOLED"] if any("pooled" in r for _, r in vs) else []) + sorted(
                    {s for _, r in vs for s in r["stocks"]})
                for sc in scopes:
                    cand = []
                    for plan, r in vs:
                        base = r.get("pooled") if sc == "POOLED" else r["stocks"].get(sc)
                        if base and base["base_dev"].get("n", 0) >= min_n:
                            cand.append((base["base_dev"]["avg_R"], plan, base))
                    if not cand:
                        continue
                    best = max(cand, key=lambda x: x[0])
                    rows.append({"tf": tf, "cross": cross, "family": family, "side": "long" if side == "1" else "short",
                                 "scope": sc, "chosen": best[1], "variants": len(cand), "dev": best[2]["base_dev"],
                                 "test": best[2]["base_test"],
                                 "dev_R_all_variants": sorted(round(c[0], 3) for c in cand)})
        return rows

    @staticmethod
    def _board(board: list[dict[str, Any]], key: str, who: str, r: Mapping[str, Any]) -> None:
        for x in r.get("rules", [])[:3]:
            board.append({"key": key, "scope": who, "rule": x["text"], "origin": x["origin"], "perm_p": x["perm_p"],
                          "dev_n": x["dev"].get("n"), "dev_R": x["dev"].get("avg_R"), "test_n": x["test"].get("n"),
                          "test_R": x["test"].get("avg_R"), "test_R_w": x["test"].get("avg_R_w"),
                          "test_pf": x["test"].get("pf"), "test_win": x["test"].get("win"), "passed": x["passed"],
                          "base_test_R": r["base_test"].get("avg_R")})

    # ---------------------------------------------------------------- report
    def report(self, results: Mapping[str, Any], board: list[dict[str, Any]]) -> None:
        L = [f"# Cross lab - {self.dir.name}", "",
             f"Generated {datetime.now():%Y-%m-%d %H:%M}. Stocks: {len(self.syms)}. Timeframes: {', '.join(self.tfs)}. "
             f"Dev = up to {self.cfg['cutoff']}, test = after. Costs from config/app/gplm.json. "
             "R = result / initial risk, after costs. Test results were looked at once, after the rule was fixed.", ""]
        L += ["## 1. Does the cross carry information?", "",
              "Share of signals that run +{up} ATR before -{dn} ATR within {hz} candles. If crosses are no better than "
              "random candles, filters must supply the edge.".format(up=self.cfg["move_label"]["up_atr"],
                                                                     dn=self.cfg["move_label"]["down_atr"],
                                                                     hz=self.cfg["move_label"]["horizon_bars"]), "",
              "| TF | cross | long: cross / random | short: cross / random |", "|---|---|---|---|"]
        for tf in self.tfs:
            for fast, slow in self.cfg["crosses"]:
                acc: dict[str, list[float]] = {}
                for s in self.syms:
                    ip = self.dir / "trades" / tf / f"{s}.info.json"
                    try:
                        info = json.loads(ip.read_text(encoding="utf-8")).get(f"info_{fast}x{slow}", {})
                    except (OSError, ValueError):
                        info = {}
                    for k, (n, v) in info.items():
                        if v is not None:
                            acc.setdefault(k, [0, 0.0])
                            acc[k][0] += n
                            acc[k][1] += n * v
                def sh(k: str) -> str:
                    return f"{acc[k][1] / acc[k][0]:.1%}" if k in acc and acc[k][0] else "-"
                L.append(f"| {tf} | {fast}x{slow} | {sh('cross_1')} / {sh('random_1')} | {sh('cross_-1')} / {sh('random_-1')} |")
        L += ["", "## 2. Unfiltered crossover by exit plan", "",
              "| TF | cross | exit | side | dev n | dev avg R | dev gross R | test n | test avg R | test PF |", "|---|---|---|---|---|---|---|---|---|---|"]
        for tf, rr in results.items():
            for k, r in rr.items():
                cross, plan, side = k.split()
                base = r.get("pooled") or next(iter(r["stocks"].values()))
                d, t = base["base_dev"], base["base_test"]
                L.append(f"| {tf} | {cross} | {plan} | {'long' if side == '1' else 'short'} | {d.get('n')} | {d.get('avg_R')} | "
                         f"{d.get('avg_R_gross')} | {t.get('n')} | {t.get('avg_R')} | {t.get('pf')} |")
        learned = getattr(self, "learned", [])
        if learned:
            L += ["", "## 2b. Learned settings (grid families; variant chosen on dev, test looked at once)", "",
                  "| TF | family | side | scope | chosen | dev n / R / win | test n / R / PF / win | dev R of all variants |",
                  "|---|---|---|---|---|---|---|---|"]
            for x in learned[: int(self.cfg["search"].get("report_rows", 400))]:
                d, t = x["dev"], x["test"]
                L.append(f"| {x['tf']} | {x['family']} | {x['side']} | {x['scope']} | {x['chosen']} | {d.get('n')} / "
                         f"{d.get('avg_R')} / {d.get('win')} | {t.get('n')} / {t.get('avg_R')} / {t.get('pf')} / {t.get('win')} | "
                         f"{x['dev_R_all_variants']} |")
        passed = [b for b in board if b["passed"]]
        L += ["", f"## 3. Rules that passed every gate ({len(passed)})", ""]
        if passed:
            L += ["| key | scope | rule | origin | p | dev n / R | test n / R / R(recent) / PF / win |", "|---|---|---|---|---|---|---|"]
            for b in sorted(passed, key=lambda x: -(x["test_R"] or 0)):
                L.append(f"| {b['key']} | {b['scope']} | {b['rule']} | {b['origin']} | {b['perm_p']} | {b['dev_n']} / {b['dev_R']} | "
                         f"{b['test_n']} / {b['test_R']} / {b['test_R_w']} / {b['test_pf']} / {b['test_win']} |")
        else:
            L.append("None. No filter combination beat the costs out of sample with a credible permutation p-value. "
                     "This is a result, not an error: see section 4 for the closest candidates.")
        L += ["", "## 4. Best dev rules and what happened on test (top 3 per key)", "",
              "| key | scope | rule | origin | p | dev n / R | test n / R / PF | base test R |", "|---|---|---|---|---|---|---|---|"]
        for b in board[: int(self.cfg["search"].get("report_rows", 400))]:
            L.append(f"| {b['key']} | {b['scope']} | {b['rule']} | {b['origin']} | {b['perm_p']} | {b['dev_n']} / {b['dev_R']} | "
                     f"{b['test_n']} / {b['test_R']} / {b['test_pf']} | {b['base_test_R']} |")
        L += ["", "Gates: " + json.dumps(self.cfg["acceptance"]), ""]
        (self.dir / "REPORT.md").write_text("\n".join(L), encoding="utf-8")
        self.bundle(passed)
        self.log(f"done -> {self.dir / 'REPORT.md'} ({len(passed)} passing rules)")

    def bundle(self, passed: list[dict[str, Any]]) -> None:
        strategies = []
        for b in passed:
            tf, cross, plan, side = b["key"].split()
            fast, slow = cross.split("x")
            fn = "cross_above" if side == "long" else "cross_below"
            sid = "XLAB-" + hashlib.sha1(f"{b['key']}|{b['scope']}|{b['rule']}".encode()).hexdigest()[:10]
            strategies.append({
                "id": sid, "name": f"EMA{fast}x{slow} {side} {tf} - {b['rule']}", "enabled": False, "direction": side,
                "applicability": {"symbols": "*" if b["scope"] == "POOLED" else [b["scope"]], "timeframes": [tf]},
                "entry_trigger": f"{fn}(ema(close, {fast}), ema(close, {slow}))",
                "filters_trade_direction": b["rule"],
                "filters_note": "Directional features are measured in the trade's direction (shorts: sign flipped; RSI = 100-RSI).",
                "exit_plan": {plan: self.cfg["exits"][plan]},
                "evidence": {k: b[k] for k in ("perm_p", "dev_n", "dev_R", "test_n", "test_R", "test_R_w", "test_pf", "test_win")},
            })
        doc = {"contract": "stock-gplm.strategy-bundle.v1", "source": f"cross_lab run {self.dir.name}",
               "defaults": {"origin": "AI_GENERATED", "tags": ["cross_lab", "discovered"]}, "strategies": strategies}
        (self.dir / "candidates.json").write_text(json.dumps(doc, indent=1, default=str), encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config")
    ap.add_argument("--symbols", help="comma list, e.g. RELIANCE,TCS")
    ap.add_argument("--universe", help="name in config.universes or a csv/txt path (default nifty100)")
    ap.add_argument("--tf", help="comma list, e.g. 5m,15m,60m,1d (default config.timeframes)")
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    ap.add_argument("--llm", choices=["none", "local", "cloud", "both"], default="none")
    ap.add_argument("--run", help="run folder name (default from timeframes + symbols)")
    ap.add_argument("--rebuild", action="store_true", help="recompute trades even if present")
    args = ap.parse_args(argv)
    lab = Lab(args)
    lab.log(f"cross lab -> {lab.dir}")
    lab.build()
    lab.analyse()
    return 0


if __name__ == "__main__":
    sys.exit(main())

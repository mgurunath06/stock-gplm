"""Bounded, cached minute readers used by cross-model research.

Kite is the primary research source.  This module never edits provider files,
never fills missing minutes, and keeps quality decisions in derived metadata.
"""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from . import cross_lab

SESSION_START = 9 * 60 + 15
OHLCV = ["open", "high", "low", "close", "volume"]
DEFAULT_SCHEDULE = [
    {"from_date": "1900-01-01", "fo_stocks_continuous_end": "15:30", "others_continuous_end": "15:30"},
    {"from_date": "2026-08-03", "fo_stocks_continuous_end": "15:15", "others_continuous_end": "15:30"},
    {"from_date": "2026-12-07", "fo_stocks_continuous_end": "15:30", "others_continuous_end": "15:30"},
]


def _path(value: str | Path, cfg: Mapping[str, Any]) -> Path:
    path = Path(value)
    if path.is_absolute():
        return path
    base = Path(cfg.get("project_root", Path(__file__).resolve().parents[3]))
    return (base / path).resolve()


def _safe_symbol(symbol: str) -> str:
    return "".join(c if c.isalnum() or c in "-_&" else "_" for c in symbol)


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    tmp.replace(path)


def _manifest_files(symbol: str, cfg: Mapping[str, Any]) -> list[tuple[Path, Path, Mapping[str, Any]]]:
    root = _path(cfg.get("kite_minute_root", "../data/raw/kite-minute/NSE"), cfg)
    folder = root / _safe_symbol(symbol)
    result: list[tuple[Path, Path, Mapping[str, Any]]] = []
    if not folder.is_dir():
        return result
    for manifest in sorted(folder.glob("*.csv.gz.json")):
        data = manifest.with_name(manifest.name[:-5])
        try:
            meta = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.is_file() and isinstance(meta.get("sha256"), str):
            result.append((data, manifest, meta))
    return result


def _listing_dates(cfg: Mapping[str, Any]) -> dict[str, str]:
    return {str(k).upper(): str(v) for k, v in cfg.get("listing_dates", {}).items()}


def _signature(symbol: str, files: Sequence[tuple[Path, Path, Mapping[str, Any]]], cfg: Mapping[str, Any]) -> str:
    payload = {
        "symbol": symbol,
        "manifests": [(str(p), m.get("sha256"), m.get("rows")) for p, _, m in files],
        "config": cfg,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _empty() -> pd.DataFrame:
    return pd.DataFrame(columns=OHLCV, index=pd.DatetimeIndex([], name="timestamp"))


def _quality(frame: pd.DataFrame, symbol: str, cfg: Mapping[str, Any]) -> tuple[pd.DataFrame, dict[str, Any]]:
    quality: dict[str, Any] = {"symbol": symbol, "rows_raw": int(len(frame)), "reuse_guard_date": None,
                               "listing_date": _listing_dates(cfg).get(symbol.upper()), "spikes_flagged": 0,
                               "spike_timestamps": []}
    if frame.empty:
        return frame, quality
    days = pd.DatetimeIndex(frame.index.normalize().unique()).sort_values()
    if len(days) > 1:
        gaps = np.diff(days.values).astype("timedelta64[D]").astype(int)
        hits = np.flatnonzero(gaps > int(cfg.get("symbol_reuse_gap_days", 60)))
        if len(hits):
            guard = days[int(hits[-1]) + 1]
            quality["reuse_guard_date"] = str(guard.date())
            frame = frame[frame.index.normalize() >= guard]
    listing = quality["listing_date"]
    if listing:
        frame = frame[frame.index.normalize() >= pd.Timestamp(listing)]
    if len(frame) > 1:
        threshold = float(cfg.get("spike_threshold", 0.20))
        horizon = int(cfg.get("spike_revert_minutes", 5))
        close = frame.close.astype(float)
        move = close.pct_change().abs() > threshold
        flagged: list[str] = []
        for i in np.flatnonzero(move.to_numpy()):
            prior = float(close.iloc[i - 1])
            horizon_end = pd.Timestamp(close.index[i].to_pydatetime() + timedelta(minutes=horizon))
            later = close[(close.index > close.index[i]) & (close.index <= horizon_end)]
            # A spike is harmless for this check if price returns within 20% of
            # the pre-move level in the next five observed minutes.
            if later.empty or not ((later / prior - 1).abs() <= threshold).any():
                flagged.append(frame.index[i].isoformat())
        quality["spikes_flagged"] = len(flagged)
        quality["spike_timestamps"] = flagged
    quality["rows"] = int(len(frame))
    quality["days"] = int(frame.index.normalize().nunique()) if len(frame) else 0
    quality["first_date"] = str(frame.index.min().date()) if len(frame) else None
    quality["last_date"] = str(frame.index.max().date()) if len(frame) else None
    return frame, quality


def load_minutes_kite(symbol: str, cfg: Mapping[str, Any], cache: Path) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Load adjusted Kite CSV windows only, returning cross_lab's OHLCV shape."""
    files = _manifest_files(symbol, cfg)
    sig = _signature(symbol, files, cfg)
    cache.mkdir(parents=True, exist_ok=True)
    stem = cache / f"kite-{_safe_symbol(symbol)}-{sig[:20]}"
    npz, meta_path = stem.with_suffix(".npz"), stem.with_suffix(".json")
    if npz.exists() and meta_path.exists():
        z = np.load(npz, allow_pickle=False)
        frame = pd.DataFrame(z["ohlcv"], columns=OHLCV)
        frame.index = pd.to_datetime(z["ts"], unit="ns")
        info = json.loads(meta_path.read_text(encoding="utf-8"))
        info["cached"] = 1
        return frame, info
    frames: list[pd.DataFrame] = []
    rejected = 0
    max_bytes = int(cfg.get("kite_max_compressed_bytes", 256 * 1024 * 1024))
    max_raw = int(cfg.get("kite_max_decompressed_bytes", 1024 * 1024 * 1024))
    for data, _, manifest in files:
        if data.stat().st_size > max_bytes:
            rejected += 1
            continue
        compressed = data.read_bytes()
        if hashlib.sha256(compressed).hexdigest() != manifest["sha256"]:
            rejected += 1
            continue
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as handle:
                raw = handle.read(max_raw + 1)
            if len(raw) > max_raw:
                rejected += 1
                continue
            part = pd.read_csv(io.BytesIO(raw), usecols=["timestamp", *OHLCV])
            part["timestamp"] = pd.to_datetime(part.timestamp, errors="coerce", utc=True).dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
            for col in OHLCV:
                part[col] = pd.to_numeric(part[col], errors="coerce")
            part = part.dropna(subset=["timestamp", *OHLCV]).set_index("timestamp")
            bad = ((part.high < part[["open", "close"]].max(axis=1)) |
                   (part.low > part[["open", "close"]].min(axis=1)) | (part.low <= 0))
            rejected += int(bad.sum())
            frames.append(part.loc[~bad, OHLCV])
        except (OSError, ValueError, KeyError):
            rejected += 1
    frame = pd.concat(frames).sort_index() if frames else _empty()
    frame = frame[~frame.index.duplicated(keep="last")]
    frame, info = _quality(frame, symbol, cfg)
    ends = frame.groupby(frame.index.normalize()).apply(lambda x: x.index.max().strftime("%H:%M")) if len(frame) else pd.Series(dtype=str)
    early = [str(pd.Timestamp(day).date()) for day, value in ends.items() if value == "15:14"]
    early_all = [str(pd.Timestamp(day).date()) for day, value in ends.items() if value < "15:29"]
    info.update({"source": "kite", "files": len(files), "rejected": rejected, "cached": 0,
                 "days_ending_early": len(early_all), "early_end_dates": early_all,
                 "inferred_fo_dates": early, "signature": sig})
    tmp = npz.with_name(npz.stem + ".tmp.npz")
    np.savez_compressed(tmp, ts=frame.index.to_numpy(dtype="datetime64[ns]").astype("int64"),
                        ohlcv=frame[OHLCV].to_numpy(float))
    tmp.replace(npz)
    _atomic_json(meta_path, info)
    return frame, info


def _fo_symbols(cfg: Mapping[str, Any]) -> set[str] | None:
    direct = cfg.get("fo_symbols")
    if direct is not None:
        return {str(x).strip().upper() for x in direct}
    value = cfg.get("fo_stocks_path")
    if not value:
        return None
    path = _path(value, cfg)
    if not path.exists():
        return None
    if path.suffix.lower() == ".csv":
        with path.open(newline="", encoding="utf-8-sig") as handle:
            rows = list(csv.DictReader(handle))
        if not rows:
            return set()
        key = "Symbol" if "Symbol" in rows[0] else next(iter(rows[0]))
        return {str(row.get(key, "")).strip().upper() for row in rows if row.get(key)}
    return {line.strip().upper() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}


def continuous_end(symbol: str, day: date | pd.Timestamp, cfg: Mapping[str, Any], *, inferred_fo: bool = False) -> str:
    schedule = cfg.get("session_schedule") or DEFAULT_SCHEDULE
    stamp = pd.Timestamp(day).normalize()
    row = max((x for x in schedule if pd.Timestamp(x["from_date"]) <= stamp),
              key=lambda x: pd.Timestamp(x["from_date"]))
    members = _fo_symbols(cfg)
    is_fo = symbol.upper() in members if members is not None else inferred_fo
    return str(row["fo_stocks_continuous_end" if is_fo else "others_continuous_end"])


def session_controls(symbol: str, index: pd.DatetimeIndex, cfg: Mapping[str, Any], *, inferred_dates: Sequence[str] = ()) -> tuple[np.ndarray, np.ndarray]:
    inferred = {pd.Timestamp(x).normalize() for x in inferred_dates}
    buffer_minutes = int(cfg.get("session", {}).get("squareoff_buffer_minutes", 15))
    ends, square = [], []
    for ts in index:
        end = continuous_end(symbol, ts, cfg, inferred_fo=ts.normalize() in inferred)
        ends.append(end)
        minute = int(end[:2]) * 60 + int(end[3:]) - buffer_minutes
        square.append(f"{minute // 60:02d}:{minute % 60:02d}")
    return np.asarray(ends, dtype=object), np.asarray(square, dtype=object)


def short_last_entries(symbol: str, index: pd.DatetimeIndex, cfg: Mapping[str, Any], *, inferred_dates: Sequence[str] = ()) -> np.ndarray:
    inferred = {pd.Timestamp(x).normalize() for x in inferred_dates}
    buffer_minutes = int(cfg.get("session", {}).get("short_last_entry_buffer_minutes", 45))
    values = []
    for ts in index:
        end = continuous_end(symbol, ts, cfg, inferred_fo=ts.normalize() in inferred)
        minute = int(end[:2]) * 60 + int(end[3:]) - buffer_minutes
        values.append(f"{minute // 60:02d}:{minute % 60:02d}")
    return np.asarray(values, dtype=object)


def resample(minutes: pd.DataFrame, tf: int, symbol: str, cfg: Mapping[str, Any], *, inferred_dates: Sequence[str] = ()) -> pd.DataFrame:
    """Session-aware resampling; absent source minutes remain absent."""
    if minutes.empty:
        return pd.DataFrame(columns=[*OHLCV, "_continuous_end", "_squareoff"])
    ends, _ = session_controls(symbol, minutes.index, cfg, inferred_dates=inferred_dates)
    end_minutes = np.array([int(x[:2]) * 60 + int(x[3:]) for x in ends])
    mod = minutes.index.hour * 60 + minutes.index.minute
    usable = (mod >= SESSION_START) & (mod < end_minutes)
    m = minutes.loc[usable].copy()
    if m.empty:
        return pd.DataFrame(columns=[*OHLCV, "_continuous_end", "_squareoff"])
    day = m.index.normalize()
    bin_ = (m.index.hour * 60 + m.index.minute - SESSION_START) // tf
    grouped = m.groupby([day, bin_])
    bars = grouped.agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"),
                       volume=("volume", "sum"), n=("open", "size"))
    bars.index = pd.DatetimeIndex([pd.Timestamp(pd.Timestamp(d).to_pydatetime() +
                                                timedelta(minutes=SESSION_START + int(k) * tf))
                                   for d, k in bars.index])
    bar_ends, bar_square = session_controls(symbol, bars.index, cfg, inferred_dates=inferred_dates)
    end_mod = np.array([int(x[:2]) * 60 + int(x[3:]) for x in bar_ends])
    starts = bars.index.hour * 60 + bars.index.minute
    full = np.minimum(tf, end_mod - starts)
    need = np.maximum(1, np.floor(0.8 * full).astype(int))
    bars = bars[bars.n.to_numpy() >= need].drop(columns="n")
    kept_ends, sq = session_controls(symbol, bars.index, cfg, inferred_dates=inferred_dates)
    bars["_continuous_end"] = kept_ends
    bars["_squareoff"] = sq
    bars["_short_last_entry"] = short_last_entries(symbol, bars.index, cfg, inferred_dates=inferred_dates)
    return bars


def daily_from_minutes(minutes: pd.DataFrame, symbol: str | None = None, cfg: Mapping[str, Any] | None = None,
                       *, inferred_dates: Sequence[str] = ()) -> pd.DataFrame:
    if minutes.empty:
        return pd.DataFrame(columns=OHLCV)
    if symbol is not None and cfg is not None:
        bars = resample(minutes, cross_lab.SESSION_MINUTES, symbol, cfg, inferred_dates=inferred_dates)[OHLCV].copy()
        bars.index = bars.index.normalize()
        return bars
    return minutes.groupby(minutes.index.normalize()).agg(open=("open", "first"), high=("high", "max"),
        low=("low", "min"), close=("close", "last"), volume=("volume", "sum"))


def load_minutes(symbol: str, source: str, cfg: Mapping[str, Any], cache: Path) -> tuple[pd.DataFrame, dict[str, Any]]:
    if source == "kite":
        return load_minutes_kite(symbol, cfg, cache)
    roots = [_path(x, cfg) for x in cfg["data_roots"]]
    frame, info = cross_lab.load_minutes(symbol, roots, cache)
    return frame, {**info, "source": "shoonya", "days_ending_early": 0, "inferred_fo_dates": []}

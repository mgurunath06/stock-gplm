"""Live lab (M8 prototype, PAPER/TEST only): Oracle live 1m feed -> library strategies -> alerts -> web page.

Pull-only: every few seconds the PC reads the append-only ``~/gplm-live/data/<date>/bars.jsonl`` on the
``sne-cloud`` alias from the last byte offset (``tail -c``), so nothing is re-downloaded. 1-minute bars are
aggregated into 5m/15m bars; when a bar *completes*, every applicable long library strategy (default params)
is evaluated on it. A rising entry edge creates a PAPER alert that is then tracked on 1-minute bars
(stop / target from the strategy's ATR exit, time exit, end of day).

Not a LIVE decision: no strategy here is approved; probabilities/evidence are not computed. Stale feed
(heartbeat older than ``--stale-after`` seconds) suppresses new alerts; bars that arrive late are used for
state but never alerted as current (``CATCH_UP``).

Run: ``python -m stock_gplm.app.live_lab --port 8765`` then open http://127.0.0.1:8765
"""
from __future__ import annotations

import argparse
import itertools
import os
import json
import queue
import re
import subprocess
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime, time as dtime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

import warnings

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore", category=DeprecationWarning)

from . import notify as NT
from . import strategy_dsl as dsl
from .strategy_engine import EntryExitEvaluation, evaluate_entry_exit, exit_for
from .strategy_library import StrategyConfigError, StrategyLibrary
from .settings import live_settings as resolve_live_settings
from .trace import build_trace
from ..m54.backtest import LaneMarket

IST = ZoneInfo("Asia/Kolkata")
HOST = "sne-cloud"
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ClearAllForwardings=yes", HOST]
REPO = Path(__file__).resolve().parents[3]
STATIC = Path(__file__).with_name("static") / "live.html"
INDICES = {"NIFTY", "BANKNIFTY", "INDIAVIX"}  # context only: never evaluated for signals
INDEX_STORE = {"NIFTY": "IDX_NIFTY_50", "BANKNIFTY": "IDX_NIFTY_BANK", "INDIAVIX": "IDX_INDIA_VIX",
               **{f"NIFTY {s}": f"IDX_NIFTY_{s}" for s in ("IT", "AUTO", "PHARMA", "METAL", "REALTY", "FMCG", "ENERGY")}}
PREMARKET_FILE = REPO / "data" / "derived" / "premarket" / "latest.json"
BANKS = {"HDFCBANK", "ICICIBANK", "SBIN", "KOTAKBANK", "AXISBANK"}  # compared with BANK NIFTY
TFS = {"5m": 5, "15m": 15, "30m": 30, "60m": 60}
SIGNAL_TFS = {*TFS, "1d", "1w", "1mo"}
CONTRACT = "stock-gplm.live-lab.v1"
WATCHLISTS_FILE = REPO / "var" / "live-lab" / "watchlists.json"


def load_watchlists(default_symbols: list[str]) -> dict[str, list[str]]:
    try:
        raw = json.loads(WATCHLISTS_FILE.read_text(encoding="utf-8"))
        lists = raw.get("watchlists") or {}
        clean = {str(name).strip(): sorted({str(s).upper().removesuffix("-EQ") for s in syms})
                 for name, syms in lists.items() if str(name).strip() and isinstance(syms, list)}
        if clean:
            return clean
    except (OSError, ValueError, TypeError):
        pass
    return {"Default": sorted({s.upper().removesuffix("-EQ") for s in default_symbols if s not in INDICES})}


def save_watchlists(watchlists: dict[str, list[str]]) -> None:
    WATCHLISTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = WATCHLISTS_FILE.with_name(f".{WATCHLISTS_FILE.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"contract": "stock-gplm.watchlists.v1", "watchlists": watchlists}, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, WATCHLISTS_FILE)


def now_ist() -> datetime:
    return datetime.now(IST)


def signal_is_actionable(bar: str, timeframe_minutes: int, clock: datetime | None = None) -> bool:
    """A replayed signal is current until one complete strategy bar after its candle close."""
    close = NT.bar_close(str(bar), timeframe_minutes)
    current = (clock or now_ist()).replace(tzinfo=None)
    age = current - close
    return timedelta(0) <= age < timedelta(minutes=timeframe_minutes)


def premarket_outlook(payload: dict[str, Any] | None, clock: datetime, nifty_close: float | None) -> dict[str, Any]:
    """Turn a bounded provider snapshot into an explicitly qualified opening-gap outlook."""
    active = clock.weekday() < 5 and dtime(6, 0) <= clock.time() < dtime(9, 15)
    base: dict[str, Any] = {"active": active, "state": "UNAVAILABLE", "direction": "UNKNOWN",
                            "label": "Pre-market outlook unavailable", "confidence": "NONE"}
    if not active:
        return base
    if not isinstance(payload, dict) or payload.get("contract") != "stock-gplm.premarket.v1":
        return base | {"reason": "Connect an official or licensed GIFT Nifty feed"}
    source, source_kind, asof = payload.get("source"), payload.get("source_kind"), payload.get("asof")
    if (not isinstance(source, str) or not source.strip() or len(source) > 80 or
            source_kind not in {"OFFICIAL_EXCHANGE", "LICENSED_VENDOR"} or not isinstance(asof, str)):
        return base | {"reason": "Pre-market source metadata is invalid"}
    try:
        stamp = datetime.fromisoformat(asof)
        if stamp.tzinfo is None:
            raise ValueError("timezone missing")
        age_s = (clock - stamp.astimezone(IST)).total_seconds()
    except (TypeError, ValueError):
        return base | {"reason": "Pre-market timestamp is invalid"}
    common = {"source": source.strip(), "source_kind": source_kind,
              "asof": stamp.astimezone(IST).isoformat(timespec="seconds"),
              "age_s": max(0, round(age_s))}
    if age_s < -300 or stamp.astimezone(IST).date() != clock.date() or age_s > 3600:
        return base | common | {"state": "STALE", "reason": "Pre-market snapshot is not fresh"}

    def finite(value: Any) -> float | None:
        try:
            number = float(value)
            return number if np.isfinite(number) else None
        except (TypeError, ValueError):
            return None

    reference, move, basis = finite(nifty_close), None, None
    indicative = finite(payload.get("nifty_indicative_open"))
    if clock.time() >= dtime(9, 0) and indicative is not None and reference and reference > 0:
        move, basis = (indicative / reference - 1) * 100, "NSE indicative open"
    else:
        gift = payload.get("gift_nifty")
        if isinstance(gift, dict):
            move = finite(gift.get("change_pct"))
            if move is None:
                last, ref = finite(gift.get("last")), finite(gift.get("reference"))
                move = (last / ref - 1) * 100 if last is not None and ref and ref > 0 else None
            basis = "GIFT Nifty"
            common["gift_last"] = finite(gift.get("last"))
    if move is None or basis is None:
        return base | common | {"reason": "Snapshot has no usable GIFT or indicative-open value"}
    if age_s > 900:
        return base | common | {"state": "STALE", "reason": "Pre-market value is older than 15 minutes",
                                "move_pct": round(move, 2), "basis": basis}
    if move >= 0.35:
        direction, label = "GAP_UP", "Gap-up bias"
    elif move <= -0.35:
        direction, label = "GAP_DOWN", "Gap-down bias"
    elif move >= 0.15:
        direction, label = "SLIGHT_UP", "Slightly positive open"
    elif move <= -0.15:
        direction, label = "SLIGHT_DOWN", "Slightly negative open"
    else:
        direction, label = "FLAT", "Near-flat open"
    confidence = "HIGH" if age_s <= 300 and basis == "NSE indicative open" else "MEDIUM" if age_s <= 600 else "LOW"
    expected = round(reference * (1 + move / 100), 2) if reference and basis == "GIFT Nifty" else indicative
    return base | common | {"state": "READY", "direction": direction, "label": label,
                            "confidence": confidence, "move_pct": round(move, 2), "basis": basis,
                            "reference_close": reference, "expected_open": expected,
                            "disclaimer": "Directional estimate, not a prediction"}


def load_premarket(market: dict[str, Any], clock: datetime | None = None) -> dict[str, Any]:
    """Read only the small derived snapshot; raw provider files remain untouched."""
    payload = None
    try:
        if PREMARKET_FILE.exists() and PREMARKET_FILE.stat().st_size <= 64 * 1024:
            value = json.loads(PREMARKET_FILE.read_text(encoding="utf-8"))
            payload = value if isinstance(value, dict) else None
    except (OSError, ValueError):
        payload = None
    nifty = (market.get("indices") or {}).get("NIFTY") or {}
    return premarket_outlook(payload, clock or now_ist(), nifty.get("last"))


def display_daily_signals(rows: list[dict[str, Any]], day: str, clock: datetime) -> list[dict[str, Any]]:
    """Expire a pre-open daily candidate at the open without mutating its recorded scan result."""
    after_open = clock.time() >= dtime(9, 15)
    out = []
    for original in rows:
        row = original
        if (after_open and original.get("tf") == "1d" and original.get("actionable") and
                str(original.get("date") or "") < day):
            row = {**original, "actionable": False, "status": "OPEN_PASSED"}
        out.append(row)
    return out


def ssh(cmd: str, timeout: int = 40) -> bytes:
    r = subprocess.run(SSH + [cmd], capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode(errors="replace")[:200] or f"ssh exit {r.returncode}")
    return r.stdout


CTL = "~/stock-gplm-venv/bin/python ~/gplm-live/gplm_live_ctl.py"
LOGIN_URL = "https://api.shoonya.com/OAuthlogin/investor-entry-level/login?api_key=FA51711_U&route_to=FA51711"


def ctl(action: str, stdin: str | None = None) -> dict[str, Any]:
    """Run the Oracle control script; the OAuth code travels only on stdin."""
    r = subprocess.run(SSH + [f"{CTL} {action}"], input=(stdin + "\n").encode() if stdin else b"",
                       capture_output=True, timeout=60)
    try:
        return json.loads(r.stdout.decode().strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        return {"ok": False, "error": (r.stderr.decode(errors="replace") or "no response")[:200]}


OLLAMA = "http://127.0.0.1:11434/api/chat"  # local only: never a *-cloud model
EXPLAIN_MODEL = "qwen3:14b"


def explain_setup(st: dict[str, Any], prof: dict[str, Any], changes: list[dict[str, Any]], intra: dict[str, Any] | None,
                  intra_ev: list[dict[str, Any]], last: float | None) -> str:
    """Plain-English explanation of one setup by the LOCAL Ollama model. Facts only from the given numbers."""
    import urllib.request
    facts = {
        "stock": st["symbol"], "timeframe": st["tf"], "signal_bar_closed": st["closed_at"], "entry": st["entry"],
        "stop": st["stop"], "target": st["target"], "reward_to_risk": st["rr"], "valid_until": st["until"][11:],
        "status": st["state"], "last_price": last, "strategies_agreeing": f"{st['n']} of {st['applicable']}",
        "strategy_examples": st["names"][:5],
        "confidence": (lambda c: {"rating": c.get("label"), "past_signals_n": c.get("n"),
                                  "past_win_rate_pct": round(c["p"] * 100, 1) if c.get("p") is not None else None,
                                  "conservative_win_rate_lower_bound_pct": round(c["p_lo"] * 100, 1)
                                  if c.get("p_lo") is not None else None,
                                  "average_return_per_past_trade_pct": c.get("avg"),
                                  "evidence_basis": c.get("basis"),
                                  "cautious_net_per_trade_pct": c.get("cautious_pct"),
                                  "break_even_win_rate_pct": round(c["break_even"] * 100, 1)
                                  if c.get("break_even") is not None else None,
                                  "rule": c.get("rule") or "no backtest evidence: live replay only, capped at LOW"}
                       )(st.get("confidence") or {}),
        "behaviour_profile": {k: v.get("label") for k, v in (prof or {}).items()},
        "behaviour_changes": [c["text"] for c in changes][:4], "intraday_now": intra,
        "intraday_events_today": [f"{e['at']} {e['headline']}" for e in intra_ev][:5],
    }
    sys_p = ("You explain a PAPER trading setup from a research tool to a retail trader in India. Use ONLY the facts "
             "given (JSON). Never invent numbers, news or reasons. Plain English, no jargon without a short gloss. "
             "Format exactly:\nWhat it is: <1-2 sentences>\nWhy it fired: <1-2 sentences>\nHow reliable: <1-2 sentences, "
             "explain confidence = past win rate over n signals on this stock>\nMain risks: <2-3 short bullets>\n"
             "What a careful trader would watch: <1-2 sentences, using the entry/stop/target levels>\n"
             "End with: 'Research only - not advice.'")
    body = json.dumps({"model": EXPLAIN_MODEL, "stream": False, "think": False, "keep_alive": "30m",
                       "options": {"temperature": 0.2},
                       "messages": [{"role": "system", "content": sys_p},
                                    {"role": "user", "content": json.dumps(facts, default=str)}]}).encode()
    req = urllib.request.Request(OLLAMA, body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read())["message"]["content"].strip()


def confidence(trades: Sequence[float], conflict: bool) -> dict[str, Any]:
    """PRD §7 rule (opportunity.py): HIGH n>=200 & Wilson90 lower>0.55; MEDIUM n>=60 & lower>0.50; else LOW;
    one level down when signals conflict."""
    from .opportunity import wilson_lower
    n = len(trades)
    if not n:
        return {"label": "NO_EVIDENCE", "n": 0, "p": None, "p_lo": None, "avg": None}
    p = sum(1 for t in trades if t > 0) / n
    p_lo = wilson_lower(p, n, 1.6449)
    lab = "HIGH" if n >= 200 and p_lo > 0.55 else "MEDIUM" if n >= 60 and p_lo > 0.5 else "LOW"
    if conflict and lab != "LOW":
        lab = "MEDIUM" if lab == "HIGH" else "LOW"
    return {"label": lab, "n": n, "p": round(p, 3), "p_lo": round(p_lo, 3), "avg": round(float(np.mean(trades)), 3),
            "conflict": conflict}


def load_strats(roots: list[Path], strategy_home: Path) -> tuple[list[dict[str, Any]], Any]:
    """Shadow and Active library strategies supported by Live Lab, plus the single loaded inventory.

    Intraday evaluation remains on completed minute-derived bars. Daily strategies are evaluated separately
    against the local completed-day store; daily HTF expressions are allowed because Live Lab constructs a
    causal completed-month context for them.
    """
    live_roots = [root for root in roots if root.name.casefold() != "parked"]
    lib = StrategyLibrary(live_roots, strategy_home).load(record=False)
    strats = []
    for sid, s in sorted(lib.strategies.items()):
        if not (s.state in {"Shadow", "Active"} and s.enabled and not s.blocked
                and s.direction in ("long", "short") and s.entry_node is not None):
            continue
        needs = dsl.requirements(s.entry_node)
        if needs["features"]:
            continue
        strats.append(live_strategy(s, needs))
    return [s for s in strats if s["tfs"]], lib


def live_strategy(definition: Any, needs: dict[str, Any] | None = None) -> dict[str, Any]:
    """Adapt a loaded StrategyDef without creating a second strategy model."""
    defaults = definition.defaults()
    ex = definition.doc.get("exit") or {}
    tags = set(definition.doc.get("tags") or [])
    return {"id": definition.id, "name": definition.doc.get("name") or definition.id,
            "tfs": set(definition.timeframes) & SIGNAL_TFS,
            "node": dsl.substitute(definition.entry_node, defaults) if defaults else definition.entry_node,
            "definition": definition, "params": defaults,
            "state": definition.state,
            "stop_atr": ex.get("stop_atr"), "target_atr": ex.get("target_atr"),
            "max_hold": int(ex.get("max_hold_bars") or 12), "apply": definition.applies,
            "dir": definition.direction, "exit": ex,
            "needs": needs if needs is not None else dsl.requirements(definition.entry_node),
            "source": "AGENT" if "agent:e6ea14173327" in tags else "ORIGINAL",
            "evidence": definition.doc.get("evidence") or {},
            "reason": definition.doc.get("description") or definition.doc.get("name") or definition.id,
            "rule": str(definition.doc.get("entry") or "")}


def _definition_for(strategy: dict[str, Any]) -> Any:
    """Build (once) a StrategyDef for a plain live strategy dict that has none, so every live path still goes
    through the shared evaluator. Live loading always supplies the definition; this serves embedded/test dicts."""
    from .strategy_library import StrategyDef, normalize, validate
    doc = normalize({"id": strategy["id"], "name": strategy.get("name") or strategy["id"], "origin": "USER_DEFINED",
                     "direction": strategy.get("dir", "long"), "entry": dsl.unparse(strategy["node"]),
                     "exit": strategy.get("exit") or {"max_hold_bars": int(strategy.get("max_hold") or 12)},
                     "applicability": {"symbols": "*", "timeframes": sorted(strategy.get("tfs") or [])}})
    entry_node, exit_node, needs = validate(doc)
    definition = StrategyDef(doc, "", "", entry_node, exit_node, needs=needs)
    strategy["definition"] = definition
    strategy.setdefault("params", definition.defaults())
    return definition


def evaluate_strategy_frame(strategy: dict[str, Any], frame: pd.DataFrame, ctx: dsl.Context,
                            symbol: str, timeframe: str,
                            exit_defaults: Mapping[str, Any] | None = None) -> EntryExitEvaluation:
    """Run one strategy on completed candles through the research evaluator.

    This is the only live/stored entry-and-exit path.  The caller is responsible
    for supplying completed candles; Live Lab's two callers do that before this
    function is reached.
    """
    n = len(frame)
    sessions = frame["session"].astype(str).to_numpy()
    session_id = pd.factorize(sessions, sort=True)[0].astype(np.int64) + 1
    close = frame["close"].to_numpy(dtype=float)
    high = frame["high"].to_numpy(dtype=float)
    low = frame["low"].to_numpy(dtype=float)
    pc = np.r_[close[0], close[:-1]] if n else np.zeros(0, dtype=float)
    tr = np.maximum(high - low, np.maximum(np.abs(high - pc), np.abs(low - pc)))
    atr = pd.Series(tr).ewm(alpha=1 / 14, adjust=False).mean().to_numpy() if n else tr
    if "end_ns" in frame:
        end_ns = frame["end_ns"].to_numpy(dtype=np.int64)
    else:
        stamp = pd.to_datetime(frame["session"]) + pd.Timedelta(hours=15, minutes=30)
        end_ns = stamp.dt.tz_localize(IST).astype("int64").to_numpy()
    intraday = timeframe in TFS
    market = LaneMarket(
        timeframe, sessions, session_id, end_ns,
        frame["open"].to_numpy(dtype=float), high, low, close,
        frame["volume"].to_numpy(dtype=float),
        np.divide(atr, close, out=np.full(n, np.nan), where=close != 0),
        np.zeros(n, dtype=bool), np.zeros(n, dtype=bool), intraday,
        98_550.0 if intraday else 252.0,
    )
    definition = strategy.get("definition") or _definition_for(strategy)
    exit_doc = {**dict(exit_defaults or {}), **definition.doc["exit"]}
    policy = exit_for(exit_doc, symbol, timeframe, definition.id)
    return evaluate_entry_exit(definition, ctx, market, (0, n), 0.0, 0.0,
                               strategy.get("params") or definition.defaults(), exit_policy=policy, open_end=True)


def daily_frame(raw: pd.DataFrame) -> pd.DataFrame:
    """Canonical completed daily frame for causal DSL evaluation."""
    if raw is None or raw.empty:
        return pd.DataFrame()
    f = raw[["date", "open", "high", "low", "close", "volume"]].copy()
    f["session"] = pd.to_datetime(f["date"]).dt.strftime("%Y-%m-%d")
    f = f.drop_duplicates("session", keep="last").sort_values("session").reset_index(drop=True)
    end = pd.to_datetime(f["session"]) + pd.Timedelta(hours=15, minutes=30)
    f["end_ns"] = end.dt.tz_localize(IST).astype("int64")
    f["avail_ns"] = f["end_ns"]
    return f


def intraday_frame(raw: pd.DataFrame, minutes: int) -> pd.DataFrame:
    """Completed local minute candles resampled on the NSE 09:15 session boundary."""
    if raw is None or raw.empty:
        return pd.DataFrame()
    f = raw[["session", "ts", "open", "high", "low", "close", "volume"]].copy()
    f["session"] = f["session"].astype(str)
    ts = pd.to_datetime(f["ts"])
    f["bucket"] = ((ts.dt.hour * 60 + ts.dt.minute) - (9 * 60 + 15)) // minutes
    f = f[(f["bucket"] >= 0) & (f["bucket"] * minutes < 375)]
    if f.empty:
        return pd.DataFrame()
    out = f.groupby(["session", "bucket"], sort=True).agg(
        open=("open", "first"), high=("high", "max"), low=("low", "min"),
        close=("close", "last"), volume=("volume", "sum"), count=("close", "size"),
    ).reset_index()
    # A partial final bucket is not a completed strategy bar (60m has a valid final 15-minute bucket).
    expected = np.minimum(minutes, 375 - out["bucket"] * minutes)
    out = out[out["count"] >= expected].drop(columns="count").reset_index(drop=True)
    start = pd.to_datetime(out["session"]) + pd.to_timedelta(9 * 60 + 15 + out["bucket"] * minutes, unit="m")
    end = start + pd.to_timedelta(np.minimum(minutes, 375 - out["bucket"] * minutes), unit="m")
    out["end_ns"] = end.dt.tz_localize(IST).astype("int64")
    out["avail_ns"] = out["end_ns"]
    out["label"] = start.dt.strftime("%Y-%m-%d %H:%M")
    return out


def completed_month_frame(daily: pd.DataFrame) -> pd.DataFrame:
    """Monthly bars available only after their final stored month has completed.

    The last calendar month is always excluded. This is deliberately conservative and prevents a partial
    current month from leaking into daily ``htf(..., \"1mo\")`` expressions.
    """
    if daily.empty:
        return pd.DataFrame()
    f = daily.copy()
    f["month"] = pd.to_datetime(f["session"]).dt.to_period("M")
    latest = f["month"].max()
    f = f[f["month"] < latest]
    if f.empty:
        return pd.DataFrame()
    out = f.groupby("month", sort=True).agg(session=("session", "last"), open=("open", "first"),
                                              high=("high", "max"), low=("low", "min"),
                                              close=("close", "last"), volume=("volume", "sum")).reset_index(drop=True)
    end = pd.to_datetime(out["session"]) + pd.Timedelta(hours=15, minutes=30)
    out["end_ns"] = end.dt.tz_localize(IST).astype("int64")
    out["avail_ns"] = out["end_ns"]
    return out


def completed_week_frame(daily: pd.DataFrame) -> pd.DataFrame:
    """Weekly bars available after the week has completed; exclude the current partial week."""
    if daily.empty:
        return pd.DataFrame()
    f = daily.copy()
    f["week"] = pd.to_datetime(f["session"]).dt.to_period("W-FRI")
    latest = f["week"].max()
    f = f[f["week"] < latest]
    if f.empty:
        return pd.DataFrame()
    out = f.groupby("week", sort=True).agg(session=("session", "last"), open=("open", "first"),
                                             high=("high", "max"), low=("low", "min"),
                                             close=("close", "last"), volume=("volume", "sum")).reset_index(drop=True)
    end = pd.to_datetime(out["session"]) + pd.Timedelta(hours=15, minutes=30)
    out["end_ns"] = end.dt.tz_localize(IST).astype("int64")
    out["avail_ns"] = out["end_ns"]
    return out


def build_frame(bars: list[dict[str, Any]], k: int, day: str) -> pd.DataFrame:
    """1m bars {t,o,h,l,c,v} -> k-minute session buckets; bars of sessions before `day` count as complete."""
    df = pd.DataFrame(bars)
    if df.empty:
        return df
    ts = pd.to_datetime(df["t"])
    mos = ts.dt.hour * 60 + ts.dt.minute - (9 * 60 + 15)
    # Only the 09:15-15:29 continuous session builds candles; pre-open / pre-market / post-close minutes are ignored.
    in_session = (mos >= 0) & (mos < 375)
    if not bool(in_session.all()):
        df, ts, mos = df[in_session].reset_index(drop=True), ts[in_session].reset_index(drop=True), mos[in_session].reset_index(drop=True)
        if df.empty:
            return df
    df["session"] = ts.dt.strftime("%Y-%m-%d")
    df["bucket"] = mos // k
    g = df.groupby(["session", "bucket"], sort=True)
    f = g.agg(open=("o", "first"), high=("h", "max"), low=("l", "min"), close=("c", "last"),
              volume=("v", "sum"), n=("o", "size"), last_t=("t", "last")).reset_index()
    f["minute_of_session"] = (f["bucket"] + 1) * k
    end = pd.to_datetime(f["session"]) + pd.to_timedelta(9 * 60 + 15 + f["minute_of_session"], unit="m")
    f["end_ns"] = end.dt.tz_localize(IST).astype("int64")
    f["label"] = (end - pd.Timedelta(minutes=k)).dt.strftime("%Y-%m-%d %H:%M")
    # a bucket is complete when its last minute is present (or the session is finished)
    last_min = pd.to_datetime(f["last_t"])
    close_t = pd.to_datetime(f["session"]) + pd.Timedelta(minutes=15 * 60 + 30)
    bucket_last = end.where(end <= close_t, close_t) - pd.Timedelta(minutes=1)  # last bucket ends 15:29
    f["complete"] = (last_min >= bucket_last) | (f["session"] < day)
    return f



def group_rows(alerts: list[dict[str, Any]], setups: dict[str, dict[str, Any]],
           bear: dict[str, dict[str, int]] | None) -> list[dict[str, Any]]:
    """One row per symbol x timeframe x signal bar; bear=None for earlier days (no live bearish state)."""
    bear = bear if bear is not None else defaultdict(dict)
    self_setups = setups
    g: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for a in alerts:
        g[a["group"]].append(a)
    out = []
    for key, xs in g.items():
        a0 = xs[0]
        med = lambda k: round(float(np.median([x[k] for x in xs if x[k] is not None])), 2) \
            if any(x[k] is not None for x in xs) else None  # noqa: E731
        st = defaultdict(int)
        for x in xs:
            st[x["state"]] += 1
        out.append({"key": key, "symbol": a0["symbol"], "tf": a0["tf"], "bar": a0["bar"], "created": a0["created"],
                    "catch_up": a0.get("catch_up", False), "n": len(xs), "entry": a0["entry"],
                    "stop": med("stop"), "target": med("target"), "last": max(xs, key=lambda x: x["created"])["last"],
                    "pnl_pct": med("pnl_pct"), "mfe_pct": max(x["mfe_pct"] for x in xs),
                    "mae_pct": min(x["mae_pct"] for x in xs), "states": dict(st),
                    # bearish strategies firing NOW on this stock (any timeframe) while longs are open
                    "setup_state": (self_setups.get(key) or {}).get("state", "OPEN"),
                    "setup_exit": {k: (self_setups.get(key) or {}).get(k) for k in ("exit_at", "exit_px", "exit_pct",
                                                                                     "until")},
                    "confidence": (self_setups.get(key) or {}).get("confidence") or {},
                    "bear_now": bear[a0["symbol"]].get(a0["tf"], 0),
                    "conflict": bool(st.get("OPEN")) and bear[a0["symbol"]].get(a0["tf"], 0) > 0,
                    "items": [{k: x.get(k) for k in ("strategy", "name", "strategy_state", "stop", "target", "state",
                                                   "closed", "pnl_pct", "exit")} for x in xs]})
    out.sort(key=lambda r: (r["bar"], r["n"]), reverse=True)
    per: dict[str, int] = defaultdict(int)
    keep = []
    for r in out:  # cap per timeframe so slower timeframes are never crowded out by 5m rows
        per[r["tf"]] += 1
        if per[r["tf"]] <= 150:
            keep.append(r)
    return keep


class Lab:
    def __init__(self, day: str, out: Path, stale_after: int, roots: list[Path],
                 signal_symbols: list[str] | None = None, *, strategy_home: Path | None = None,
                 live: Mapping[str, Any] | None = None):
        self.day, self.out, self.stale_after = day, out, stale_after
        self.live = resolve_live_settings(live)
        self.remote = f"~/gplm-live/data/{day}"
        self.lock = threading.RLock()
        self.min1: dict[str, list[dict[str, Any]]] = defaultdict(list)  # symbol -> 1m bars (history + today)
        self.prev_close: dict[str, float] = {}
        self.offset = 0
        self.heartbeat: dict[str, Any] = {}
        self.feed = {"state": "CONNECTING", "error": None, "last_pull": None, "lag_s": None}
        self.alerts: list[dict[str, Any]] = []
        self.past_groups: list[dict[str, Any]] = []  # earlier days, read-only (load_past)
        self.signals: dict[str, dict[str, int]] = defaultdict(dict)  # symbol -> tf -> strategies firing now
        self.last_eval: dict[str, str] = {}
        self.evaluated_until: dict[tuple[str, str], str] = {}
        self.subs: list[queue.Queue] = []
        self.oracle: dict[str, Any] = {}
        self.history_loaded = False
        self.state_loaded = False
        self.behaviour: dict[str, Any] = {}
        self.inbox: queue.Queue = queue.Queue()
        self.notes: list[dict[str, Any]] = []        # decision-oriented notifications (notify.py)
        self.setups: dict[str, dict[str, Any]] = {}  # symbol|tf|bar -> tracked setup
        self.intraday: dict[str, Any] = {}
        self.intraday_events: list[dict[str, Any]] = []
        self.intraday_mkt30: float | None = None
        self.explained: dict[str, str] = {}  # setup key -> local-LLM explanation (cached)
        self.watchlists = load_watchlists(signal_symbols or [])
        self.signal_symbols = sorted({s for symbols in self.watchlists.values() for s in symbols})
        self.strategy_history: dict[str, Any] = {
            "state": "WAITING", "required_sessions": self.live["minute_history_sessions"], "ready": 0,
            "total": len(self.signal_symbols), "minimum_sessions": 0,
            "source": "PC_STORED_MINUTE+LIVE_ORACLE", "updated": None,
        }
        self.watchlist_live_pending = False
        self.screen_cancels: dict[str, threading.Event] = {}
        self.ingest_lock = threading.Lock()
        self.screen_local: dict[str, tuple[pd.DataFrame, pd.DataFrame]] = {}
        self.live_archive = None
        self.live_archive_error: str | None = None
        self.daily_signals: list[dict[str, Any]] = []
        self.daily_computed: str | None = None
        self.daily_error: str | None = None
        self.local: dict[str, tuple[pd.DataFrame, pd.DataFrame]] = {}
        self.local_benchmarks: dict[str, pd.DataFrame] = {}
        self.stored_indices: dict[str, dict[str, Any]] = {}
        self.data_load: dict[str, Any] = {
            "state": "WAITING", "phase": "STARTING", "done": 0,
            "total": len(self.signal_symbols), "available": 0,
            "current": None, "started": None, "elapsed_s": 0,
        }
        self.resume_t: dict[str, str] = {}   # warm restart: last bar per symbol already processed
        self.done_t: dict[str, str] = {}
        self._saved = 0.0
        self.recompute = threading.Event()
        self.evidence = None  # evidence.Evidence (backtest rule C), set by main()
        self.link: dict[str, Any] = {}
        self.out.mkdir(parents=True, exist_ok=True)
        self.events_path = out / "events.jsonl"
        self.notified_path = out / "notified.json"
        self.notified_signal_keys = self._load_notified_signal_keys()
        if self.events_path.exists():  # a restart rebuilds alerts by replay; keep the old log, never append twice
            self.events_path.rename(out / f"events-{now_ist():%H%M%S}.jsonl")
        live_roots = [root for root in roots if root.name.casefold() != "parked"]
        # main() always passes the real home; without one (tests, embedding) no strategy reads as Shadow/Active.
        self.strategy_roots = live_roots
        self.strategy_home = strategy_home or (out / "_no-strategy-home")
        self.strategy_library = StrategyLibrary(live_roots, self.strategy_home)
        self.pending_strategy_effective: dict[str, str] = {}
        self.strats, inventory = load_strats(live_roots, self.strategy_home)
        self.strategy_deployment: dict[str, Any] = {
            "defined_expanded": len(inventory.strategies),
            "deployed": len(self.strats),
            "blocked_missing_data_or_engine": sum(bool(s.blocked) for s in inventory.strategies.values()),
            "roots": [str(p) for p in live_roots],
        }
        self.strategy_errors: dict[str, dict[str, Any]] = {}
        self.algorithm_notified: set[str] = set()
        # Short strategies also create alerts; this state remains the conflict context for long setups.
        self.bear: dict[str, dict[str, int]] = defaultdict(dict)          # symbol -> tf -> firing now
        self.bear_events: list[dict[str, Any]] = []                        # rising edges today

    def _load_notified_signal_keys(self) -> set[str]:
        try:
            payload = json.loads(self.notified_path.read_text(encoding="utf-8"))
            if payload.get("day") == self.day:
                return {str(key) for key in payload.get("keys", [])}
        except (OSError, TypeError, ValueError):
            pass
        return set()

    def _persist_notified_signal_keys(self) -> None:
        path = getattr(self, "notified_path", None)
        if path is None:
            return
        payload = {"contract": "stock-gplm.live-notified.v1", "day": self.day,
                   "keys": sorted(self.notified_signal_keys)}
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    def reload_strategies_for_bar(self, bar: str) -> bool:
        """Apply persisted lifecycle changes only when their first eligible candle is evaluated."""
        pending = getattr(self, "pending_strategy_effective", {})
        due = {sid for sid, effective in pending.items() if _bar_key(bar) >= _bar_key(effective)}
        if not due:
            return False
        self.strats, inventory = load_strats(self.strategy_roots, self.strategy_home)
        for sid in due:
            pending.pop(sid, None)
        self.strategy_deployment.update(
            defined_expanded=len(inventory.strategies),
            deployed=len(self.strats),
            blocked_missing_data_or_engine=sum(bool(s.blocked) for s in inventory.strategies.values()),
        )
        return True

    def update_watchlists(self, action: str, name: str, symbol: str = "", new_name: str = "") -> dict[str, Any]:
        name, new_name = name.strip(), new_name.strip()
        symbol = symbol.strip().upper().removesuffix("-EQ")
        if action == "create":
            if not name or len(name) > 40 or name in self.watchlists:
                raise ValueError("watchlist name is empty, too long, or already exists")
            self.watchlists[name] = []
        elif action == "rename":
            if name not in self.watchlists or not new_name or len(new_name) > 40 or new_name in self.watchlists:
                raise ValueError("invalid old or new watchlist name")
            self.watchlists[new_name] = self.watchlists.pop(name)
        elif action == "delete":
            if name not in self.watchlists or len(self.watchlists) <= 1:
                raise ValueError("cannot delete this watchlist")
            del self.watchlists[name]
        elif action in ("add", "remove"):
            if name not in self.watchlists:
                raise ValueError("watchlist not found")
            if not re.fullmatch(r"[A-Z0-9&_.-]{1,40}", symbol):
                raise ValueError("invalid NSE symbol")
            if action == "add" and symbol not in self.watchlists[name]:
                self.watchlists[name].append(symbol)
                self.watchlists[name].sort()
            if action == "remove":
                self.watchlists[name] = [s for s in self.watchlists[name] if s != symbol]
        else:
            raise ValueError("unknown watchlist action")
        save_watchlists(self.watchlists)
        self.signal_symbols = sorted({s for symbols in self.watchlists.values() for s in symbols})
        self.watchlist_live_pending = True
        sync = self.link.get("sync")
        if sync is not None:
            sync.symbols = [f"{s}-EQ" for s in self.signal_symbols]
        self.local_stale = True
        self.recompute.set()
        self.publish({"type": "tick"})
        return {"ok": True, "watchlists": self.watchlists, "signal_symbols": len(self.signal_symbols)}

    def sync_oracle_watchlist(self) -> None:
        """Publish the named-list union before starting Oracle's collector (fixed path, bounded stdin)."""
        symbols = [*sorted(INDICES), *self.signal_symbols]
        lines = ["# Managed by StockGLPM Live Lab; union of all named watchlists."]
        lines += [" ".join(symbols[i:i + 12]) for i in range(0, len(symbols), 12)]
        payload = ("\n".join(lines) + "\n").encode()
        if len(payload) > 64 * 1024:
            raise RuntimeError("watchlist is too large to publish")
        command = ("umask 077; cat > ~/gplm-live/watchlist.txt.live-lab.tmp && "
                   "mv ~/gplm-live/watchlist.txt.live-lab.tmp ~/gplm-live/watchlist.txt")
        result = subprocess.run(SSH + [command], input=payload, capture_output=True, timeout=30)
        if result.returncode:
            raise RuntimeError(result.stderr.decode(errors="replace")[:160] or "Oracle watchlist sync failed")
        self.watchlist_live_pending = False

    # ------------------------------------------------------------------ feed
    def load_history(self) -> None:
        raw = ssh(f"cat {self.remote}/history.jsonl {self.remote}/history-extra.jsonl 2>/dev/null || true", timeout=120)
        for line in raw.decode().splitlines():
            r = json.loads(line)
            self.min1[r["s"]].append(r)
        for s, bars in self.min1.items():
            bars.sort(key=lambda b: b["t"])
            if bars:
                self.prev_close[s] = bars[-1]["c"]

    def seed_strategy_history(self, symbols: list[str] | None = None, keep_sessions: int | None = None) -> None:
        """Join PC history to today's Oracle stream for rolling intraday rules."""
        required = int(self.strategy_history["required_sessions"])
        keep_sessions = int(keep_sessions or self.live["minute_history_sessions"])
        keep_sessions = max(required, keep_sessions)
        wanted = symbols or self.signal_symbols
        seeded: list[str] = []
        with self.lock:
            for sym in wanted:
                pair = self.local.get(sym)
                if not pair or pair[1] is None or pair[1].empty:
                    continue
                existing = self.min1.get(sym, [])
                prior_sessions = {b["t"][:10] for b in existing if b["t"][:10] < self.day}
                if len(prior_sessions) >= required:
                    continue
                minute = pair[1]
                hist = minute[minute["session"].astype(str) < self.day].copy()
                sessions = sorted(hist["session"].astype(str).unique())[-keep_sessions:]
                if len(sessions) < required:
                    continue
                hist = hist[hist["session"].astype(str).isin(sessions)]
                copied = [{"s": sym, "t": row.ts.strftime("%Y-%m-%dT%H:%M"),
                           "o": float(row.open), "h": float(row.high), "l": float(row.low),
                           "c": float(row.close), "v": float(row.volume)}
                          for row in hist.itertuples(index=False)]
                live = [b for b in existing if b["t"][:10] >= self.day]
                merged = {b["t"]: b for b in copied}
                merged.update({b["t"]: b for b in live})
                self.min1[sym] = sorted(merged.values(), key=lambda b: b["t"])
                self.prev_close[sym] = copied[-1]["c"]
                seeded.append(sym)

            counts = {sym: len({b["t"][:10] for b in self.min1.get(sym, []) if b["t"][:10] < self.day})
                      for sym in self.signal_symbols}
            ready = sum(n >= required for n in counts.values())
            self.strategy_history.update(
                state="READY" if ready == len(self.signal_symbols) else "LOADING",
                ready=ready, total=len(self.signal_symbols),
                minimum_sessions=min(counts.values(), default=0),
                updated=now_ist().strftime("%H:%M:%S"),
            )
            for sym in seeded:
                for tf, k in TFS.items():
                    frame = self.frame(sym, k)
                    complete = frame[frame["complete"]]
                    if len(complete) >= 2:
                        self.evaluated_until[(sym, tf)] = complete["label"].iloc[-2]
                self.evaluate(sym, catch_up=True)
        if seeded:
            print(f"strategy baseline: seeded {len(seeded)} symbol(s) from PC history; "
                  f"{self.strategy_history['ready']}/{self.strategy_history['total']} ready")
            self.publish({"type": "tick"})

    def pull(self) -> list[dict[str, Any]]:
        cmd = (f"cat {self.remote}/heartbeat.json 2>/dev/null; echo; echo '@@BARS@@'; "
               f"tail -c +{self.offset + 1} {self.remote}/bars.jsonl 2>/dev/null || true")
        raw = ssh(cmd).decode()
        hb_txt, _, bars_txt = raw.partition("@@BARS@@\n")
        try:
            self.heartbeat = json.loads(hb_txt.strip() or "{}")
        except json.JSONDecodeError:
            pass
        complete = bars_txt.rpartition("\n")[0] + "\n" if "\n" in bars_txt else ""
        self.offset += len(complete.encode())
        return [json.loads(x) for x in complete.splitlines() if x.strip()]

    def feed_state(self) -> str:
        hb = self.heartbeat
        n = now_ist()
        if not hb:
            return "NO_HEARTBEAT"
        st = hb.get("state", "?")
        if st != "RUNNING":
            return st
        upd = datetime.fromisoformat(hb["updated"])
        self.feed["lag_s"] = round((n - upd).total_seconds())
        return "STALE" if self.feed["lag_s"] > self.stale_after else "LIVE"

    # ------------------------------------------------------------------ bars
    def frame(self, sym: str, k: int) -> pd.DataFrame:
        return build_frame(self.min1[sym], k, self.day)

    @staticmethod
    def _local_symbol(symbol: str) -> str:
        canonical = symbol.upper().removesuffix("-EQ")
        reverse = {store: name for name, store in INDEX_STORE.items()}
        return reverse.get(canonical, canonical)

    def _stored_frame(self, symbol: str, tf: str, live: bool = False) -> pd.DataFrame:
        local_symbol = self._local_symbol(symbol)
        if live and tf in TFS and local_symbol in self.min1:
            frame = self.frame(local_symbol, TFS[tf])
            return frame[frame["complete"]].reset_index(drop=True) if not frame.empty else frame
        canonical = symbol.upper()
        if canonical.startswith("IDX_"):
            canonical = canonical.removesuffix("-EQ")
            daily = self.local_benchmarks.get(canonical)
            pair = (daily, pd.DataFrame()) if daily is not None else None
        else:
            key = local_symbol.removesuffix("-EQ")
            pair = self.local.get(key) or self.screen_local.get(key)
        if not pair:
            return pd.DataFrame()
        daily, minute = pair
        base = daily_frame(daily)
        if tf == "1d":
            return base
        if tf == "1w":
            return completed_week_frame(base)
        if tf == "1mo":
            return completed_month_frame(base)
        return intraday_frame(minute, TFS[tf]) if tf in TFS else pd.DataFrame()

    def strategy_context(self, symbol: str, tf: str, frame: pd.DataFrame, live: bool = False) -> dsl.Context:
        def context_for(other: str, wanted: str, use_live: bool) -> dsl.Context | None:
            other_frame = self._stored_frame(other, wanted, use_live)
            if other_frame.empty:
                return None
            return self.strategy_context(other, wanted, other_frame, use_live)

        return dsl.Context.from_frame(
            frame, tf, tf in TFS,
            benchmark_loader=lambda benchmark, wanted: context_for(benchmark, wanted, live),
            htf_loader=lambda wanted: context_for(symbol, wanted, live),
        )

    def record_strategy_error(self, strategy: dict[str, Any], sym: str, tf: str, exc: Exception) -> None:
        key = f"{strategy['id']}|{tf}"
        row = self.strategy_errors.setdefault(key, {"strategy": strategy["id"], "tf": tf, "count": 0})
        row.update(count=row["count"] + 1, symbol=sym, error=str(exc)[:180], at=now_ist().strftime("%H:%M:%S"))

    def evaluate(self, sym: str, catch_up: bool, t: str | None = None) -> None:
        if sym in INDICES:
            return
        mos = None
        if t:  # only rebuild a timeframe when this minute closes one of its bars
            hh, mm = int(t[11:13]), int(t[14:16])
            mos = hh * 60 + mm - (9 * 60 + 15) + 1
        for tf, k in TFS.items():
            if mos is not None and (sym, tf) in self.evaluated_until and mos % k and mos != 375:
                continue
            f = self.frame(sym, k)
            if f.empty:
                continue
            f = f[f["complete"]].reset_index(drop=True)
            if len(f) < 30:
                continue
            last = f["label"].iloc[-1]
            if self.evaluated_until.get((sym, tf)) == last:
                continue
            self.reload_strategies_for_bar(str(last))
            first_time = (sym, tf) not in self.evaluated_until
            self.evaluated_until[(sym, tf)] = last
            signal_catch_up = catch_up and not signal_is_actionable(str(last), k)
            ctx = self.strategy_context(sym, tf, f, live=True)
            close = float(f["close"].iloc[-1])
            firing = bearish = applicable = 0
            added: list[dict[str, Any]] = []
            masks: dict[str, tuple[np.ndarray, dict[str, Any], EntryExitEvaluation]] = {}
            bear_rising = 0
            bear_states: set[str] = set()
            for s in self.strats:
                if tf not in s["tfs"] or not s["apply"](sym, tf):
                    continue
                applicable += s["dir"] == "long"
                try:
                    live_cfg = resolve_live_settings(getattr(self, "live", None))
                    short_defaults = ({"entry_cutoff": live_cfg["short_entry_cutoff"],
                                       "square_off": live_cfg["square_off"]}
                                      if s["dir"] == "short" else None)
                    evaluated = evaluate_strategy_frame(s, f, ctx, sym, tf, short_defaults)
                    m = evaluated.signals
                except Exception as exc:
                    self.record_strategy_error(s, sym, tf, exc)
                    continue
                current = bool(len(m) >= 2 and m[-1])
                rising = current and not (m[-2] or first_time or f["session"].iloc[-1] != self.day)
                if s["dir"] == "short":
                    bearish += int(current)
                    if rising:
                        decision_trace = build_trace(s["definition"], ctx, len(f) - 1, str(last))
                        bear_rising += 1
                        bear_states.add(s.get("state", "Active"))
                        self.bear_events.append({"symbol": sym, "tf": tf, "bar": last, "strategy": s["id"],
                                                 "name": s["name"], "close": round(close, 2),
                                                 "catch_up": signal_catch_up,
                                                 "strategy_state": s.get("state", "Active"),
                                                 "created": now_ist().strftime("%H:%M:%S"),
                                                 "trace": decision_trace})
                        self.log("BEARISH", self.bear_events[-1])
                else:
                    firing += int(current)
                masks[s["id"]] = (m, s, evaluated)
                if first_time:
                    continue
                for trade in evaluated.trades:
                    signal_i = int(trade["signal_t"])
                    if signal_i < 1 or not (m[signal_i] and not m[signal_i - 1]):
                        continue
                    bar_label = str(f["label"].iloc[signal_i])
                    short_cutoff = str((s.get("exit") or {}).get(
                        "entry_cutoff", live_cfg["short_entry_cutoff"]))
                    short_square_off = str((s.get("exit") or {}).get(
                        "square_off", live_cfg["square_off"]))
                    if (s["dir"] == "short" and
                            NT.bar_close(bar_label, k).strftime("%H:%M") > short_cutoff):
                        continue
                    alert_id = f"{sym}|{tf}|{s['id']}|{bar_label}"
                    alert = next((row for row in self.alerts if row.get("id") == alert_id), None)
                    reason = str(trade["exit_reason"])
                    stop = trade.get("stop")
                    target = trade.get("target")
                    pending = reason == "PENDING_ENTRY"
                    entry = trade.get("entry_price")
                    reference_entry = float(trade.get("reference_entry", f["close"].iloc[signal_i]))
                    if alert is None:
                        decision_trace = build_trace(s["definition"], ctx, signal_i, bar_label)
                        self.add_alert({"symbol": sym, "tf": tf, "strategy": s["id"], "name": s["name"],
                                        "strategy_state": s.get("state", "Active"),
                                        "bar": bar_label, "entry": round(float(entry), 2) if entry is not None else None,
                                        "reference_entry": round(reference_entry, 2),
                                        "stop": round(stop, 2) if stop is not None else None,
                                        "target": round(target, 2) if target is not None else None,
                                        "max_hold_min": s["max_hold"] * k, "atr": None,
                                        "state": "PENDING_ENTRY" if pending else "OPEN",
                                        "levels_reference": pending,
                                        "direction": s["dir"], "catch_up": signal_catch_up,
                                        "entry_cutoff": short_cutoff if s["dir"] == "short" else None,
                                        "square_off": short_square_off if s["dir"] == "short" else None,
                                        "mode": "PAPER/TEST", "trace": decision_trace})
                        alert = self.alerts[-1]
                        if not pending:
                            added.append(alert)
                    elif not pending and alert["state"] == "PENDING_ENTRY":
                        alert.update(entry=round(float(entry), 2), stop=round(stop, 2) if stop is not None else None,
                                     target=round(target, 2) if target is not None else None, state="OPEN",
                                     levels_reference=False)
                        added.append(alert)
                        self.log("ENTRY", alert)
                    if not pending and entry is not None:
                        alert.update(last=round(float(trade["exit_price"]), 2),
                                     pnl_pct=round(float(trade["gross_return"]) * 100, 2),
                                     mfe_pct=round(float(trade["mfe"]) * 100, 2),
                                     mae_pct=round(float(trade["mae"]) * 100, 2))
                    if reason not in {"OPEN_END", "PENDING_ENTRY"} and alert["state"] == "OPEN":
                        exit_px = float(trade["exit_price"])
                        state = ("STOP_HIT" if reason.startswith("STOP") else
                                 "TARGET_HIT" if reason.startswith("TARGET") else
                                 "TIME_EXIT" if reason == "TIME" else
                                 "EOD_EXIT" if reason == "SESSION_CLOSE" else reason)
                        alert.update(state=state, exit_reason=reason, exit=exit_px,
                                     closed=str(f["label"].iloc[int(trade["exit_index"])])[11:16],
                                     last=exit_px,
                                     pnl_pct=round(float(trade["gross_return"]) * 100, 2),
                                     mfe_pct=round(float(trade["mfe"]) * 100, 2),
                                     mae_pct=round(float(trade["mae"]) * 100, 2))
                        self.log("EXIT", alert)
            self.signals[sym][tf] = firing
            self.bear[sym][tf] = bearish
            ts = now_ist().strftime("%H:%M:%S")
            active_added = [alert for alert in added if alert.get("strategy_state") == "Active"]
            if active_added:
                prof = ((self.behaviour.get("profiles") or {}).get(sym) or {}).get("W") or {}
                chg = next((c for c in self.behaviour.get("changes", []) if c["symbol"] == sym
                            and c["status"] == "CONFIRMED"), None)
                ctx = {"week": prof.get("label"), "change": f"{chg['phrase']} since {chg['since']}" if chg else None,
                       "bear": bearish}
                trades: list[float] = []
                for a_ in active_added:
                    _, _, evaluated = masks[a_["strategy"]]
                    trades += [float(trade["net_return"]) * 100 for trade in evaluated.trades
                               if trade["exit_reason"] not in {"OPEN_END", "PENDING_ENTRY"}]
                live = confidence(trades, conflict=bearish > 0)
                live["sessions"] = int(f["session"].nunique())
                rrs = [sd_["target_atr"] / sd_["stop_atr"] for a_ in active_added
                       if (sd_ := (masks.get(a_["strategy"]) or (None, None, None))[1]) and sd_.get("stop_atr")
                       and sd_.get("target_atr")]
                ev = self.evidence.lookup([a_["strategy"] for a_ in active_added], sym, tf,
                                          min(rrs) if rrs else None, bearish > 0) if self.evidence else None
                if ev:
                    conf = ev | {"live": {k: live.get(k) for k in ("label", "n", "p", "avg", "sessions")}}
                else:  # no backtest for these strategies x tf: live replay is informational, capped at LOW
                    conf = live | {"basis": "LIVE_REPLAY_ONLY",
                                   "label": "NO_EVIDENCE" if live["label"] == "NO_EVIDENCE" else "LOW"}
                ctx["confidence"] = conf
                long_added = [alert for alert in active_added if alert.get("direction", "long") == "long"]
                short_added = [alert for alert in active_added if alert.get("direction") == "short"]
                if long_added:
                    st, n = NT.setup(sym, tf, k, last, long_added, applicable, close, ctx,
                                     signal_catch_up, ts)
                    st["strategy_states"] = ["Active"]
                    n.setdefault("data", {})["strategy_states"] = ["Active"]
                    self.setups[st["key"]] = st
                    self.add_note(n)
                if short_added:
                    entry = float(short_added[0]["entry"])
                    stops = [float(a["stop"]) for a in short_added if a.get("stop") is not None]
                    targets = [float(a["target"]) for a in short_added if a.get("target") is not None]
                    key = f"short|{sym}|{tf}|{last}"
                    note = NT.note(
                        "SETUP", sym, f"{sym} · SELL setup ({tf}) · {len(short_added)} Active",
                        f"Entry {entry:.2f} · stop {np.median(stops):.2f} · target {np.median(targets):.2f}",
                        f"Paper short only before {short_added[0]['entry_cutoff']}; square off by "
                        f"{short_added[0]['square_off']}.", "normal", key,
                        {"n": len(short_added), "tf": tf, "entry": entry,
                         "stop": float(np.median(stops)) if stops else None,
                         "target": float(np.median(targets)) if targets else None,
                         "direction": "short", "catch_up": signal_catch_up,
                         "strategy_states": ["Active"]}, ts)
                    self.add_note(note)
            if bear_rising and "Active" in bear_states:
                for st in self.setups.values():
                    if st["symbol"] == sym and st["tf"] == tf and st["state"] == "OPEN" and not st["conflict_noted"]:
                        st["conflict_noted"] = True
                        self.add_note(NT.conflict(st, bearish, close, ts) | {"data": {
                            "setup": st["key"], "tf": tf, "n": st["n"], "bear": bearish,
                            "catch_up": signal_catch_up,
                            "strategy_states": st.get("strategy_states", ["Active"])}})
            self.last_eval[sym] = now_ist().strftime("%H:%M:%S")

    def add_alert(self, a: dict[str, Any]) -> None:
        a["id"] = f"{a['symbol']}|{a['tf']}|{a['strategy']}|{a['bar']}"
        a["group"] = f"{a['symbol']}|{a['tf']}|{a['bar']}"
        # Tracking starts after the signal bar; a pending alert has only a signal-close reference entry.
        a["after"] = (datetime.fromisoformat(a["bar"].replace(" ", "T")) + timedelta(minutes=TFS[a["tf"]])
                      ).strftime("%Y-%m-%dT%H:%M")
        a["created"] = now_ist().strftime("%H:%M:%S")
        a.update(last=a["entry"] if a["entry"] is not None else a.get("reference_entry"),
                 pnl_pct=0.0, mfe_pct=0.0, mae_pct=0.0, closed=None, exit=None)
        self.alerts.append(a)
        self.log("ALERT", a)

    def advance(self, bar: dict[str, Any]) -> None:
        sym = bar["s"]
        # Strategy alerts are reconciled from completed strategy candles by
        # evaluate(); raw one-minute bars must not run a second exit model.
        # setup-level outcome on the setup's own (median) levels: one notification per setup
        for st in self.setups.values():
            if st["symbol"] != sym or st["state"] != "OPEN":
                continue
            after = (datetime.fromisoformat(st["bar"].replace(" ", "T")) + timedelta(minutes=TFS[st["tf"]])
                     ).strftime("%Y-%m-%dT%H:%M")
            if bar["t"] < after:
                continue
            why, px = None, None
            if st["stop"] and bar["l"] <= st["stop"]:
                why, px = "STOP", st["stop"]
            elif st["target"] and bar["h"] >= st["target"]:
                why, px = "TARGET", st["target"]
            elif bar["t"] >= st["until"]:
                why, px = ("EOD" if bar["t"].endswith("15:29") else "EXPIRED"), bar["c"]
            if why:
                st.update(state=why, exit_at=bar["t"][11:16], exit_px=px,
                          exit_pct=round((px / st["entry"] - 1) * 100, 2))
                old = bar["t"] < (now_ist() - timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M")
                n = NT.outcome(st, why, px, bar["t"][11:16], now_ist().strftime("%H:%M:%S"))
                n["data"]["catch_up"] = old or st["catch_up"]
                n["data"]["strategy_states"] = st.get("strategy_states", ["Active"])
                self.add_note(n)

    def add_note(self, n: dict[str, Any]) -> None:
        # This is the single notification/publish choke point. Shadow evaluation is visible in recorded
        # signals and traces, but a note sourced only from Shadow strategies must never reach a device.
        strategy_states = set((n.get("data") or {}).get("strategy_states") or [])
        if strategy_states and "Active" not in strategy_states:
            return
        data = n.get("data") or {}
        if n.get("kind") == "SETUP" and not data.get("catch_up"):
            notified = getattr(self, "notified_signal_keys", set())
            self.notified_signal_keys = notified
            key = str(n.get("key") or "")
            if key in notified:
                return
            notified.add(key)
            self._persist_notified_signal_keys()
        n["ts"] = n.get("ts") or now_ist().strftime("%H:%M:%S")
        self.notes.append(n)
        del self.notes[:-400]
        # S19: phone push through the ntfy relay on Oracle. main() attaches the notifier; tests and embedded labs
        # have none. Catch-up notes (replayed after a restart) never push; the notifier repeats the Shadow guard.
        notifier = getattr(self, "ntfy", None)
        if notifier is not None and not data.get("catch_up"):
            notifier.publish(n)
        self.log("NOTE", {k: n[k] for k in ("kind", "symbol", "title", "body", "action", "key")},
                 publish=not (n.get("data") or {}).get("owner_only"))  # owner-only notes never stream to viewers

    def log(self, kind: str, a: dict[str, Any], publish: bool = True) -> None:
        with self.events_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now_ist().isoformat(timespec="seconds"), "kind": kind, **a}) + "\n")
        if publish:
            self.publish({"type": kind, "alert": a})

    # ------------------------------------------------------------------ state + push
    def _busy_snapshot(self) -> dict[str, Any]:
        """Small non-blocking state while a long baseline calculation owns the main lock."""
        return {
            "contract": CONTRACT, "day": self.day, "now": now_ist().strftime("%H:%M:%S"),
            "feed": dict(self.feed), "oracle": dict(self.oracle), "login_url": LOGIN_URL,
            "link": {k: getattr(v, "state", v) for k, v in self.link.items()}, "learning": {},
            "heartbeat": dict(self.heartbeat), "strategies": len(self.strats),
            "strategy_deployment": dict(self.strategy_deployment), "shown_session": None,
            "symbols": [], "groups": [], "daily_signals": list(self.daily_signals),
            "daily_computed": self.daily_computed, "daily_error": self.daily_error,
            "watchlists": dict(self.watchlists), "data_load": dict(self.data_load),
            "strategy_history": dict(self.strategy_history),
            "live_archive": {"enabled": self.live_archive is not None, "error": self.live_archive_error},
            "watchlist_live_pending": self.watchlist_live_pending,
            "signal_symbols": len(self.signal_symbols), "bear_events": [],
            "timeframes": list(TFS), "counts": {}, "notes": self.notes[-20:],
            "intraday": {}, "intraday_events": [], "intraday_mkt30": self.intraday_mkt30,
            "market": {"indices": {}, "breadth": {}},
            "premarket": {"active": False, "state": "UNAVAILABLE"},
            "busy": True,
        }

    def snapshot(self) -> dict[str, Any]:
        if not self.lock.acquire(timeout=0.25):
            return self._busy_snapshot()
        try:
            clock = now_ist()
            mk = self.market()
            premarket = load_premarket(mk, clock)
            # The algorithm worker retains its complete evidence set, but the page renders at most 300 rows.
            # Bounding the wire payload prevents startup from growing to tens of MB as each stock completes.
            daily_rows_all = display_daily_signals(self.daily_signals, self.day, clock)
            daily_rows = daily_rows_all[:300]
            syms, shown = [], None
            universe = set(self.min1) | set(getattr(self, "local", {}))
            current_daily = defaultdict(int)
            for row in daily_rows:
                if row.get("actionable") and row["side"] == "BUY":
                    current_daily[row["symbol"]] += 1
            for s in sorted(universe):
                today, pc, sess = self._shown(s)  # before the open: the last session's bars
                shown = shown or sess
                last = today[-1] if today else None
                last_px, last_t = (last["c"], last["t"][11:16]) if last else (None, None)
                if last is None and s in getattr(self, "local", {}):
                    daily = self.local[s][0]
                    if daily is not None and len(daily):
                        last_px, last_t = float(daily["close"].iloc[-1]), "EOD"
                        pc = float(daily["close"].iloc[-2]) if len(daily) > 1 else None
                chg = round((last_px / pc - 1) * 100, 2) if last_px is not None and pc else None
                sig = dict(self.signals[s])
                if current_daily[s]:
                    sig["1d"] = current_daily[s]
                syms.append({"symbol": s, "last": last_px, "t": last_t,
                             "chg_pct": chg,
                             "bars_today": len(today), "sig": sig, "bear": dict(self.bear[s]),
                             "sig5": self.signals[s].get("5m", 0), "sig15": self.signals[s].get("15m", 0), "index": s in INDICES,
                             **self.rs(s, chg, mk)})
            return {"contract": CONTRACT, "day": self.day, "now": clock.strftime("%H:%M:%S"),
                    "feed": self.feed, "oracle": self.oracle, "login_url": LOGIN_URL,
                    "link": {k: getattr(v, "state", v) for k, v in self.link.items()}, "learning": self.learning(), "heartbeat": self.heartbeat, "strategies": len(self.strats),
                    "strategy_deployment": {**self.strategy_deployment,
                        "evaluation_errors": len(self.strategy_errors),
                        "recent_errors": list(self.strategy_errors.values())[-20:]},
                    "shown_session": shown, "symbols": syms, "groups": self.groups() + self.past_groups,
                    "daily_signals": daily_rows, "daily_computed": self.daily_computed,
                    "daily_error": self.daily_error, "watchlists": self.watchlists,
                    "data_load": dict(self.data_load),
                    "strategy_history": dict(self.strategy_history),
                    "live_archive": {"enabled": self.live_archive is not None, "error": self.live_archive_error,
                                     "root": str(self.live_archive.root) if self.live_archive else None},
                    "watchlist_live_pending": self.watchlist_live_pending,
                    "signal_symbols": len(self.signal_symbols), "bear_events": self.bear_events[-300:][::-1],
                    "timeframes": list(TFS), "counts": self.counts(), "notes": self.notes[-150:],
                    "intraday": self.intraday, "intraday_events": self.intraday_events[-150:][::-1],
                    "intraday_mkt30": self.intraday_mkt30, "market": mk, "premarket": premarket}
        finally:
            self.lock.release()

    # ------------------------------------------------------------------ market context (header) + charts
    def _today(self, sym: str) -> list[dict[str, Any]]:
        return [b for b in self.min1.get(sym, []) if b["t"].startswith(self.day)]

    def market(self) -> dict[str, Any]:
        idx = dict(getattr(self, "stored_indices", {}))
        for s in ("NIFTY", "BANKNIFTY", "INDIAVIX"):
            tb, pc, _ = self._shown(s)
            if not tb:
                continue
            closes = [b["c"] for b in tb]
            spark = closes[4::5] + ([closes[-1]] if len(closes) % 5 != 0 else [])
            idx[s] = {"last": tb[-1]["c"], "t": tb[-1]["t"][11:16], "prev_close": pc,
                      "chg": round(tb[-1]["c"] - pc, 2) if pc else None,
                      "chg_pct": round((tb[-1]["c"] / pc - 1) * 100, 2) if pc else None,
                      "high": max(b["h"] for b in tb), "low": min(b["l"] for b in tb), "spark": spark}
        up = down = above = n_vw = 0
        for s in self.min1:
            if s in INDICES:
                continue
            tb, pc, _ = self._shown(s)
            if tb and pc:
                up += tb[-1]["c"] > pc
                down += tb[-1]["c"] < pc
            st = self.intraday.get(s)
            if st:
                n_vw += 1
                above += bool(st.get("above_vwap"))
        regime, why = "UNAVAILABLE", []
        nf = idx.get("NIFTY")
        if nf and nf.get("chg_pct") is not None:
            tb = self._shown("NIFTY")[0]
            c5 = [b["c"] for b in tb][4::5]
            o = tb[0]["o"] if tb else nf["last"]
            share_up = sum(c > o for c in c5) / len(c5) if c5 else 0.5
            regime = "RANGE"
            if nf["chg_pct"] >= 0.5 and share_up >= 0.7:
                regime = "TREND UP"
            elif nf["chg_pct"] <= -0.5 and share_up <= 0.3:
                regime = "TREND DOWN"
            why.append(f"NIFTY {nf['chg_pct']:+.2f}%, {share_up * 100:.0f}% of 5-min closes above the open")
        vix = idx.get("INDIAVIX")
        risk = None
        if vix and vix.get("chg_pct") is not None:
            risk = "RISK-OFF" if vix["chg_pct"] >= 5 else "CALM" if vix["chg_pct"] <= -5 else None
            why.append(f"India VIX {vix['chg_pct']:+.1f}%")
        if up + down:
            why.append(f"breadth {up} up / {down} down")
        return {"indices": idx, "breadth": {"up": up, "down": down, "above_vwap": above, "with_vwap": n_vw},
                "regime": regime, "risk": risk, "why": why}

    def rs(self, sym: str, chg_pct: float | None, mk: dict[str, Any]) -> dict[str, Any]:
        ref = "BANKNIFTY" if sym in BANKS else "NIFTY"
        r = (mk.get("indices") or {}).get(ref) or {}
        beta = (((self.behaviour.get("profiles") or {}).get(sym) or {}).get("M") or {}).get("beta")
        return {"ref": ref, "rs": round(chg_pct - r["chg_pct"], 2) if chg_pct is not None and r.get("chg_pct")
                is not None else None, "beta_m": beta}

    def bars(self, sym: str, tf: str) -> dict[str, Any]:
        """Candles for the chart: intraday tfs from the in-memory feed (last 3 sessions), 1D from the local store."""
        IST_OFF = 19800  # lightweight-charts shows UTC; shift so the axis reads IST
        with self.lock:
            if tf == "1D":
                d = getattr(self, "local", {}).get(sym, (pd.DataFrame(), None))[0]
                rows = [] if d is None or d.empty else [
                    {"time": str(r.date), "open": r.open, "high": r.high, "low": r.low, "close": r.close,
                     "value": r.volume} for r in d.tail(250).itertuples()]
                tb = self._today(sym)
                if tb and (not rows or rows[-1]["time"] < self.day):
                    rows.append({"time": self.day, "open": tb[0]["o"], "high": max(b["h"] for b in tb),
                                 "low": min(b["l"] for b in tb), "close": tb[-1]["c"], "value": sum(b["v"] for b in tb)})
                return {"symbol": sym, "tf": tf, "candles": rows, "prev_close": self.prev_close.get(sym)}
            k = 1 if tf == "1m" else TFS.get(tf, 5)
            sessions = sorted({b["t"][:10] for b in self.min1.get(sym, [])})[-3:]
            src = [b for b in self.min1.get(sym, []) if b["t"][:10] in sessions]
        if not src:
            local_minute = getattr(self, "local", {}).get(sym, (None, pd.DataFrame()))[1]
            lf = intraday_frame(local_minute, k)
            if lf.empty:
                return {"symbol": sym, "tf": tf, "candles": []}
            sessions = sorted(lf["session"].unique())[-3:]
            lf = lf[lf["session"].isin(sessions)]
            candles = [{"time": int(pd.Timestamp(r.end_ns).value // 10**9 + 19800 - k * 60),
                        "open": r.open, "high": r.high, "low": r.low, "close": r.close, "value": r.volume}
                       for r in lf.itertuples()]
            return {"symbol": sym, "tf": tf, "candles": candles, "vwap": [],
                    "prev_close": self.prev_close.get(sym), "setups": [], "bearish": [], "sessions": sessions}
        df = pd.DataFrame(src)
        ts = pd.to_datetime(df["t"])
        df["session"] = df["t"].str[:10]
        df["bucket"] = ((ts.dt.hour * 60 + ts.dt.minute) - (9 * 60 + 15)) // k
        g = df.groupby(["session", "bucket"], sort=True).agg(t=("t", "first"), o=("o", "first"), h=("h", "max"),
                                                             l=("l", "min"), c=("c", "last"), v=("v", "sum")).reset_index()
        start = (pd.to_datetime(g["session"]) + pd.to_timedelta(9 * 60 + 15 + g["bucket"] * k, unit="m"))
        secs = (start.astype("int64") // 10**9 + 0).tolist()  # naive IST times read as UTC == IST on the axis
        candles = [{"time": int(t), "open": o, "high": h, "low": lo, "close": c, "value": v}
                   for t, o, h, lo, c, v in zip(secs, g["o"], g["h"], g["l"], g["c"], g["v"])]
        today = g[g["session"] == self.day]
        vw = []
        if len(today) and today["v"].sum() > 0:
            tp = (today["h"] + today["l"] + today["c"]) / 3
            cv = today["v"].clip(lower=0).cumsum().replace(0, np.nan)
            vwap = (tp * today["v"].clip(lower=0)).cumsum() / cv
            vw = [{"time": int(t), "value": round(float(v), 2)} for t, v in
                  zip([secs[i] for i in today.index], vwap) if np.isfinite(v)]
        sets = [{"key": st["key"], "tf": st["tf"], "bar": st["bar"], "closed_at": st["closed_at"], "entry": st["entry"],
                 "stop": st["stop"], "target": st["target"], "state": st["state"], "n": st["n"],
                 "conf": (st.get("confidence") or {}).get("label"),
                 "time": int(pd.Timestamp(st["bar"]).value // 10**9 + TFS[st["tf"]] * 60)}
                for st in self.setups.values() if st["symbol"] == sym]
        bears = [{"time": int(pd.Timestamp(e["bar"]).value // 10**9 + TFS[e["tf"]] * 60), "tf": e["tf"],
                  "strategy": e["strategy"]} for e in self.bear_events if e["symbol"] == sym]
        _ = IST_OFF
        return {"symbol": sym, "tf": tf, "candles": candles, "vwap": vw, "prev_close": self.prev_close.get(sym),
                "setups": sets, "bearish": bears, "sessions": sessions}

    def counts(self) -> dict[str, Any]:
        st: dict[str, int] = defaultdict(int)
        pnl = []
        for a in self.alerts:
            st[a["state"]] += 1
            if a["state"] not in {"OPEN", "PENDING_ENTRY"}:
                pnl.append(a["pnl_pct"])
        closed = len(pnl)
        wins = sum(1 for p in pnl if p > 0)
        return {"open": st["OPEN"], "total": len(self.alerts), "target": st["TARGET_HIT"], "stop": st["STOP_HIT"],
                "time": st["TIME_EXIT"], "eod": st["EOD_EXIT"], "closed": closed,
                "win_rate": round(wins / closed * 100, 1) if closed else None,
                "avg_closed_pnl": round(float(np.mean(pnl)), 2) if closed else None,
                "avg_open_pnl": round(float(np.mean([a["pnl_pct"] for a in self.alerts if a["state"] == "OPEN"])), 2)
                if st["OPEN"] else None}

    def groups(self) -> list[dict[str, Any]]:
        """One row per symbol x timeframe x signal bar (many strategies often fire on the same bar)."""
        return group_rows(self.alerts, self.setups, self.bear)

    def load_past(self, days: int = 31) -> None:
        """Signal rows of earlier live-lab days (their saved state.pkl), read-only, for the week/month windows
        and for the empty page before today's first candle."""
        import pickle
        import re
        lo = (datetime.fromisoformat(self.day) - timedelta(days=days)).date().isoformat()
        rows: list[dict[str, Any]] = []
        for d in sorted(self.out.parent.iterdir()):
            if not (d.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name) and lo <= d.name < self.day):
                continue
            try:
                st = pickle.loads((d / "state.pkl").read_bytes())
            except Exception:  # noqa: BLE001 - missing / old state: skip that day
                continue
            for r in group_rows(st.get("alerts") or [], st.get("setups") or {}, None):
                rows.append(r | {"past": True, "day": d.name, "setup_state": "HISTORICAL"})
        self.past_groups = rows
        print(f"earlier sessions: {len(rows)} signal rows from {len({r['day'] for r in rows})} day(s)")

    def _shown(self, sym: str) -> tuple[list[dict[str, Any]], float | None, str | None]:
        """Today's 1m bars + previous close; before today's first candle the LAST session's bars + its previous
        close (third item = that session's date), so the page is never empty before the open."""
        bars = self.min1.get(sym, [])
        tb = [b for b in bars if b["t"].startswith(self.day)]
        if tb or not bars:
            return tb, self.prev_close.get(sym), None
        last_day = bars[-1]["t"][:10]
        tb = [b for b in bars if b["t"].startswith(last_day)]
        before = [b for b in bars if b["t"][:10] < last_day]
        return tb, (before[-1]["c"] if before else None), last_day

    def publish(self, msg: dict[str, Any]) -> None:
        for q in list(self.subs):
            try:
                q.put_nowait(msg)
            except queue.Full:
                pass

    # ------------------------------------------------------------------ behaviour (multi-scale profiles)
    def load_local(self) -> None:
        from .context import App
        from .ingest import Ingestor
        app = App(REPO / "config" / "app" / "gplm.windows.json", quiet=True)
        ing = Ingestor(app.s, app.db)
        started = time.monotonic()
        self.data_load = {"state": "LOADING", "phase": "INDEX_DATA", "done": 0,
                          "total": len(self.signal_symbols), "available": len(self.local),
                          "current": None, "started": now_ist().isoformat(timespec="seconds"), "elapsed_s": 0}
        self.publish({"type": "tick"})
        stored_indices = {}
        local_benchmarks: dict[str, pd.DataFrame] = {}
        for name, symbol in INDEX_STORE.items():
            self.data_load.update(current=name, elapsed_s=round(time.monotonic() - started, 1))
            try:
                daily = ing.ingest(symbol).daily.sort_values("date")
                if len(daily):
                    local_benchmarks[symbol] = daily[["date", "open", "high", "low", "close", "volume"]].copy()
                    last = daily.iloc[-1]
                    pc = float(daily["close"].iloc[-2]) if len(daily) > 1 else None
                    stored_indices[name] = {"last": float(last["close"]), "prev_close": pc,
                        "chg_pct": round((float(last["close"]) / pc - 1) * 100, 2) if pc else None,
                        "high": float(last["high"]), "low": float(last["low"]),
                        "spark": daily["close"].tail(25).astype(float).tolist(),
                        "asof": str(last["date"]), "basis": "STORED DAILY"}
            except Exception:
                continue
        with self.lock:
            self.stored_indices = stored_indices
            self.local_benchmarks = local_benchmarks
            previous_local = dict(self.local)
        local: dict[str, tuple[pd.DataFrame, pd.DataFrame]] = {}
        symbols = [s for s in sorted(set(self.min1) | set(self.signal_symbols)) if s not in INDICES]
        self.data_load.update(phase="WATCHLIST_DATA", total=len(symbols), done=0, available=0)
        for position, s in enumerate(symbols, 1):
            self.data_load.update(current=s, done=position - 1, available=len(local),
                                  elapsed_s=round(time.monotonic() - started, 1))
            try:
                with self.ingest_lock:
                    # full daily history (1d/1w/1mo rules) plus minutes; the 60-session warm-up is cut in
                    # seed_strategy_history, so this keeps the long daily record that daily rules need
                    d = ing.ingest(s)
            except Exception:  # noqa: BLE001
                self.data_load["done"] = position
                self.publish({"type": "tick"})
                continue
            m = d.minute
            if len(m):
                m = m.assign(ts=pd.to_datetime(m["start_ns"], utc=True).dt.tz_convert(IST))[
                    ["session", "ts", "open", "high", "low", "close", "volume"]]
            local[s] = (d.daily[["date", "open", "high", "low", "close", "volume"]].copy(), m)
            # Expose each completed symbol immediately instead of hiding the batch until every stock is read.
            with self.lock:
                self.local = previous_local | local
            if self.history_loaded and self.state_loaded:
                self.seed_strategy_history([s])
            self.data_load.update(done=position, available=len(local),
                                  elapsed_s=round(time.monotonic() - started, 1))
            self.publish({"type": "tick"})
        app.close()
        with self.lock:
            self.local = local
        self.compute_daily_signals()
        self.data_load.update(state="LOADING", phase="BEHAVIOUR", done=0, total=1,
                              available=len(local), current="profiles",
                              elapsed_s=round(time.monotonic() - started, 1))
        self.publish({"type": "tick"})

    def compute_daily_signals(self, recent_sessions: int = 20) -> None:
        """Evaluate original and agent-added algorithms on completed local candles at every supported TF.

        Rows are individual algorithm signals, not a count of independent votes. Agent exit variants were
        deduplicated in the library, and the displayed evidence is the run-wide historical CONFIRM evidence,
        never a stock-specific probability.
        """
        rows: list[dict[str, Any]] = []
        items = sorted(getattr(self, "local", {}).items())
        phase_started = time.monotonic()
        self.data_load.update(state="LOADING", phase="ALGORITHMS", done=0, total=len(items), current=None)
        self.publish({"type": "tick"})
        for position, (sym, pair) in enumerate(items, 1):
            self.data_load.update(current=sym, done=position - 1)
            f = daily_frame(pair[0])
            frames: list[tuple[str, pd.DataFrame, int]] = [("1d", f, recent_sessions)] if len(f) else []
            if len(f):
                frames += [("1w", completed_week_frame(f), 12), ("1mo", completed_month_frame(f), 12)]
            frames += [(tf, intraday_frame(pair[1], mins), 3) for tf, mins in TFS.items()]
            for tf, frame, keep_sessions in frames:
                if len(frame) < 30:
                    continue
                last_bar = str(frame["session"].iloc[-1]) if tf in {"1d", "1w", "1mo"} else str(frame["label"].iloc[-1])
                self.reload_strategies_for_bar(last_bar)
                ctx = self.strategy_context(sym, tf, frame)
                sessions = sorted(frame["session"].unique())[-keep_sessions:]
                start = max(1, int(frame.index[frame["session"].isin(sessions)][0]))
                for s in self.strats:
                    if tf not in s["tfs"] or not s["apply"](sym, tf):
                        continue
                    try:
                        evaluated = evaluate_strategy_frame(s, frame, ctx, sym, tf)
                        mask = evaluated.signals
                    except Exception as exc:
                        self.record_strategy_error(s, sym, tf, exc)
                        continue
                    trades = {int(trade["signal_t"]): trade for trade in evaluated.trades}
                    for i in range(start, len(frame)):
                        if not (mask[i] and not mask[i - 1]):
                            continue
                        current = i == len(frame) - 1
                        signal_day = str(frame["session"].iloc[i])
                        label = signal_day if tf in {"1d", "1w", "1mo"} else str(frame["label"].iloc[i])
                        clock = now_ist()
                        before_open = clock.hour * 60 + clock.minute < 9 * 60 + 15
                        actionable = tf in {"1d", "1w", "1mo"} and current and (
                            signal_day == self.day or (signal_day < self.day and before_open))
                        status = ("NEXT_OPEN" if actionable else "LATEST_STORED" if current and tf != "1d"
                                  else "OPEN_PASSED" if current else "HISTORICAL")
                        trade = trades.get(i)
                        entry = (float(trade["entry_price"]) if trade is not None and
                                 trade.get("entry_price") is not None else
                                 float(frame["close"].iloc[i]) if current else float(frame["open"].iloc[i + 1]))
                        reason = str(trade["exit_reason"]) if trade is not None else ""
                        stop = (round(float(trade["stop"]), 2)
                                if trade is not None and trade.get("stop") is not None else None)
                        target = (round(float(trade["target"]), 2)
                                  if trade is not None and trade.get("target") is not None else None)
                        rows.append({
                            "key": f"{sym}|{tf}|{s['id']}|{label}", "symbol": sym, "tf": tf,
                            "date": signal_day, "bar": label, "strategy": s["id"], "name": s["name"],
                            "strategy_state": s.get("state", "Active"),
                            "source": s["source"], "side": "BUY" if s["dir"] == "long" else "BEARISH_WARNING",
                            "signal_close": round(float(frame["close"].iloc[i]), 2), "entry": round(entry, 2),
                            "entry_basis": ("SIGNAL_CLOSE_REFERENCE" if reason == "PENDING_ENTRY" else
                                            "EVALUATED_ENTRY" if trade is not None else
                                            "SIGNAL_CLOSE_REFERENCE" if current else "NEXT_BAR_OPEN"),
                            "stop": stop, "target": target, "status": status,
                            "current": current, "actionable": actionable, "evidence": s.get("evidence") or {},
                            "reason": s.get("reason", s["name"]), "rule": s.get("rule", ""),
                            # traces only for current rows: historical rows are many and only show history
                            "trace": build_trace(s["definition"], ctx, i, label) if current else None,
                        })
            self.data_load.update(done=position, elapsed_s=round(time.monotonic() - phase_started, 1))
            # Partial results make the signal table useful while the remainder of the watchlist is evaluated.
            if position == len(items) or position % 3 == 0:
                self.daily_signals = sorted(
                    rows, key=lambda r: (r["current"], r["bar"], r["source"] == "AGENT", r["symbol"], r["name"]),
                    reverse=True,
                )
                self.publish({"type": "tick"})
        rows.sort(key=lambda r: (r["current"], r["bar"], r["source"] == "AGENT", r["symbol"], r["name"]),
                  reverse=True)
        self.daily_signals = rows
        self.daily_computed = now_ist().strftime("%H:%M:%S")
        self.daily_error = None
        if self.state_loaded:
            self.notify_algorithm_rows(rows)

    def notify_algorithm_rows(self, rows: Sequence[dict[str, Any]]) -> None:
        """Emit each current higher-timeframe signal once; missed post-open rows remain visible as catch-up."""
        ts = now_ist().strftime("%H:%M:%S")
        before_open = now_ist().time() < dtime(9, 15)
        for row in rows:
            if row["tf"] not in {"1d", "1w", "1mo"} or not row.get("current"):
                continue
            key = row["key"]
            if key in self.algorithm_notified:
                continue
            self.algorithm_notified.add(key)
            note = NT.algorithm(row, catch_up=not before_open, ts=ts)
            note.setdefault("data", {})["strategy_states"] = [row.get("strategy_state", "Active")]
            self.add_note(note)

    def compute_behaviour(self) -> None:
        from . import behaviour as BH
        if not hasattr(self, "local") or getattr(self, "local_stale", False):
            self.local_stale = False
            self.load_local()
        data = {s: pair for s, pair in self.local.items() if len(pair[0])}
        today_min = {}
        with self.lock:
            live = {s: pd.DataFrame(b) for s, b in self.min1.items() if s not in INDICES and b}
        for s, lv in live.items():
            d, m = self.local.get(s, (pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume"]),
                                      pd.DataFrame()))
            lv = lv.assign(ts=pd.to_datetime(lv["t"]).dt.tz_localize(IST), session=lv["t"].str[:10])
            lv = lv.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})
            past = lv[lv["session"] < self.day]
            last_local = str(d["date"].max()) if len(d) else ""
            add_d = past[past["session"] > last_local].groupby("session").agg(
                open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"),
                volume=("volume", "sum")).reset_index().rename(columns={"session": "date"})
            daily = pd.concat([d, add_d], ignore_index=True)
            have = set(m["session"].astype(str)) if len(m) else set()
            add_m = past[~past["session"].isin(have)][["session", "ts", "open", "high", "low", "close", "volume"]]
            minute = pd.concat([m, add_m], ignore_index=True) if len(m) else add_m
            data[s] = (daily, minute)
            today_min[s] = lv[lv["session"] == self.day][["ts", "open", "high", "low", "close", "volume"]]
        res = BH.build(data, self.day, today_min)
        res["computed"] = now_ist().strftime("%H:%M:%S")
        before = {f"{c['symbol']}|{c['feature']}" for c in (self.behaviour.get("changes") or [])
                  if c.get("status") == "CONFIRMED"} if self.behaviour.get("changes") is not None else None
        self.behaviour = res
        if self.data_load.get("phase") == "BEHAVIOUR":
            self.data_load.update(state="READY", phase="READY", done=1, total=1, current=None)
        if before is not None:  # first computation is the baseline; notify only newly confirmed changes
            for c in res["changes"]:
                if c["status"] == "CONFIRMED" and f"{c['symbol']}|{c['feature']}" not in before:
                    self.add_note(NT.behaviour(c, res["computed"]))
        (self.out / "behaviour.json").write_text(json.dumps(res, default=str), encoding="utf-8")
        self.publish({"type": "behaviour"})

    def behaviour_loop(self) -> None:
        # Daily signals use the verified local store and must remain available outside market hours or when the
        # Shoonya collector is stopped. Intraday behaviour still waits for the remote history replay below.
        try:
            self.load_local()
            self.compute_behaviour()
        except Exception as exc:  # noqa: BLE001
            self.daily_error = f"{type(exc).__name__}: {exc}"
            self.daily_computed = now_ist().strftime("%H:%M:%S")
            self.data_load.update(state="ERROR", phase="ERROR", current=None, error=self.daily_error)
            self.publish({"type": "tick"})
        while True:
            try:
                self.compute_behaviour()
            except Exception as exc:  # noqa: BLE001
                self.behaviour = {"error": f"{type(exc).__name__}: {exc}", "computed": now_ist().strftime("%H:%M:%S")}
            self.recompute.wait(900)  # every 15 min, or sooner when the sync brings new sessions
            self.recompute.clear()

    def intraday_loop(self) -> None:
        """Every minute: today's intraday behaviour per stock vs its own recent sessions at the same time of day."""
        from . import behaviour as BH
        while not self.history_loaded or self.feed.get("catching_up") or not self.inbox.empty() \
                or not any(b and b[-1]["t"] >= (now_ist() - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M")
                           for b in list(self.min1.values())):
            time.sleep(5)  # wait until the replay has brought today's bars up to date
        last_fired: dict[str, datetime] = {}
        while True:
            try:
                t0 = now_ist()
                slot = ((t0.hour * 60 + t0.minute) - (9 * 60 + 15)) // 5  # bars before the current slot are complete
                with self.lock:
                    data = {s: list(b) for s, b in self.min1.items() if s not in INDICES}
                first = {s: BH.intraday(b, self.day, None, slot) for s, b in data.items()}
                r30 = [v["state"]["ret30"] for v in first.values() if v]
                mkt30 = float(np.median(r30)) if r30 else None
                res = {s: (BH.intraday(data[s], self.day, mkt30, slot) if v else v) for s, v in first.items()}
                self.intraday = {s: v.get("state") for s, v in res.items() if v}
                self.intraday_mkt30 = mkt30
                for s, v in res.items():
                    for ev in (v or {}).get("events", []):
                        k = f"{s}|{ev['type']}|{ev['side']}"
                        if k in last_fired and t0 - last_fired[k] < timedelta(minutes=30):
                            continue  # same event re-arms only after 30 minutes
                        last_fired[k] = t0
                        ev = {"symbol": s, **ev, "ts": t0.strftime("%H:%M:%S")}
                        self.intraday_events.append(ev)
                        del self.intraday_events[:-300]
                        nt = NT.intraday(ev, ev["ts"])
                        nt["data"]["catch_up"] = ev["at"] < (t0 - timedelta(minutes=10)).strftime("%H:%M")
                        self.add_note(nt)
                self.publish({"type": "tick"})
            except Exception as exc:  # noqa: BLE001
                self.intraday_error = f"{type(exc).__name__}: {exc}"
            time.sleep(60)

    def on_synced(self, files: list[str]) -> None:
        self.local_stale = True  # reload the local store (new sessions) on the next behaviour pass
        self.recompute.set()

    def learning(self) -> dict[str, Any]:
        """Automatic research progress (var/runs/research_feed.py) + report freshness, for the Data link tab."""
        runs = REPO / "var" / "runs"
        out: dict[str, Any] = {}
        try:
            done = (runs / "research_feed_done.txt").read_text().split() if (runs / "research_feed_done.txt").exists() else []
            out["researched"] = len(done)
            out["last_done"] = done[-3:]
            lines = (runs / "research-feed.log").read_text(errors="ignore").splitlines()[-3:]                 if (runs / "research-feed.log").exists() else []
            out["last"] = [ln[11:] for ln in lines]
            for k, f in (("scorecard", "scorecard/latest/scorecard.md"), ("profiles", "profiles/latest/profile.md")):
                p = REPO.parent / "state" / "reports" / f
                out[k] = datetime.fromtimestamp(p.stat().st_mtime, IST).strftime("%d %b %H:%M") if p.exists() else None
        except OSError as exc:
            out["error"] = str(exc)[:120]
        return out

    def refresh_oracle(self) -> None:
        try:
            self.oracle = ctl("status") | {"checked": now_ist().strftime("%H:%M:%S")}
        except Exception as exc:  # noqa: BLE001
            self.oracle = {"ok": False, "error": str(exc)[:200]}
        self.check_login()

    def check_login(self) -> None:
        """Remind the owner (once per reason per day) when the Shoonya token won't cover today's session:
        from 08:45 IST on weekdays if it expires before 15:35 (token life ~23 h), and whenever it has expired."""
        tok, age = self.oracle.get("token"), self.oracle.get("age_hours")
        if tok is None:
            return  # status unknown (Oracle unreachable): the feed state already reports that
        t = now_ist()
        sent = getattr(self, "_login_sent", set())
        self._login_sent = sent
        ts = t.strftime("%H:%M:%S")
        if tok != "CACHED":
            key = f"{t:%Y-%m-%d}|expired"
            if key not in sent:
                sent.add(key)
                self.add_note(NT.login_reminder("The Shoonya token has expired or is missing: the live feed and "
                                                "the cloud download are paused until you reconnect.", ts))
            return
        mins = t.hour * 60 + t.minute
        if t.weekday() < 5 and 8 * 60 + 45 <= mins <= 15 * 60 and age is not None:
            left_h = 23.0 - float(age)
            need_h = (15 * 60 + 35 - mins) / 60
            key = f"{t:%Y-%m-%d}|morning"
            if left_h < need_h and key not in sent:
                sent.add(key)
                self.add_note(NT.login_reminder(f"Token is {age} h old (about {max(left_h, 0):.1f} h left) - it "
                                                "would expire during today's session.", ts))

    # ------------------------------------------------------------------ warm restart (no full-day replay)
    STATE_KEYS = ("alerts", "setups", "notes", "bear_events", "intraday_events", "evaluated_until", "signals", "bear",
                  "explained", "done_t", "algorithm_notified")

    def save_state(self) -> None:
        import pickle
        with self.lock:
            blob = pickle.dumps({"day": self.day, "v": 1, **{k: getattr(self, k) for k in self.STATE_KEYS}})
        tmp = self.out / ".state.tmp"
        tmp.write_bytes(blob)
        os.replace(tmp, self.out / "state.pkl")
        self._saved = time.time()

    def load_state(self) -> None:
        import pickle
        p = self.out / "state.pkl"
        if not p.exists():
            return
        try:
            d = pickle.loads(p.read_bytes())
        except Exception:  # noqa: BLE001
            return
        if d.get("day") != self.day or d.get("v") != 1:
            return
        with self.lock:
            for k in self.STATE_KEYS:
                if k in d:
                    setattr(self, k, d[k])
            self.resume_t = dict(self.done_t)
            if self.notes:  # keep notification ids increasing so pages don't re-announce old ones
                NT._seq = itertools.count(max(n["id"] for n in self.notes) + 1)
        print(f"warm restart: state reloaded ({len(self.alerts)} alerts, {len(self.setups)} setups)")

    def on_line(self, line: str) -> None:  # called by the push stream thread
        try:
            bar = json.loads(line)
            if self.live_archive is not None:
                try:
                    self.live_archive.accept(bar)
                    self.live_archive_error = None
                except (KeyError, OSError, TypeError, ValueError) as exc:
                    self.live_archive_error = f"{type(exc).__name__}: {str(exc)[:160]}"
            self.inbox.put(bar)
        except json.JSONDecodeError:
            pass

    def loop(self, every: float) -> None:
        """Process pushed bars as they arrive; heartbeat every ~15 s, Oracle status every ~60 s."""
        n = 0
        while True:
            try:
                if n % 60 == 0:
                    self.refresh_oracle()
                    if self.evidence:
                        try:
                            self.evidence.refresh()
                        except Exception as exc:  # evidence is optional; never stop the feed
                            print(f"evidence refresh failed: {exc}")
                if n % 15 == 0:
                    try:
                        self.heartbeat = json.loads(ssh(f"cat {self.remote}/heartbeat.json 2>/dev/null || echo '{{}}'"))
                    except (json.JSONDecodeError, RuntimeError) as exc:
                        self.feed.update(state="CLOUD_UNREACHABLE", error=str(exc)[:200])
                n += 1
                if not self.history_loaded:
                    if self.heartbeat.get("state") in (None, "STARTING", "WARMING_UP", "AUTH_FAILED"):
                        self.feed.update(state=self.heartbeat.get("state") or "NO_COLLECTOR",
                                         last_pull=now_ist().strftime("%H:%M:%S"))
                        if n % 15 == 1:
                            self.publish({"type": "tick"})
                        time.sleep(1)
                        continue
                    self.load_history()
                    self.history_loaded = True
                    self.load_state()
                    self.state_loaded = True
                    self.seed_strategy_history()
                    self.notify_algorithm_rows(self.daily_signals)
                bars = []
                while not self.inbox.empty():
                    bars.append(self.inbox.get_nowait())
                if not bars and n % 15 != 1:
                    time.sleep(1)
                    continue
                st = self.feed_state()
                prev = self.feed.get("state")
                if prev in ("LIVE", "STALE", "CLOUD_UNREACHABLE", "PULL_ERROR") and st != prev and \
                        (st == "LIVE" or prev == "LIVE"):
                    self.add_note(NT.system(prev, st, f"last candle {self.heartbeat.get('last_complete_minute')}",
                                            now_ist().strftime("%H:%M:%S")))
                self.feed.update(state=st, error=None, last_pull=now_ist().strftime("%H:%M:%S"))
                cutoff = (now_ist() - timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M")
                # replay in time order so every completed 5m/15m bar is evaluated exactly once;
                # the lock is taken per bar so the page stays responsive during a long catch-up
                for i, b in enumerate(sorted(bars, key=lambda x: (x["t"], x["s"]))):
                    with self.lock:
                        # S16: the reconciler may append a correction for a minute already received; replace
                        # that minute in place instead of holding two bars for it (newest line wins).
                        series = self.min1[b["s"]]
                        same = next((k for k in range(len(series) - 1, max(-1, len(series) - 400), -1)
                                     if series[k].get("t") == b["t"]), None)
                        if same is not None:
                            series[same] = b
                            continue
                        series.append(b)
                        if b["t"] <= self.resume_t.get(b["s"], ""):
                            continue  # warm restart: already processed before the restart (state reloaded)
                        self.advance(b)
                        self.evaluate(b["s"], catch_up=(b["t"] < cutoff or st != "LIVE"), t=b["t"])
                        self.done_t[b["s"]] = b["t"]
                    if i % 200 == 199:
                        self.feed["catching_up"] = f"{i + 1}/{len(bars)}"
                        self.publish({"type": "tick"})
                self.feed.pop("catching_up", None)
                if time.time() - self._saved > 60:
                    self.save_state()
                self.publish({"type": "tick"})
            except Exception as exc:  # noqa: BLE001
                self.feed.update(state="PULL_ERROR", error=str(exc)[:200])
                self.publish({"type": "tick"})
            time.sleep(1)


VIEWER_FILE = REPO / "var" / "live-lab" / "viewer_password.txt"  # family password (local file, never in git)
_fails: dict[str, list[float]] = defaultdict(list)


def viewer_password() -> str:
    import secrets
    VIEWER_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not VIEWER_FILE.exists():
        words = ["amber", "river", "lotus", "cedar", "maple", "coral", "delta", "ember", "harbor", "indigo", "jasmine",
                 "kestrel", "lagoon", "monsoon", "nectar", "orchid", "pepper", "quartz", "saffron", "tamarind"]
        VIEWER_FILE.write_text("-".join(secrets.choice(words) for _ in range(3)) + f"-{secrets.randbelow(90) + 10}\n",
                               encoding="utf-8")
    return VIEWER_FILE.read_text(encoding="utf-8").strip()


ACCESS_LOG = REPO / "var" / "live-lab" / "access.jsonl"  # who opened what (viewers only; owner is not logged)
_last_view: dict[str, str] = {}


def _device(ua: str) -> str:
    u = ua.lower()
    os_ = ("iPhone" if "iphone" in u else "iPad" if "ipad" in u else "Android" if "android" in u else
           "Windows" if "windows" in u else "Mac" if "mac os" in u else "Linux" if "linux" in u else "other")
    br = ("Edge" if "edg/" in u else "Chrome" if "chrome" in u or "crios" in u else "Safari" if "safari" in u else
          "Firefox" if "firefox" in u else "other")
    return f"{os_} · {br}"


def log_access(h: Any, event: str, detail: str = "", user: str | None = None) -> None:
    ip = (h.headers.get("X-Forwarded-For") or h.client_address[0]).split(",")[0].strip()
    ua = h.headers.get("User-Agent") or ""
    rec = {"ts": now_ist().isoformat(timespec="seconds"), "event": event, "detail": detail[:120], "ip": ip,
           "user": user, "device": _device(ua), "visitor": f"{ip}|{_device(ua)}"}
    ACCESS_LOG.parent.mkdir(parents=True, exist_ok=True)
    with ACCESS_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


def visitors_summary() -> dict[str, Any]:
    rows = []
    if ACCESS_LOG.exists():
        rows = [json.loads(x) for x in ACCESS_LOG.read_text(encoding="utf-8").splitlines() if x.strip()]
    by: dict[str, dict[str, Any]] = {}
    for r in rows:
        v = by.setdefault(r["visitor"], {"visitor": r["visitor"], "ip": r["ip"], "device": r["device"], "user": None,
                                         "first": r["ts"], "last": r["ts"], "visits": 0, "symbols": {}, "tabs": {},
                                         "explains": 0, "failed": 0})
        v["last"] = r["ts"]
        v["user"] = r.get("user") or v["user"]
        e = r["event"]
        if e == "OPEN_PAGE":
            v["visits"] += 1
        elif e == "VIEW_SYMBOL":
            s = r["detail"].split(" ")[0]
            v["symbols"][s] = v["symbols"].get(s, 0) + 1
        elif e == "TAB":
            v["tabs"][r["detail"]] = v["tabs"].get(r["detail"], 0) + 1
        elif e == "EXPLAIN":
            v["explains"] += 1
        elif e == "LOGIN_FAILED":
            v["failed"] += 1
    out = sorted(by.values(), key=lambda x: x["last"], reverse=True)
    today = now_ist().date().isoformat()
    return {"visitors": out, "recent": rows[-200:][::-1],
            "totals": {"visitors": sum(1 for v in out if v["visits"]), "visits": sum(v["visits"] for v in out),
                       "today": sum(1 for v in out if v["last"].startswith(today) and v["visits"]),
                       "failed": sum(v["failed"] for v in out)}}


def why_response(lab: Lab, query: dict[str, Any]) -> dict[str, Any]:
    """Handle one why query without HTTP; all selected frames contain completed candles only."""
    def one(name: str) -> str:
        value = query.get(name, "")
        return str(value[0] if isinstance(value, list) and value else value).strip()

    symbol, tf, strategy_id, wanted_bar = one("symbol").upper().removesuffix("-EQ"), one("tf"), one("strategy"), one("bar")
    if not symbol or tf not in SIGNAL_TFS or not strategy_id:
        return {"ok": False, "error": "symbol, supported tf, and strategy are required"}
    strategy = next((item for item in lab.strats if item["id"] == strategy_id), None)
    if strategy is None or tf not in strategy["tfs"] or not strategy["apply"](symbol, tf):
        return {"ok": False, "error": "strategy is not deployed for this symbol and timeframe"}
    frame = lab._stored_frame(symbol, tf, live=True)
    if frame.empty:
        return {"ok": False, "error": "no completed candles available"}
    labels = frame["label"].astype(str) if "label" in frame else frame["session"].astype(str)
    if wanted_bar:
        matches = np.flatnonzero(labels.to_numpy() == wanted_bar)
        if not len(matches):
            return {"ok": False, "error": "completed bar not found"}
        index = int(matches[-1])
    else:
        index = len(frame) - 1
    context = lab.strategy_context(symbol, tf, frame, live=True)
    decision_trace = build_trace(strategy["definition"], context, index, str(labels.iloc[index]))
    return {"ok": True, "trace": decision_trace,
            "first_failing_condition": decision_trace["first_failing_condition"]}


def _bar_key(value: str) -> str:
    """Comparable candle key: live labels use "YYYY-MM-DD HH:MM", effective bars "YYYY-MM-DDTHH:MM", and daily
    sessions "YYYY-MM-DD" (a daily candle completes at the 15:30 close)."""
    text = str(value).replace("T", " ")
    return (text + " 15:30" if len(text) == 10 else text)[:16]


def next_strategy_bar(clock: datetime | None = None) -> str:
    """Return the first one-minute candle start strictly after the click time."""
    value = clock or now_ist()
    return (value.replace(second=0, microsecond=0) + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M")


def strategies_response(lab: Lab) -> dict[str, Any]:
    """Pure GET /api/strategies handler used by HTTP and focused tests."""
    inventory = lab.strategy_library.load(record=False)
    saved = lab.strategy_library.state().get("strategies") or {}
    rows = []
    for sid, strategy in sorted(inventory.strategies.items()):
        transitions = (saved.get(sid) or {}).get("transitions") or []
        rows.append({
            "id": sid,
            "name": strategy.doc.get("name") or sid,
            "direction": strategy.direction,
            "timeframes": strategy.timeframes,
            "state": strategy.state,
            "version": strategy.version,
            "last_transition": transitions[-1] if transitions else None,
        })
    return {"strategies": rows}


def strategy_transition_response(lab: Lab, strategy_id: str, body: dict[str, Any],
                                 clock: datetime | None = None) -> tuple[int, dict[str, Any]]:
    """Pure POST /api/strategies/<id>/state handler; runtime reload remains candle-boundary delayed."""
    effective = next_strategy_bar(clock)
    try:
        record = lab.strategy_library.transition(
            strategy_id,
            str(body.get("to_state", "")),
            effective_from_bar=effective,
            actor="owner",
            reason=str(body.get("reason", "")),
        )
    except StrategyConfigError as exc:
        return 400, {"ok": False, "error": str(exc)}
    if not hasattr(lab, "pending_strategy_effective"):
        lab.pending_strategy_effective = {}
    lab.pending_strategy_effective[strategy_id] = effective
    return 200, {"ok": True, "transition": record.as_dict()}


def handler_for(lab: Lab):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:
            pass

        # owner = this PC directly, or anyone arriving through Tailscale Serve with a tailnet identity;
        # viewer = everyone else (e.g. Tailscale Funnel): family password + read-only
        def role(self) -> str:
            direct = self.client_address[0] in ("127.0.0.1", "::1") and not self.headers.get("X-Forwarded-For")
            return "owner" if direct or self.headers.get("Tailscale-User-Login") else "viewer"

        def allowed(self) -> bool:
            if self.role() == "owner":
                return True
            import base64
            import hmac
            ip = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()
            now = time.time()
            _fails[ip] = [t for t in _fails[ip] if now - t < 900]
            if len(_fails[ip]) >= 10:
                self.send_error(429, "Too many attempts; try again in 15 minutes")
                return False
            auth = self.headers.get("Authorization") or ""
            ok = False
            if auth.startswith("Basic "):
                user = ""
                try:
                    user, pw = base64.b64decode(auth[6:]).decode().split(":", 1)
                    want = viewer_password()  # "password" or "username:password" (one line, file is re-read each time)
                    want_user, want_pw = want.split(":", 1) if ":" in want else (None, want)
                    ok = hmac.compare_digest(pw.strip(), want_pw.strip()) and (
                        want_user is None or hmac.compare_digest(user.strip().lower(), want_user.strip().lower()))
                except Exception:  # noqa: BLE001
                    ok = False
            if ok:
                self.user = user.strip()
            if not ok:
                if auth:
                    _fails[ip].append(now)
                    try:
                        log_access(self, "LOGIN_FAILED", user=user.strip())
                    except Exception:  # noqa: BLE001
                        pass
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="GPLM family view", charset="UTF-8"')
                self.end_headers()
                self.wfile.write(b"Password required")
            return ok

        def do_GET(self) -> None:  # noqa: N802
            if not self.allowed():
                return
            viewer = self.role() != "owner"
            if viewer and self.path in ("/", "/index.html"):
                log_access(self, "OPEN_PAGE", user=getattr(self, "user", None))
            if viewer and self.path.startswith("/api/bars?"):
                from urllib.parse import parse_qs, urlparse
                q_ = parse_qs(urlparse(self.path).query)
                key_ = f"{q_.get('s', [''])[0]} {q_.get('tf', [''])[0]}"
                vid = (self.headers.get("X-Forwarded-For") or "") + (self.headers.get("User-Agent") or "")
                if _last_view.get(vid) != key_:  # chart auto-refresh is not a new view
                    _last_view[vid] = key_
                    log_access(self, "VIEW_SYMBOL", key_, user=getattr(self, "user", None))
            if self.path == "/api/visitors":
                if viewer:
                    return self.send_error(403)
                body = json.dumps(visitors_summary()).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/role":
                body = json.dumps({"role": self.role()}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path in ("/", "/index.html"):
                body = STATIC.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/api/bars?"):
                from urllib.parse import parse_qs, urlparse
                q = parse_qs(urlparse(self.path).query)
                body = json.dumps(lab.bars(q.get("s", [""])[0].upper(), q.get("tf", ["5m"])[0]), default=float).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/api/why?"):
                from urllib.parse import parse_qs, urlparse
                body = json.dumps(why_response(lab, parse_qs(urlparse(self.path).query))).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/api/strategies":
                body = json.dumps(strategies_response(lab)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/api/behaviour":
                body = json.dumps(lab.behaviour, default=str).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/api/state":
                snap = lab.snapshot()
                if self.role() != "owner":  # owner-only notes (Shoonya login) never reach family viewers
                    snap["notes"] = [n for n in snap.get("notes", []) if not (n.get("data") or {}).get("owner_only")]
                body = json.dumps(snap).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/events":
                q: queue.Queue = queue.Queue(maxsize=200)
                lab.subs.append(q)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                try:
                    while True:
                        try:
                            msg = q.get(timeout=15)
                            self.wfile.write(f"data: {json.dumps(msg)}\n\n".encode())
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
                finally:
                    lab.subs.remove(q)
            else:
                self.send_error(404)

        def do_POST(self) -> None:  # noqa: N802
            host = self.headers.get("Host")
            if self.headers.get("Origin") not in (None, f"http://{host}", f"https://{host}"):
                return self.send_error(403)  # only this page may drive Oracle
            if not self.allowed():
                return
            if self.role() != "owner" and self.path not in ("/api/explain", "/api/track"):
                return self.send_error(403, "Read-only view")  # family can read and explain, never control
            n = min(int(self.headers.get("Content-Length") or 0), 4096)
            body = json.loads(self.rfile.read(n) or b"{}")
            if self.path == "/api/track":
                if self.role() != "owner":
                    log_access(self, str(body.get("event", "TAB"))[:20].upper(), str(body.get("value", "")),
                               user=getattr(self, "user", None))
                self.send_response(204)
                self.end_headers()
                return
            if self.role() != "owner" and self.path == "/api/explain":
                log_access(self, "EXPLAIN", str(body.get("key", "")), user=getattr(self, "user", None))
            strategy_match = re.fullmatch(r"/api/strategies/([^/]+)/state", self.path)
            if strategy_match:
                from urllib.parse import unquote
                status, res = strategy_transition_response(lab, unquote(strategy_match.group(1)), body)
                data = json.dumps(res).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(data)
                if status == 200:
                    lab.publish({"type": "tick"})
                return
            if self.path == "/api/login":
                res = ctl("login", stdin=str(body.get("code", "")))
                if res.get("ok"):
                    try:
                        lab.sync_oracle_watchlist()
                        res["collector"] = ctl("start")
                    except RuntimeError as exc:
                        res = {"ok": False, "error": str(exc)}
            elif self.path in ("/api/collector/start", "/api/collector/stop"):
                action = self.path.rsplit("/", 1)[1]
                try:
                    if action == "start":
                        lab.sync_oracle_watchlist()
                    res = ctl(action)
                except RuntimeError as exc:
                    res = {"ok": False, "error": str(exc)}
            elif self.path == "/api/explain" and body.get("key"):
                key = str(body["key"])
                recorded = next((g for g in lab.groups() + lab.past_groups if g["key"] == key), None)
                if recorded:
                    c = recorded.get("confidence") or {}
                    names = "; ".join(x["name"] for x in recorded.get("items", []))
                    text = (f"Why it fired: {recorded['symbol']} had {recorded['n']} strategy rules trigger "
                            f"on the completed {recorded['tf']} bar at {recorded['bar']}. Rules: {names}.\n\n"
                            f"Recorded levels: entry {recorded['entry']}, stop {recorded['stop']}, "
                            f"target {recorded['target']}. Status: {recorded['setup_state']}.\n\n")
                    if c.get("p") is not None:
                        text += (f"Evidence: {c['p'] * 100:.1f}% historical win rate across {c.get('n', 0)} trades "
                                 f"({c.get('basis', 'live replay')}). Average net return: {c.get('avg')}% per trade; "
                                 f"cautious estimate: {c.get('cautious_pct')}%. "
                                 f"Rating: {c.get('label')}. {c.get('rule', 'Live replay evidence is capped LOW.')}\n\n")
                    else:
                        text += "No comparable historical evidence is available.\n\n"
                    text += "These are recorded trigger rules and outcomes; historical wins do not predict this trade."
                    data = json.dumps({"ok": True, "text": text, "basis": "RECORDED_EVIDENCE"}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                st = lab.setups.get(key)
                if not st:
                    res = {"ok": False, "error": "setup not found (it may be from before a restart)"}
                elif key in lab.explained:
                    res = {"ok": True, "text": lab.explained[key], "cached": True}
                else:
                    sym = st["symbol"]
                    try:
                        bars = lab.min1.get(sym) or []
                        txt = explain_setup(st, ((lab.behaviour.get("profiles") or {}).get(sym)) or {},
                                            [c for c in lab.behaviour.get("changes", []) if c["symbol"] == sym],
                                            lab.intraday.get(sym), [e for e in lab.intraday_events if e["symbol"] == sym],
                                            bars[-1]["c"] if bars else None)
                        lab.explained[key] = txt
                        res = {"ok": True, "text": txt, "model": EXPLAIN_MODEL}
                    except Exception as exc:  # noqa: BLE001
                        res = {"ok": False, "error": f"local model unavailable: {type(exc).__name__}: {str(exc)[:120]}"}
            elif self.path == "/api/sync/reset" and body.get("symbol"):
                lab.link["sync"].reset(str(body["symbol"]))
                res = {"ok": True, "reset": body["symbol"]}
            elif self.path == "/api/watchlists":
                try:
                    res = lab.update_watchlists(str(body.get("action", "")), str(body.get("name", "")),
                                                str(body.get("symbol", "")), str(body.get("new_name", "")))
                except ValueError as exc:
                    res = {"ok": False, "error": str(exc)}
            elif self.path == "/api/analysis/refresh":
                lab.local_stale = True
                lab.recompute.set()
                res = {"ok": True}
            elif self.path == "/api/screener/cancel":
                event = lab.screen_cancels.setdefault(str(body.get("request_id", ""))[:80], threading.Event())
                event.set()
                res = {"ok": True}
            elif self.path == "/api/screener":
                from .text_screener import convert, decipher, matches
                try:
                    request_id = str(body.get("request_id", ""))[:80]
                    if len(lab.screen_cancels) > 200:
                        lab.screen_cancels = {k: v for k, v in list(lab.screen_cancels.items())[-100:]}
                    cancelled = lab.screen_cancels.setdefault(request_id, threading.Event())
                    def check_cancel():
                        if cancelled.is_set():
                            raise ValueError("Search stopped")
                    check_cancel()
                    parsed = (decipher(str(body.get("text", "")), EXPLAIN_MODEL) if body.get("preview")
                              else convert(str(body.get("expression", ""))))
                    check_cancel()
                    tf = str(body.get("tf", "1d"))
                    if tf not in SIGNAL_TFS:
                        raise ValueError("Unsupported timeframe")
                    res = {"ok": True, **parsed, "rows": [], "skipped": [], "scanned": 0}
                    if not body.get("preview"):
                        periods = [int(p) for p in re.findall(
                            r"(?:ema|sma|rsi|stdev|highest|lowest)\(\s*(?:close|volume|high|low)\s*,\s*(\d+)",
                            parsed["expression"])]
                        required = max([30, *periods])
                        recent_sessions = min(120, max(2, int(np.ceil(required * TFS.get(tf, 0) / 375)) + 1))
                        local = dict(getattr(lab, "screen_local", {})) | dict(getattr(lab, "local", {}))
                        names = set(lab.signal_symbols)
                        from .context import App
                        from .ingest import Ingestor, list_symbols
                        app = App(REPO / "config" / "app" / "gplm.windows.json", quiet=True)
                        try:
                            ing = Ingestor(app.s, app.db)
                            if body.get("scope") == "all":
                                names = {s.removesuffix("-EQ") for s in list_symbols(app.s)["symbols"]}
                            ordered = sorted(names)
                            cursor = max(0, int(body.get("cursor", 0)))
                            max_batch = 25 if tf in TFS else 10
                            limit = min(max_batch, max(1, int(body.get("limit", max_batch))))
                            batch = ordered[cursor:cursor + limit]
                            for symbol in batch:
                                check_cancel()
                                if symbol in local:
                                    continue
                                try:
                                    with lab.ingest_lock:
                                        pair = lab.local.get(symbol) or lab.screen_local.get(symbol)
                                        if pair is None:
                                            data = (ing.ingest_recent_minute(symbol, recent_sessions) if tf in TFS
                                                    else ing.ingest(symbol, use_minute=False))
                                            minute = data.minute
                                            if len(minute):
                                                minute = minute.assign(
                                                    ts=pd.to_datetime(minute["start_ns"], utc=True).dt.tz_convert(IST))
                                            pair = (data.daily, minute)
                                            lab.screen_local[symbol] = pair
                                    local[symbol] = pair
                                except Exception as exc:
                                    res["skipped"].append({"symbol": symbol, "reason": str(exc)[:100]})
                        finally:
                            app.close()
                        res["total"] = len(ordered)
                        res["cursor"] = min(cursor + len(batch), len(ordered))
                        res["done"] = res["cursor"] >= len(ordered)
                        for symbol in batch:
                            check_cancel()
                            if symbol not in local:
                                if not any(x["symbol"] == symbol for x in res["skipped"]):
                                    res["skipped"].append({"symbol": symbol, "reason": "Local candles unavailable"})
                                continue
                            try:
                                pair = local[symbol]
                                if tf == "1d":
                                    f = daily_frame(pair[0])
                                elif tf == "1w":
                                    f = completed_week_frame(daily_frame(pair[0]))
                                elif tf == "1mo":
                                    f = completed_month_frame(daily_frame(pair[0]))
                                else:
                                    f = intraday_frame(pair[1], TFS[tf])
                                if len(f) < required:
                                    raise ValueError(f"Needs {required} completed bars; only {len(f)} available")
                                res["scanned"] += 1
                                if matches(f, parsed["expression"], tf):
                                    lab.local[symbol] = pair
                                    res["rows"].append({"symbol": symbol, "tf": tf, "close": float(f["close"].iloc[-1]),
                                        "asof": str(f["label"].iloc[-1]) if tf in TFS else str(f["session"].iloc[-1])})
                            except Exception as exc:
                                res["skipped"].append({"symbol": symbol, "reason": str(exc)[:100]})
                        if res["done"]:
                            lab.screen_cancels.pop(request_id, None)
                except Exception as exc:
                    res = {"ok": False, "error": str(exc)[:300]}
            else:
                return self.send_error(404)
            if not self.path.startswith("/api/screener"):
                lab.refresh_oracle()
            lab.publish({"type": "tick"})
            data = json.dumps(res).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)
    return H


def main() -> None:
    from .settings import load as load_settings

    st = load_settings(REPO / "config" / "app" / "gplm.windows.json")
    research_cfg = st.section("research")
    default_strategy_home = Path(research_cfg.get("strategy_library_home") or (st.home / "strategy-library"))
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--date", default=None)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--every", type=float, default=10.0, help="seconds between pulls")
    ap.add_argument("--stale-after", type=int, default=150, help="heartbeat age (s) that marks the feed STALE")
    ap.add_argument("--out", default=str(REPO / "var" / "live-lab"))
    ap.add_argument("--library", action="append", default=[str(REPO / "config" / "strategies" / "library")])
    ap.add_argument("--strategy-home", default=str(default_strategy_home),
                    help="strategy lifecycle-state home (default: research.strategy_library_home or app home/strategy-library)")
    ap.add_argument("--evidence-run", action="append", default=None,
                    help="research-matrix run name(s) used for confidence, first wins per lane "
                         "(default: evidence-intraday, evidence-daily)")
    a = ap.parse_args()
    wl = (REPO / "deploy" / "oracle" / "live" / "watchlist.txt").read_text().splitlines()
    default_syms = [s for ln in wl for s in ln.split("#", 1)[0].split()]
    day = a.date or now_ist().date().isoformat()
    lab = Lab(day, Path(a.out) / day, a.stale_after, [Path(p) for p in a.library], default_syms,
              strategy_home=Path(a.strategy_home), live=st.section("live"))
    from .notify_ntfy import NtfyNotifier
    lab.ntfy = NtfyNotifier()  # reads GPLM_NTFY_URL/TOKEN or %APPDATA%\\stock-gplm\\ntfy.env; skips when missing
    from .notify_ntfy import HeartbeatPublisher
    # S20: one authenticated heartbeat a minute to the private gplm-heartbeat topic; Oracle's watchdog alerts the
    # phone after 3 missed beats in market hours. Skipped when ntfy is not configured.
    lab.heartbeat_publisher = HeartbeatPublisher(lambda: {
        "day": lab.day, "feed": (getattr(lab, "feed", {}) or {}).get("state"),
        "strategies": len(lab.strats), "alerts": len(lab.alerts)})
    syms = list(lab.signal_symbols)
    print(f"live lab {a.date}: {len(lab.strats)} strategies ({'/'.join(TFS)}; long/short = paper alerts)")
    from .cloud_link import CloudSync, Stream
    from .live_stream_archive import LiveStreamArchive
    if st.minute_derived_roots:
        lab.live_archive = LiveStreamArchive(st.minute_derived_roots[0],
                                             REPO / "var" / "runs" / "live-stream-candle-audit.jsonl")
    from .evidence import Evidence
    lab.evidence = Evidence(Path(st.reports_dir) / "research", a.evidence_run or ["evidence-intraday", "evidence-daily"])
    lab.evidence.refresh()
    lab.load_past()
    print(f"evidence: {len(lab.evidence.trades)} validation trades from {sorted(lab.evidence.trades['run'].unique())}")
    stream = Stream(f"{lab.remote}/bars.jsonl", lab.on_line)
    sync = CloudSync(syms, st.daily_root, st.minute_roots, Path(a.out) / "_staging", on_new=lab.on_synced,
                     index_root=st.index_root, minute_coverage_roots=st.minute_derived_roots)
    lab.link = {"stream": stream, "sync": sync}
    threading.Thread(target=stream.run, daemon=True).start()
    threading.Thread(target=sync.loop, args=(30,), daemon=True).start()
    threading.Thread(target=lab.loop, args=(a.every,), daemon=True).start()
    threading.Thread(target=lab.behaviour_loop, daemon=True).start()
    threading.Thread(target=lab.intraday_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), handler_for(lab))
    print(f"open http://127.0.0.1:{a.port}  (Ctrl+C to stop)")
    if a.date is not None:
        srv.serve_forever()
        return
    srv.timeout = 30
    while now_ist().date().isoformat() == lab.day:
        srv.handle_request()
    srv.server_close()
    print(f"session rollover {lab.day} -> {now_ist().date().isoformat()}; restarting", flush=True)
    os.execv(sys.executable, [sys.executable, "-m", "stock_gplm.app.live_lab", *sys.argv[1:]])


if __name__ == "__main__":
    main()

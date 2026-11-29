"""Checkpointed Backtested-gate runner over one named strategy batch."""
from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime, time, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Callable, Mapping, Sequence

import numpy as np

from . import strategy_dsl as dsl
from .gate_stats import (
    CampaignLedger,
    economic_gate,
    ledger_identity,
    make_ledger_row,
    promotion_windows,
    random_entry_p_value,
)
from .strategy_engine import LaneInputs, evaluate_entry_exit, exit_for
from .strategy_library import StrategyDef, normalize, sha, validate


SUPPORTED_TIMEFRAMES = frozenset({"1m", "5m", "15m", "30m", "60m"})
SKIPPED_TIMEFRAMES = frozenset({"1d", "1w", "1mo"})
PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_LIBRARY_ROOT = PROJECT_ROOT / "config" / "strategies" / "library"
LaneLoader = Callable[[str, str], Any]


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _batch_path(batch: str | Path, library_root: Path) -> Path:
    supplied = Path(batch)
    if supplied.is_file():
        return supplied.resolve()
    if supplied.is_absolute() or supplied.suffix.lower() == ".json":
        candidate = supplied
    else:
        candidate = library_root / supplied
        candidate = candidate.with_suffix(".json")
    candidate = candidate.resolve()
    if not supplied.is_absolute():
        root = library_root.resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise ValueError("batch name must stay below the strategy library") from exc
    if not candidate.is_file():
        raise FileNotFoundError(f"strategy batch not found: {candidate}")
    return candidate


def _batch_slug(batch_path: Path, library_root: Path) -> str:
    try:
        label = batch_path.resolve().relative_to(library_root.resolve()).with_suffix("").as_posix()
    except ValueError:
        label = batch_path.resolve().with_suffix("").as_posix()
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip("-.").lower()
    return slug or "batch"


def _load_batch(path: Path) -> list[StrategyDef]:
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, Mapping):
        raise ValueError("batch JSON must be an object")
    if "strategies" in raw:
        items = raw["strategies"]
        defaults = raw.get("defaults") or {}
        profiles = raw.get("exit_profiles") or {}
    else:
        item = dict(raw)
        profiles = item.pop("exit_profiles", {}) or {}
        items, defaults = [item], {}
    if not isinstance(items, list):
        raise ValueError("batch strategies must be a list")
    strategies: list[StrategyDef] = []
    for item in items:
        if not isinstance(item, Mapping):
            raise ValueError("every batch strategy must be an object")
        doc = normalize(item, defaults, profiles)
        entry_node, exit_node, needs = validate(doc)
        version = int(doc.get("version") or 1)
        definition_sha = sha(doc)
        strategies.append(StrategyDef(doc, str(path), str(path.parent), entry_node, exit_node,
                                      version, definition_sha, bool(doc.get("enabled", True)), needs, "Draft"))
    return strategies


def _symbols(strategy: StrategyDef, universe: Sequence[str] | None) -> list[str]:
    raw = (strategy.doc.get("applicability") or {}).get("symbols", "*")
    if isinstance(raw, str) and raw != "*":
        return [raw]
    if isinstance(raw, list) and raw:
        return [str(value) for value in raw]
    if universe:
        return [str(value) for value in universe]
    raise ValueError(f"strategy {strategy.id} has wildcard scope; a local universe is required")


def _unit(strategy: StrategyDef, symbol: str, timeframe: str) -> dict[str, Any]:
    return {"strategy_id": strategy.id, "version": strategy.version, "sha": strategy.sha256,
            "symbol": symbol, "timeframe": timeframe}


def _unit_key(unit: Mapping[str, Any]) -> str:
    return _canonical({key: unit[key] for key in ("strategy_id", "version", "sha", "symbol", "timeframe")})


def _read_checkpoint(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                rows.append(json.loads(line))
    return rows


def _atomic_checkpoint(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    payload = "".join(_canonical(row) + "\n" for row in rows)
    with temp.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)
    try:
        descriptor = os.open(path.parent, os.O_RDONLY)
    except OSError:  # Windows does not permit opening a directory this way.
        return
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _context(market: Any, timeframe: str) -> dsl.Context:
    session = np.asarray(market.session_id)
    minute = np.zeros(len(market), dtype=int)
    for index in range(1, len(minute)):
        minute[index] = 0 if session[index] != session[index - 1] else minute[index - 1] + 1
    return dsl.Context(timeframe, np.asarray(market.open), np.asarray(market.high), np.asarray(market.low),
                       np.asarray(market.close), np.asarray(market.volume), session,
                       np.asarray(market.end_ns), bool(market.intraday), minute_of_session=minute)


def _lane(value: Any, timeframe: str, buy_cost: float, sell_cost: float) -> LaneInputs:
    if isinstance(value, LaneInputs):
        return value
    if isinstance(value, Mapping):
        market = value.get("market")
        context = value.get("ctx") or value.get("context")
        buy = float(value.get("buy", buy_cost))
        sell = float(value.get("sell", sell_cost))
    else:
        market = getattr(value, "market", value)
        context = getattr(value, "ctx", None)
        costs = getattr(value, "costs", None)
        buy = float(getattr(costs, "buy", buy_cost))
        sell = float(getattr(costs, "sell", sell_cost))
    if market is None:
        raise ValueError("loader returned no lane market")
    context = context or _context(market, timeframe)
    return LaneInputs(context, market, buy, sell, bool(market.intraday), timeframe, 3)


def _segment(market: Any, run_date: date) -> tuple[int, int]:
    start_ns = int(datetime.combine(date(2026, 8, 14), time.min, timezone.utc).timestamp() * 1_000_000_000)
    end_ns = int(datetime.combine(run_date + timedelta(days=1), time.min, timezone.utc).timestamp() * 1_000_000_000)
    stamps = np.asarray(market.end_ns, dtype=np.int64)
    indices = np.nonzero((stamps >= start_ns) & (stamps < end_ns))[0]
    if not len(indices):
        raise ValueError("no local bars in the test window")
    return int(indices[0]), int(indices[-1]) + 1


def _trade_r(trade: Mapping[str, Any]) -> float:
    from .gate_stats import _trade_net_r

    return float(_trade_net_r(trade))


def _evaluate(strategy: StrategyDef, symbol: str, timeframe: str, lane: LaneInputs,
              run_date: date, samples: int, run_id: str) -> dict[str, Any]:
    segment = _segment(lane.market, run_date)
    policy = exit_for(strategy.doc["exit"], symbol, timeframe, strategy.id)
    evaluated = evaluate_entry_exit(strategy, lane.ctx, lane.market, segment, lane.buy, lane.sell,
                                    strategy.defaults(), exit_policy=policy)
    trades: list[dict[str, Any]] = []
    for source in evaluated.trades:
        trade = dict(source)
        trade["exit_time"] = datetime.fromtimestamp(
            int(lane.market.end_ns[int(trade["exit_index"])]) / 1_000_000_000, timezone.utc
        ).isoformat()
        trade["net_r"] = _trade_r(trade)
        trades.append(trade)
    values = np.asarray([trade["net_r"] for trade in trades], dtype=float)
    average_net_r = float(values.mean()) if len(values) else 0.0
    gains = float(values[values > 0].sum()) if len(values) else 0.0
    losses = float(-values[values < 0].sum()) if len(values) else 0.0
    profit_factor = gains / losses if losses else (math.inf if gains else 0.0)
    eligible = ~np.asarray(lane.market.no_signal[segment[0]:segment[1]], dtype=bool)
    signal_count = int((np.asarray(evaluated.signals[segment[0]:segment[1]], dtype=bool) & eligible).sum())
    windows = promotion_windows(run_date)
    hypothesis_id = _canonical({"strategy_id": strategy.id, "version": strategy.version,
                                "sha": strategy.sha256, "scope": symbol, "timeframe": timeframe,
                                "windows": windows})
    null = random_entry_p_value(hypothesis_id, lane.market, segment, policy, lane.buy, lane.sell,
                                short=strategy.direction == "short", signal_count=signal_count,
                                observed_average_net_r=average_net_r, exit_signals=evaluated.exit_signals,
                                samples=samples)
    economic = economic_gate(trade_count=len(trades), average_net_r=average_net_r,
                             profit_factor=profit_factor, trades=trades,
                             test_start=windows["test_start"], test_end=windows["test_end"])
    economic_doc = asdict(economic)
    metrics = {"trade_count": len(trades), "signal_count": signal_count,
               "average_net_r": average_net_r,
               "profit_factor": None if math.isinf(profit_factor) else profit_factor,
               "profit_factor_infinite": math.isinf(profit_factor),
               "economic_gate": economic_doc}
    return make_ledger_row(strategy_id=strategy.id, version=strategy.version, sha=strategy.sha256,
                           scope=symbol, timeframe=timeframe, run_date=run_date, p_value=null.p_value,
                           metrics=metrics, run_id=run_id,
                           tested_at=datetime.combine(run_date, time.min, timezone.utc))


def _strategy_summary(strategies: Sequence[StrategyDef], rows: Sequence[Mapping[str, Any]],
                      verdicts: Mapping[str, bool], windows: Mapping[str, str]) -> dict[str, Any]:
    output: dict[str, Any] = {}
    for strategy in strategies:
        units = []
        for row in rows:
            if row.get("strategy_id") != strategy.id or int(row.get("version", 0)) != strategy.version \
                    or row.get("sha") != strategy.sha256 or row.get("windows") != windows:
                continue
            economic = bool((row.get("metrics") or {}).get("economic_gate", {}).get("passed", False))
            bh = bool(verdicts.get(ledger_identity(row), False))
            units.append({"symbol": row.get("scope"), "timeframe": row.get("timeframe"),
                          "bh_verdict": bh, "economic_verdict": economic,
                          "recommended_backtested": bh and economic})
        output[strategy.id] = {
            "units": units,
            "bh_verdict": bool(units) and all(unit["bh_verdict"] for unit in units),
            "economic_verdict": bool(units) and all(unit["economic_verdict"] for unit in units),
            "recommended_backtested": bool(units) and all(unit["recommended_backtested"] for unit in units),
        }
    return output


def run_gate(batch: str | Path, app_home: str | Path, loader: LaneLoader, *, run_date: date | str | None = None,
             limit: int | None = None, samples: int = 1_000, library_root: str | Path | None = None,
             universe: Sequence[str] | None = None, buy_cost: float = 0.0, sell_cost: float = 0.0) -> dict[str, Any]:
    """Run or resume one batch. The returned recommendation never mutates strategy state."""
    if samples <= 0:
        raise ValueError("samples must be positive")
    if limit is not None and limit <= 0:
        raise ValueError("limit must be positive")
    day = date.fromisoformat(run_date) if isinstance(run_date, str) else (run_date or date.today())
    promotion_windows(day)  # validate the date before making any files
    root = Path(library_root) if library_root is not None else DEFAULT_LIBRARY_ROOT
    path = _batch_path(batch, root)
    strategies = _load_batch(path)
    slug = _batch_slug(path, root)
    checkpoint_path = Path(app_home) / "gate" / "runs" / slug / f"{day.isoformat()}.jsonl"
    checkpoint = _read_checkpoint(checkpoint_path)
    finished = {_unit_key(row): row for row in checkpoint}
    ledger = CampaignLedger(app_home)
    windows = promotion_windows(day)
    family_rows = ledger.rows(windows["test_start"])
    ledger_keys = {ledger_identity(row): row for row in family_rows}
    run_id = f"gate-{slug}-{day.isoformat()}"
    counts = {"done": 0, "skipped": 0, "failed": 0}
    processed = 0
    stop = False
    for strategy in strategies:
        for symbol in _symbols(strategy, universe):
            for timeframe in strategy.timeframes:
                unit = _unit(strategy, symbol, timeframe)
                key = _unit_key(unit)
                if key in finished and finished[key].get("status") != "failed":
                    continue  # failed units are retried on the next run
                if limit is not None and processed >= limit:
                    stop = True
                    break
                record = dict(unit)
                if timeframe in SKIPPED_TIMEFRAMES or timeframe not in SUPPORTED_TIMEFRAMES:
                    record.update(status="skipped", reason=f"unsupported gate timeframe: {timeframe}")
                    checkpoint.append(record)
                    _atomic_checkpoint(checkpoint_path, checkpoint)
                    finished[key] = record
                    counts["skipped"] += 1
                    processed += 1
                    continue
                identity_probe = {"strategy_id": strategy.id, "version": strategy.version,
                                  "sha": strategy.sha256, "scope": symbol, "timeframe": timeframe,
                                  "windows": windows}
                existing = ledger_keys.get(ledger_identity(identity_probe))
                if existing is not None:
                    record.update(status="done", ledger_identity=ledger_identity(existing), recovered=True)
                    checkpoint.append(record)
                    _atomic_checkpoint(checkpoint_path, checkpoint)
                    finished[key] = record
                    counts["done"] += 1
                    processed += 1
                    continue
                try:
                    lane = _lane(loader(symbol, timeframe), timeframe, buy_cost, sell_cost)
                    row = _evaluate(strategy, symbol, timeframe, lane, day, samples, run_id)
                    ledger.append(row)
                    ledger_keys[ledger_identity(row)] = row
                    family_rows.append(row)
                    record.update(status="done", ledger_identity=ledger_identity(row))
                    counts["done"] += 1
                except Exception as exc:
                    record.update(status="failed", reason=f"{type(exc).__name__}: {exc}")
                    counts["failed"] += 1
                checkpoint.append(record)
                _atomic_checkpoint(checkpoint_path, checkpoint)
                finished[key] = record
                processed += 1
            if stop:
                break
        if stop:
            break
    current_rows = ledger.rows(windows["test_start"])
    verdicts = ledger.verdicts(windows["test_start"])
    return {"batch": str(path), "run_date": day.isoformat(), "checkpoint": str(checkpoint_path),
            "units_done": counts["done"], "units_skipped": counts["skipped"],
            "units_failed": counts["failed"], "done": counts["done"], "skipped": counts["skipped"],
            "failed": counts["failed"], "limited": stop,
            "strategies": _strategy_summary(strategies, current_rows, verdicts, windows)}


class LocalLaneLoader:
    """Default loader: existing local ingest/lane readers only; it performs no network work."""

    def __init__(self, app: Any) -> None:
        from .ingest import Ingestor

        self.app = app
        self.ingestor = Ingestor(app.s, app.db)
        self._symbols: dict[str, Any] = {}

    def __call__(self, symbol: str, timeframe: str) -> Any:
        from .lanes import build_lane

        data = self._symbols.setdefault(symbol, self.ingestor.ingest(symbol))
        lane = build_lane(data, timeframe, self.app.s.section("costs"))
        if lane is None:
            raise ValueError(f"no local {timeframe} lane for {symbol}")
        return lane


def cmd_gate(args: Any) -> int:
    from .context import App
    from .ingest import list_symbols

    app = App(args.config, args.home, quiet=getattr(args, "quiet", False))
    try:
        local = list_symbols(app.s)["symbols"]
        summary = run_gate(args.batch, app.s.home, LocalLaneLoader(app), run_date=args.run_date,
                           limit=args.limit, samples=args.samples, universe=local)
        print(json.dumps(summary, indent=2, ensure_ascii=False), flush=True)
        return 1 if summary["units_failed"] else 0
    finally:
        app.close()


__all__ = ["LocalLaneLoader", "SUPPORTED_TIMEFRAMES", "cmd_gate", "run_gate"]

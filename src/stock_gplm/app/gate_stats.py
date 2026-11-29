"""Promotion statistics for the Backtested gate.

The calculations are deliberately independent of the strategy store and CLI.  A
caller supplies the already-loaded market lane and the writable application
home; this module neither loads provider data nor starts research work.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from .strategy_engine import Exit, simulate


DEVELOPMENT_END = date(2026, 8, 13)
TEST_START = date(2026, 8, 14)
BH_Q = 0.10
NULL_STRATEGIES = 1_000


def promotion_windows(run_date: date) -> dict[str, str]:
    """Return the frozen S33 development/test boundaries recorded on a result."""
    if run_date < TEST_START:
        raise ValueError("run_date must be on or after 2026-08-14")
    return {
        "development_end": DEVELOPMENT_END.isoformat(),
        "test_start": TEST_START.isoformat(),
        "test_end": run_date.isoformat(),
    }


def benjamini_hochberg(p_values: Sequence[float], q: float = BH_Q) -> tuple[bool, ...]:
    """Return BH rejections in the input order using the step-up procedure."""
    if not 0 < q < 1:
        raise ValueError("q must be between zero and one")
    values = tuple(float(p) for p in p_values)
    if any(not math.isfinite(p) or p < 0 or p > 1 for p in values):
        raise ValueError("p-values must be finite and between zero and one")
    m = len(values)
    if not m:
        return ()
    ranked = sorted(enumerate(values), key=lambda item: (item[1], item[0]))
    cutoff_rank = 0
    for rank, (_, p_value) in enumerate(ranked, start=1):
        if p_value <= q * rank / m:
            cutoff_rank = rank
    rejected = [False] * m
    for original_index, _ in ranked[:cutoff_rank]:
        rejected[original_index] = True
    return tuple(rejected)


def hypothesis_seed(strategy_id: str) -> int:
    """Stable seed derived only from the hypothesis id."""
    digest = hashlib.sha256(strategy_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=False)


def _trade_net_r(trade: Mapping[str, Any]) -> float:
    for field in ("net_r", "average_net_r", "r"):
        value = trade.get(field)
        if value is not None:
            return float(value)
    entry = trade.get("entry_price")
    stop = trade.get("stop")
    net_return = float(trade["net_return"])
    if entry is not None and stop is not None:
        risk_fraction = abs(float(entry) - float(stop)) / float(entry)
        if risk_fraction > 0:
            return net_return / risk_fraction
    # Some time/indicator exits have no initial stop.  Their return unit is the
    # only defined common unit, so callers should normally supply net_r.
    return net_return


@dataclass(frozen=True)
class NullTestResult:
    p_value: float
    seed: int
    observed_average_net_r: float
    null_average_net_r: tuple[float, ...]


def random_entry_p_value(
    hypothesis_id: str,
    market: Any,
    segment: tuple[int, int],
    exit_policy: Exit,
    buy_cost: float,
    sell_cost: float,
    *,
    short: bool,
    signal_count: int,
    observed_average_net_r: float,
    exit_signals: np.ndarray | None = None,
    samples: int = NULL_STRATEGIES,
) -> NullTestResult:
    """Compare a hypothesis with random entries of identical side/frequency/exit.

    Each null strategy selects ``signal_count`` signal bars from the same market
    segment and is evaluated by :func:`strategy_engine.simulate`.  The empirical
    test is one-sided and uses the standard +1/+1 correction.
    """
    if samples <= 0:
        raise ValueError("samples must be positive")
    if signal_count < 0:
        raise ValueError("signal_count must not be negative")
    start, end = segment
    candidates = np.arange(start, end, dtype=int)
    if hasattr(market, "no_signal"):
        candidates = candidates[~np.asarray(market.no_signal[start:end], dtype=bool)]
    if signal_count > len(candidates):
        raise ValueError("signal_count exceeds eligible bars in the test window")

    seed = hypothesis_seed(hypothesis_id)
    rng = np.random.default_rng(seed)
    empty_mask = np.zeros(len(market), dtype=bool)
    null_means: list[float] = []
    for _ in range(samples):
        fired = np.sort(rng.choice(candidates, size=signal_count, replace=False))
        trades = simulate(
            market,
            empty_mask,
            segment,
            exit_policy,
            buy_cost,
            sell_cost,
            short,
            exit_signals,
            independent=True,
            fired=fired,
        )
        values = [_trade_net_r(trade) for trade in trades]
        null_means.append(float(np.mean(values)) if values else -math.inf)
    exceedances = sum(value >= observed_average_net_r for value in null_means)
    p_value = (exceedances + 1) / (samples + 1)
    return NullTestResult(p_value, seed, float(observed_average_net_r), tuple(null_means))


def _as_utc(value: date | datetime | str, *, end_date: bool = False) -> datetime:
    date_only = False
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime.combine(value, time.min)
        date_only = True
    else:
        text = str(value)
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        date_only = len(text) == 10
    if end_date and date_only:
        parsed += timedelta(days=1)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def equal_time_part_averages(
    trades: Sequence[Mapping[str, Any]], test_start: date | datetime | str, test_end: date | datetime | str
) -> tuple[float | None, float | None, float | None]:
    """Average net R in three equal test-window parts split by elapsed time."""
    start = _as_utc(test_start)
    # A date-only run date means "through that date", so its exclusive bound
    # is midnight of the following day.  Datetimes remain exact bounds.
    end = _as_utc(test_end, end_date=True)
    if end <= start:
        raise ValueError("test_end must be after test_start")
    width = (end - start) / 3
    parts: list[list[float]] = [[], [], []]
    for trade in trades:
        raw_time = trade.get("exit_time", trade.get("timestamp", trade.get("time")))
        if raw_time is None:
            raise ValueError("every trade needs exit_time, timestamp, or time")
        stamp = _as_utc(raw_time)
        if stamp < start or stamp >= end:
            raise ValueError("trade timestamp is outside the test window")
        part = min(2, int((stamp - start) / width))
        parts[part].append(_trade_net_r(trade))
    return tuple(float(np.mean(values)) if values else None for values in parts)  # type: ignore[return-value]


@dataclass(frozen=True)
class EconomicGateResult:
    passed: bool
    trade_count_ok: bool
    average_net_r_ok: bool
    profit_factor_ok: bool
    time_parts_ok: bool
    positive_time_parts: int
    time_part_average_net_r: tuple[float | None, float | None, float | None]


def economic_gate(
    *,
    trade_count: int,
    average_net_r: float,
    profit_factor: float,
    trades: Sequence[Mapping[str, Any]],
    test_start: date | datetime | str,
    test_end: date | datetime | str,
) -> EconomicGateResult:
    """Apply every economic threshold from Promotion statistics."""
    part_averages = equal_time_part_averages(trades, test_start, test_end)
    positive_parts = sum(value is not None and value > 0 for value in part_averages)
    checks = (trade_count >= 30, average_net_r > 0, profit_factor >= 1.2, positive_parts >= 2)
    return EconomicGateResult(all(checks), *checks, positive_parts, part_averages)


def backtested_gate(statistical_passed: bool, economic: EconomicGateResult) -> bool:
    """A Backtested recommendation requires both independent gates."""
    return bool(statistical_passed and economic.passed)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def ledger_identity(row: Mapping[str, Any]) -> str:
    """Identity of a test; run id/time/metrics deliberately do not participate."""
    fields = ("strategy_id", "version", "sha", "scope", "timeframe", "windows")
    try:
        return _canonical({field: row[field] for field in fields})
    except KeyError as exc:
        raise ValueError(f"ledger row missing {exc.args[0]}") from exc


class CampaignLedger:
    """Append-only JSONL family stored below the writable application home."""

    def __init__(self, app_home: Path | str) -> None:
        self.path = Path(app_home) / "gate" / "campaign-ledger.jsonl"

    def rows(self, test_start: str | date = TEST_START) -> list[dict[str, Any]]:
        wanted = test_start.isoformat() if isinstance(test_start, date) else str(test_start)
        if not self.path.exists():
            return []
        rows: list[dict[str, Any]] = []
        with self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                row = json.loads(line)
                if row["windows"]["test_start"] == wanted:
                    rows.append(row)
        return rows

    def append(self, row: Mapping[str, Any]) -> bool:
        """Append a new immutable test, returning False for an exact re-test."""
        candidate = dict(row)
        identity = ledger_identity(candidate)
        existing = {ledger_identity(item) for item in self.rows(candidate["windows"]["test_start"])}
        if identity in existing:
            return False
        p_value = float(candidate.get("p_value", math.nan))
        if not math.isfinite(p_value) or not 0 <= p_value <= 1:
            raise ValueError("ledger row p_value must be between zero and one")
        for field in ("metrics", "run_id", "tested_at"):
            if field not in candidate:
                raise ValueError(f"ledger row missing {field}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = _canonical(candidate) + "\n"
        with self.path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        return True

    def append_many(self, rows: Sequence[Mapping[str, Any]]) -> int:
        return sum(self.append(row) for row in rows)

    def verdicts(self, test_start: str | date = TEST_START, q: float = BH_Q) -> dict[str, bool]:
        family = self.rows(test_start)
        decisions = benjamini_hochberg([float(row["p_value"]) for row in family], q)
        return {ledger_identity(row): decision for row, decision in zip(family, decisions, strict=True)}

    def backtested_gate(self, row: Mapping[str, Any], economic: EconomicGateResult) -> bool:
        """Combine this ledger's current cumulative BH verdict with economics."""
        key = ledger_identity(row)
        statistical_passed = self.verdicts(row["windows"]["test_start"]).get(key, False)
        return backtested_gate(statistical_passed, economic)


def make_ledger_row(
    *,
    strategy_id: str,
    version: str | int,
    sha: str,
    scope: Any,
    timeframe: str,
    run_date: date,
    p_value: float,
    metrics: Mapping[str, Any],
    run_id: str,
    tested_at: datetime,
) -> dict[str, Any]:
    """Build the complete, UTF-8 JSON-safe row recorded for every result."""
    return {
        "strategy_id": strategy_id,
        "version": version,
        "sha": sha,
        "scope": scope,
        "timeframe": timeframe,
        "windows": promotion_windows(run_date),
        "p_value": float(p_value),
        "metrics": dict(metrics),
        "run_id": run_id,
        "tested_at": _as_utc(tested_at).isoformat(),
    }


__all__ = [
    "BH_Q", "NULL_STRATEGIES", "CampaignLedger", "EconomicGateResult", "NullTestResult",
    "backtested_gate", "benjamini_hochberg", "economic_gate", "equal_time_part_averages",
    "hypothesis_seed", "ledger_identity", "make_ledger_row", "promotion_windows", "random_entry_p_value",
]

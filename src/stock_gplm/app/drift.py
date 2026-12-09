"""Paper-trade drift monitoring without changing strategy lifecycle state.

Notifier and API code must call ``alerts_muted`` before pushing a phone note.
The engine and paper tracker must not use this flag: an Active strategy under
drift remains Active, evaluated, and paper-traded.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from typing import Any

import numpy as np

from .eventlog import Event, EventLog


MIN_CLOSED_TRADES = 20
WINDOW_SIZE = 30
DEFAULT_RESAMPLES = 1_000
DEFAULT_SEED = 27
LOWER_PERCENTILE = 5.0


@dataclass(frozen=True, slots=True)
class DriftResult:
    """Result of evaluating the newest closed paper-trade window."""

    closed_trades: int
    window_trades: int
    average_net_r: float | None
    lower_threshold: float | None
    alerts_muted: bool
    event: str | None = None


def bootstrap_lower_threshold(
    backtest_trades: Sequence[float | Mapping[str, Any]],
    sample_size: int,
    *,
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = DEFAULT_SEED,
) -> float:
    """Return the fixed-seed lower fifth percentile of bootstrapped mean net R."""

    if sample_size <= 0:
        raise ValueError("sample_size must be positive")
    if resamples <= 0:
        raise ValueError("resamples must be positive")
    values = np.asarray([_net_r(item) for item in backtest_trades], dtype=float)
    if values.size == 0:
        raise ValueError("backtest_trades must contain at least one trade")
    if not np.isfinite(values).all():
        raise ValueError("backtest net R values must be finite")
    rng = np.random.default_rng(seed)
    samples = rng.choice(values, size=(resamples, sample_size), replace=True)
    return float(np.percentile(samples.mean(axis=1), LOWER_PERCENTILE))


def evaluate_drift(
    event_log: EventLog,
    strategy_id: str,
    version: str,
    backtest_trades: Sequence[float | Mapping[str, Any]],
    *,
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = DEFAULT_SEED,
) -> DriftResult:
    """Evaluate closed paper outcomes and record mute/recovery-proposal events.

    This function deliberately never calls the S05 lifecycle state machine.
    """

    outcomes = _outcomes(event_log, strategy_id, version)
    count = len(outcomes)
    muted = alerts_muted(event_log, strategy_id, version)
    if count < MIN_CLOSED_TRADES:
        return DriftResult(count, count, None, None, muted)

    window = outcomes[-WINDOW_SIZE:]
    average = float(np.mean([item[1] for item in window]))
    threshold = bootstrap_lower_threshold(
        backtest_trades, len(window), resamples=resamples, seed=seed
    )
    status = _latest_status(event_log, strategy_id, version)

    if not muted and average < threshold:
        latest_outcome_seq = outcomes[-1][0]
        _record_status(
            event_log,
            strategy_id,
            version,
            action="muted",
            muted=True,
            outcome_seq=latest_outcome_seq,
            average_net_r=average,
            lower_threshold=threshold,
        )
        return DriftResult(count, len(window), average, threshold, True, "muted")

    if muted and status is not None and status[1].get("action") != "recovery_proposed":
        muted_at = int(status[1].get("muted_at_outcome_seq", status[1].get("outcome_seq", 0)))
        if _consecutive_inside_band(
            outcomes,
            muted_at,
            backtest_trades,
            resamples=resamples,
            seed=seed,
        ) >= MIN_CLOSED_TRADES:
            _record_status(
                event_log,
                strategy_id,
                version,
                action="recovery_proposed",
                muted=True,
                outcome_seq=outcomes[-1][0],
                muted_at_outcome_seq=muted_at,
                average_net_r=average,
                lower_threshold=threshold,
            )
            return DriftResult(
                count, len(window), average, threshold, True, "recovery_proposed"
            )

    return DriftResult(count, len(window), average, threshold, muted)


def alerts_muted(event_log: EventLog, strategy_id: str, version: str) -> bool:
    """Return whether phone alerts are muted for one strategy version.

    Call this from the notifier/API immediately before publishing a note.  Do
    not use it to gate evaluation, alert creation, or paper tracking.
    """

    status = _latest_status(event_log, strategy_id, version)
    return bool(status is not None and status[1].get("muted", False))


def approve_recovery(
    event_log: EventLog,
    strategy_id: str,
    version: str,
    *,
    actor: str,
    reason: str,
) -> bool:
    """Clear an alert mute after an owner-approved recovery proposal."""

    if actor.strip().casefold() != "owner":
        raise PermissionError("drift recovery approval requires actor='owner'")
    if not reason.strip():
        raise ValueError("drift recovery approval requires a reason")
    status = _latest_status(event_log, strategy_id, version)
    if status is None or not status[1].get("muted", False):
        return False
    if status[1].get("action") != "recovery_proposed":
        raise ValueError("drift recovery has not been proposed")
    _record_status(
        event_log,
        strategy_id,
        version,
        action="owner_cleared",
        muted=False,
        outcome_seq=int(status[1].get("outcome_seq", 0)),
        actor="owner",
        reason=reason.strip(),
    )
    return True


def _consecutive_inside_band(
    outcomes: Sequence[tuple[int, float]],
    muted_at: int,
    backtest_trades: Sequence[float | Mapping[str, Any]],
    *,
    resamples: int,
    seed: int,
) -> int:
    consecutive = 0
    for index, (seq, _value) in enumerate(outcomes):
        if seq <= muted_at:
            continue
        prefix = outcomes[: index + 1]
        if len(prefix) < MIN_CLOSED_TRADES:
            continue
        window = prefix[-WINDOW_SIZE:]
        average = float(np.mean([item[1] for item in window]))
        threshold = bootstrap_lower_threshold(
            backtest_trades, len(window), resamples=resamples, seed=seed
        )
        consecutive = consecutive + 1 if average >= threshold else 0
    return consecutive


def _outcomes(event_log: EventLog, strategy_id: str, version: str) -> list[tuple[int, float]]:
    matches: list[tuple[int, float]] = []
    for event in _events_of(event_log, "outcome"):
        if event.kind != "outcome":
            continue
        payload = event.payload.get("payload")
        if not isinstance(payload, Mapping):
            continue
        if str(payload.get("strategy_id", "")) != strategy_id:
            continue
        if str(payload.get("strategy_version", "")) != version:
            continue
        value = payload.get("r_multiple")
        if value is None:
            continue
        number = float(value)
        if math.isfinite(number):
            matches.append((event.seq, number))
    return matches


def _events_of(event_log: Any, kind: str) -> list[Event]:
    """Read only one event kind (indexed); never scan the whole ledger on a request path."""

    by_kind = getattr(event_log, "by_kind", None)
    if callable(by_kind):
        return list(by_kind((kind,)))
    return [event for event in event_log.tail(0) if event.kind == kind]


def _latest_status(
    event_log: EventLog, strategy_id: str, version: str
) -> tuple[Event, Mapping[str, Any]] | None:
    latest: tuple[Event, Mapping[str, Any]] | None = None
    for event in _events_of(event_log, "note"):
        if event.kind != "note":
            continue
        payload = event.payload.get("payload")
        if not isinstance(payload, Mapping) or payload.get("record_type") != "drift_status":
            continue
        if (str(payload.get("strategy_id", "")), str(payload.get("strategy_version", ""))) == (
            strategy_id,
            version,
        ):
            latest = (event, payload)
    return latest


def _record_status(
    event_log: EventLog,
    strategy_id: str,
    version: str,
    *,
    action: str,
    muted: bool,
    outcome_seq: int,
    **values: Any,
) -> None:
    payload = {
        "record_type": "drift_status",
        "action": action,
        "strategy_id": strategy_id,
        "strategy_version": version,
        "muted": muted,
        "outcome_seq": outcome_seq,
        **values,
    }
    key = f"drift|{strategy_id}|{version}|{action}|{outcome_seq}"
    event_log.append_note(key, payload)


def _net_r(trade: float | Mapping[str, Any]) -> float:
    if isinstance(trade, Mapping):
        for name in ("r_multiple", "net_r", "net_r_multiple"):
            if name in trade:
                return float(trade[name])
        raise ValueError("backtest trade has no net R value")
    return float(trade)


__all__ = [
    "DEFAULT_RESAMPLES",
    "DEFAULT_SEED",
    "DriftResult",
    "alerts_muted",
    "approve_recovery",
    "bootstrap_lower_threshold",
    "evaluate_drift",
]

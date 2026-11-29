"""Pure strategy lifecycle recommendations from recorded promotion evidence.

Recommendations are deliberately separate from lifecycle mutation.  The API is
the only caller that may turn a badge into a confirmed ``StrategyLibrary``
transition.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping


SHADOW_MIN_PAPER_TRADES = 20
SHADOW_MIN_SESSIONS = 15
BADGES = ("Promote", "Keep", "Pause", "Retire")


@dataclass(frozen=True, slots=True)
class Recommendation:
    strategy_id: str
    version: int
    source_stage: str
    badge: str
    target_state: str | None
    reasons: tuple[str, ...]
    evidence: Mapping[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "version": self.version,
            "source_stage": self.source_stage,
            "badge": self.badge,
            "target_state": self.target_state,
            "reasons": list(self.reasons),
            "evidence": dict(self.evidence),
        }


def recommend(evidence: Mapping[str, Any]) -> Recommendation:
    """Return exactly one lifecycle badge without changing any stored state.

    The caller supplies the campaign-wide BH verdict and economic verdict, not
    a batch-local p-value.  Shadow evidence supplies the already-computed paper
    range verdict and daily live/replay equality verdict.
    """

    strategy_id = str(evidence.get("strategy_id", evidence.get("id", ""))).strip()
    if not strategy_id:
        raise ValueError("strategy_id is required")
    version = int(evidence.get("version", 1))
    state = str(evidence.get("state", evidence.get("source_stage", "Draft")))
    if version < 1:
        raise ValueError("version must be positive")

    metrics = _display_evidence(evidence)
    if state == "Retired":
        return _result(strategy_id, version, state, "Keep", None,
                       "The strategy is retired; only the owner may return it to Backtested.", metrics=metrics)

    if state in {"Draft", "Backtested"}:
        complete = _bool(evidence, "gate_complete", default=None)
        bh = _bool(evidence, "bh_verdict", "statistical_passed", "null_test_passed", default=None)
        economic = _economic_verdict(evidence)
        complete = (bh is not None and economic is not None) if complete is None else complete
        if not complete or bh is None or economic is None:
            return _result(strategy_id, version, state, "Keep", None,
                           "The campaign-wide backtest evidence is not complete yet.", metrics=metrics)
        if bh and economic:
            target = "Backtested" if state == "Draft" else "Shadow"
            return _result(
                strategy_id, version, state, "Promote", target,
                "The campaign-ledger Benjamini-Hochberg verdict passes.",
                "The economic gate passes after costs.",
                metrics=metrics,
            )
        failed = []
        if not bh:
            failed.append("The campaign-ledger Benjamini-Hochberg verdict fails.")
        if not economic:
            failed.append("The economic gate fails after costs.")
        failed.append("The completed backtest does not qualify for the next stage.")
        return _result(strategy_id, version, state, "Retire", "Retired", *failed, metrics=metrics)

    drift_bad = _drift_bad(evidence)
    if state == "Active":
        if drift_bad:
            return _result(strategy_id, version, state, "Pause", "Paused",
                           "Live paper results are outside the expected range, so alerts must pause.", metrics=metrics)
        return _result(strategy_id, version, state, "Keep", None,
                       "Live paper results remain inside the expected range.", metrics=metrics)

    if state == "Shadow":
        if drift_bad:
            return _result(strategy_id, version, state, "Pause", "Paused",
                           "Shadow paper results are outside the expected range.", metrics=metrics)
        trades = _integer(evidence, "paper_trades", "paper_trade_count", "closed_trades")
        sessions = _integer(evidence, "paper_sessions", "session_count", "sessions")
        exposure_ok = trades >= SHADOW_MIN_PAPER_TRADES or sessions >= SHADOW_MIN_SESSIONS
        parity = _bool(evidence, "daily_replay_equal", "replay_matches", "live_replay_equal", default=False)
        inside = _bool(evidence, "paper_inside_expected_range", "within_expected_range", default=False)
        if exposure_ok and parity and inside:
            basis = (f"{trades} paper trades" if trades >= SHADOW_MIN_PAPER_TRADES
                     else f"{sessions} paper sessions")
            return _result(
                strategy_id, version, state, "Promote", "Active",
                f"Shadow has the required exposure ({basis}).",
                "Live signals matched replay every day.",
                "Paper results are inside the backtest's expected range.",
                metrics=metrics,
            )
        reasons = []
        if not exposure_ok:
            reasons.append(
                f"Shadow needs {SHADOW_MIN_PAPER_TRADES} paper trades or {SHADOW_MIN_SESSIONS} sessions."
            )
        if not parity:
            reasons.append("Daily live/replay equality is not yet established.")
        if not inside:
            reasons.append("Paper results are not yet established inside the expected range.")
        return _result(strategy_id, version, state, "Keep", None, *reasons, metrics=metrics)

    return _result(strategy_id, version, state, "Keep", None,
                   f"No automatic recommendation changes a strategy in {state} state.", metrics=metrics)


def recommend_all(evidence_rows: Iterable[Mapping[str, Any]]) -> list[Recommendation]:
    """Recommend independently for each supplied strategy evidence row."""

    return [recommend(row) for row in evidence_rows]


def _result(
    strategy_id: str,
    version: int,
    stage: str,
    badge: str,
    target: str | None,
    *reasons: str,
    metrics: Mapping[str, Any],
) -> Recommendation:
    if badge not in BADGES:
        raise ValueError(f"unknown recommendation badge {badge!r}")
    return Recommendation(strategy_id, version, stage, badge, target, tuple(reasons), metrics)


def _display_evidence(evidence: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "trades": evidence.get("trades", evidence.get("trade_count", evidence.get("paper_trades"))),
        "average_net_r": evidence.get("average_net_r"),
        "profit_factor": evidence.get("profit_factor"),
        "null_test_result": evidence.get(
            "null_test_result", evidence.get("bh_verdict", evidence.get("statistical_passed"))
        ),
        "source_stage": evidence.get("state", evidence.get("source_stage", "Draft")),
    }


def _economic_verdict(evidence: Mapping[str, Any]) -> bool | None:
    direct = _bool(evidence, "economic_verdict", "economic_passed", default=None)
    if direct is not None:
        return direct
    gate = evidence.get("economic_gate")
    if isinstance(gate, Mapping) and "passed" in gate:
        return bool(gate["passed"])
    return None


def _drift_bad(evidence: Mapping[str, Any]) -> bool:
    if _bool(evidence, "drift_alerts_muted", "alerts_muted", default=False):
        return True
    state = str(evidence.get("drift_state", "")).casefold()
    if state in {"muted", "out_of_range", "paused"}:
        return True
    inside = _bool(evidence, "paper_inside_expected_range", "within_expected_range", default=None)
    return inside is False


def _bool(evidence: Mapping[str, Any], *names: str, default: bool | None) -> bool | None:
    for name in names:
        if name in evidence and evidence[name] is not None:
            return bool(evidence[name])
    return default


def _integer(evidence: Mapping[str, Any], *names: str) -> int:
    for name in names:
        if evidence.get(name) is not None:
            return max(0, int(evidence[name]))
    return 0


__all__ = [
    "BADGES",
    "SHADOW_MIN_PAPER_TRADES",
    "SHADOW_MIN_SESSIONS",
    "Recommendation",
    "recommend",
    "recommend_all",
]

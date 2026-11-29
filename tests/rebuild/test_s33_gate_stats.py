from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import numpy as np

from stock_gplm.app import gate_stats


def _row(number: int, p_value: float, *, strategy_id: str | None = None) -> dict:
    return gate_stats.make_ledger_row(
        strategy_id=strategy_id or f"s{number}", version=1, sha=f"sha{number}", scope=["NIFTY200"],
        timeframe="15m", run_date=date(2026, 11, 29), p_value=p_value,
        metrics={"trades": 30, "average_net_r": 0.1, "profit_factor": 1.3}, run_id="run-1",
        tested_at=datetime(2026, 11, 29, number % 24, tzinfo=timezone.utc),
    )


def test_bh_matches_hand_checked_example() -> None:
    assert gate_stats.benjamini_hochberg([0.01, 0.04, 0.03, 0.20]) == (True, True, True, False)


def test_cumulative_family_is_batch_invariant_and_junk_cannot_help(tmp_path) -> None:
    rows = [_row(1, 0.015), _row(2, 0.04), _row(3, 0.8)]
    all_at_once = gate_stats.CampaignLedger(tmp_path / "one")
    split = gate_stats.CampaignLedger(tmp_path / "two")
    assert all_at_once.append_many(rows) == 3
    assert split.append_many(rows[:1]) == 1
    assert split.append_many(rows[1:]) == 2
    assert all_at_once.verdicts() == split.verdicts()

    borderline = gate_stats.CampaignLedger(tmp_path / "borderline")
    target = _row(10, 0.04, strategy_id="borderline")
    assert borderline.append(target)
    target_key = gate_stats.ledger_identity(target)
    assert borderline.verdicts()[target_key]
    borderline.append_many([_row(20 + i, 0.9) for i in range(20)])
    assert not borderline.verdicts()[target_key]


class _Market:
    def __init__(self, values: np.ndarray) -> None:
        self.values = values
        self.no_signal = np.zeros(len(values), dtype=bool)

    def __len__(self) -> int:
        return len(self.values)


def test_random_entry_null_is_deterministic_and_distinguishes_edge_from_noise(monkeypatch) -> None:
    rng = np.random.default_rng(44)
    market = _Market(rng.normal(0, 0.2, 240))

    def synthetic_simulate(market, mask, segment, policy, buy, sell, short, xmask, **kwargs):
        return [{"net_r": float(market.values[index])} for index in kwargs["fired"]]

    monkeypatch.setattr(gate_stats, "simulate", synthetic_simulate)
    args = ("edge-1", market, (0, len(market)), object(), 0.0, 0.0)
    first = gate_stats.random_entry_p_value(
        *args, short=False, signal_count=20, observed_average_net_r=0.35, samples=1_000
    )
    second = gate_stats.random_entry_p_value(
        *args, short=False, signal_count=20, observed_average_net_r=0.35, samples=1_000
    )
    noise = gate_stats.random_entry_p_value(
        "noise-1", market, (0, len(market)), object(), 0.0, 0.0,
        short=False, signal_count=20, observed_average_net_r=0.0, samples=1_000,
    )
    assert first == second
    assert first.p_value <= 0.01
    assert 0.35 <= noise.p_value <= 0.65


def _trades(part_values: tuple[float, float, float]) -> list[dict]:
    start = datetime(2026, 8, 14, tzinfo=timezone.utc)
    trades = []
    for part, value in enumerate(part_values):
        for offset in range(10):
            trades.append({"exit_time": start + timedelta(days=part * 30 + offset), "net_r": value})
    return trades


def _economic(**changes):
    inputs = {
        "trade_count": 30, "average_net_r": 0.1, "profit_factor": 1.2,
        "trades": _trades((0.2, 0.1, -0.1)), "test_start": "2026-08-14",
        "test_end": "2026-11-12",
    }
    inputs.update(changes)
    return gate_stats.economic_gate(**inputs)


def test_each_economic_threshold_fails_on_its_own() -> None:
    assert _economic().passed
    cases = (
        (_economic(trade_count=29), "trade_count_ok"),
        (_economic(average_net_r=0.0), "average_net_r_ok"),
        (_economic(profit_factor=1.19), "profit_factor_ok"),
        (_economic(trades=_trades((0.2, -0.1, -0.1))), "time_parts_ok"),
    )
    for result, failed_field in cases:
        assert not result.passed
        checks = {name: getattr(result, name) for name in
                  ("trade_count_ok", "average_net_r_ok", "profit_factor_ok", "time_parts_ok")}
        assert checks[failed_field] is False
        assert sum(checks.values()) == 3


def test_both_gates_must_pass(tmp_path) -> None:
    economic = _economic()
    assert gate_stats.backtested_gate(True, economic)
    assert not gate_stats.backtested_gate(False, economic)
    assert not gate_stats.backtested_gate(True, _economic(trade_count=29))
    ledger = gate_stats.CampaignLedger(tmp_path)
    accepted = _row(1, 0.01)
    rejected = _row(2, 0.9)
    ledger.append_many([accepted, rejected])
    assert ledger.backtested_gate(accepted, economic)
    assert not ledger.backtested_gate(rejected, economic)
    assert not ledger.backtested_gate(accepted, _economic(trade_count=29))


def test_duplicate_retest_adds_no_row(tmp_path) -> None:
    ledger = gate_stats.CampaignLedger(tmp_path)
    original = _row(1, 0.01)
    duplicate = dict(original, p_value=0.99, run_id="later-run")
    assert ledger.append(original)
    assert not ledger.append(duplicate)
    assert ledger.rows() == [original]
    assert ledger.path.read_text(encoding="utf-8").count("\n") == 1

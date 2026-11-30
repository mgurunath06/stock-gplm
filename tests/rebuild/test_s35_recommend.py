from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from stock_gplm.app.api.handlers import ApiContext, handle
from stock_gplm.app.api.worker import ApiWorker
from stock_gplm.app.recommend import recommend
from stock_gplm.app.strategy_library import StrategyConfigError, StrategyLibrary


class _TokenStore:
    def verify_identity(self, token: str) -> str | None:
        return "device-1" if token == "valid" else None


class _Log:
    def __init__(self) -> None:
        self.events: list[SimpleNamespace] = []

    def tail(self, since: int = 0, *, limit: int | None = None):
        rows = [event for event in self.events if event.seq > since]
        return rows if limit is None else rows[:limit]

    def _append_event(self, kind: str, payload):
        event = SimpleNamespace(
            seq=len(self.events) + 1,
            kind=kind,
            created_at=datetime.now(timezone.utc).isoformat(),
            payload=dict(payload),
        )
        self.events.append(event)
        return event.seq

    def append_note(self, key: str, payload):
        if any(event.kind == "note" and event.payload.get("key") == key for event in self.events):
            return None
        return self._append_event("note", {"key": key, "payload": dict(payload)})


class _Notifier:
    def __init__(self) -> None:
        self.published = []

    def publish(self, payload) -> bool:
        self.published.append(dict(payload))
        return True


def _library(tmp_path: Path) -> StrategyLibrary:
    root = tmp_path / "shipped"
    writable = tmp_path / "strategy-library"
    root.mkdir()
    (root / "fixture.json").write_text(json.dumps({
        "contract": "stock-gplm.strategy-def.v1",
        "id": "fixture",
        "name": "Fixture",
        "origin": "USER_DEFINED",
        "entry": "close > open",
        "exit": {"max_hold_bars": 2},
        "applicability": {"symbols": ["RELIANCE"], "timeframes": ["1m"]},
    }), encoding="utf-8")
    library = StrategyLibrary([root], writable)
    library.load()
    return library


@pytest.mark.parametrize(("evidence", "badge"), [
    ({"strategy_id": "a", "state": "Backtested", "bh_verdict": True,
      "economic_verdict": True, "gate_complete": True}, "Promote"),
    ({"strategy_id": "b", "state": "Shadow", "paper_trades": 5,
      "daily_replay_equal": True, "paper_inside_expected_range": True}, "Keep"),
    ({"strategy_id": "c", "state": "Active", "drift_alerts_muted": True}, "Pause"),
    ({"strategy_id": "d", "state": "Draft", "bh_verdict": False,
      "economic_verdict": False, "gate_complete": True}, "Retire"),
])
def test_each_badge_from_fixture_evidence(evidence, badge):
    result = recommend(evidence)
    assert result.badge == badge
    assert result.reasons


def test_illegal_transition_is_refused(tmp_path):
    library = _library(tmp_path)
    with pytest.raises(StrategyConfigError, match="illegal strategy transition"):
        library.transition("fixture", "Active", effective_from_bar="2026-11-30T09:16+05:30",
                           actor="recommender", reason="fixture")


def test_api_confirmation_applies_recommendation_with_history_and_audit(tmp_path):
    library = _library(tmp_path)
    library.transition("fixture", "Backtested", effective_from_bar="2026-11-30T09:16+05:30",
                       actor="owner", reason="gate passed")
    log = _Log()
    context = ApiContext(
        log, library, _TokenStore(),
        clock=lambda: datetime(2026, 11, 30, 4, 0, tzinfo=timezone.utc),
        recommendation_provider=lambda: [{
            "strategy_id": "fixture", "version": 1, "state": "Backtested",
            "gate_complete": True, "bh_verdict": True, "economic_verdict": True,
            "trade_count": 30, "average_net_r": 0.2, "profit_factor": 1.4,
        }],
    )
    auth = {"Authorization": "Bearer valid", "Idempotency-Key": "apply-fixture"}

    status, _headers, raw = handle({"method": "POST", "path": "/api/v1/recommendations/fixture/apply",
                                    "headers": auth, "body": {"reason": "owner accepts evidence"}}, context)
    assert status == 202
    confirmation = json.loads(raw)
    assert library.versions_of("fixture")[0].state == "Backtested"

    status, _headers, raw = handle({
        "method": "POST",
        "path": f"/api/v1/confirmations/{confirmation['confirmation_id']}/confirm",
        "headers": {"Authorization": "Bearer valid", "Idempotency-Key": "confirm-fixture"},
    }, context)
    assert status == 200, json.loads(raw)
    assert library.versions_of("fixture")[0].state == "Shadow"
    history = library.state()["strategies"]["fixture"]["transitions"]
    assert history[-1]["actor"] == "recommender"
    assert history[-1]["to_state"] == "Shadow"
    assert any(event.kind == "audit" and event.payload.get("result") == "confirmed" for event in log.events)


def test_recommendations_read_route_rejects_post(tmp_path):
    context = ApiContext(_Log(), _library(tmp_path), _TokenStore(), recommendation_provider=lambda: [])
    status, headers, _raw = handle({"method": "POST", "path": "/api/v1/recommendations",
                                    "headers": {"Authorization": "Bearer valid"}}, context)
    assert status == 405
    assert headers["Allow"] == "GET"


def test_shadow_strategy_never_pushes(tmp_path):
    log = _Log()
    log.append_note("shadow-note", {
        "strategy_id": "fixture",
        "strategy_version": "1",
        "strategy_state": "Shadow",
        "title": "Shadow signal",
        "message": "must stay local",
    })
    notifier = _Notifier()
    worker = ApiWorker(log, tmp_path / "cursor.json", notifier)

    result = worker.process_once()

    assert result["published"] == 0
    assert notifier.published == []

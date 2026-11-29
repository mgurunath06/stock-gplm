"""Build a traceable inventory of strategy definitions and research candidates."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Iterable


APP = Path(__file__).resolve().parents[1]
PROJECT = APP.parent
OUTPUT = APP / "docs" / "strategy-inventory-2026-11-25.csv"


def load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None


def strategy_items(value: Any) -> Iterable[dict[str, Any]]:
    if isinstance(value, dict):
        if isinstance(value.get("strategies"), list):
            yield from (x for x in value["strategies"] if isinstance(x, dict))
        elif isinstance(value.get("strategy"), dict):
            item = dict(value["strategy"])
            item.setdefault("entry", value.get("entry"))
            item.setdefault("direction", value.get("direction"))
            yield item
        elif value.get("entry") and (value.get("id") or value.get("name")):
            yield value
        elif isinstance(value.get("candidates"), list):
            yield from (x for x in value["candidates"] if isinstance(x, dict))
    elif isinstance(value, list):
        yield from (x for x in value if isinstance(x, dict))


def metric(item: dict[str, Any], name: str) -> Any:
    evidence = item.get("evidence_tuning") or {}
    confirm = evidence.get("confirm") or {}
    return confirm.get(name, "")


def row(item: dict[str, Any], classification: str, source: Path) -> dict[str, Any]:
    applicability = item.get("applicability") or {}
    timeframes = applicability.get("timeframes") or item.get("timeframes") or []
    if isinstance(timeframes, str):
        timeframes = [timeframes]
    sid = item.get("id") or item.get("strategy_id") or item.get("candidate_id") or ""
    confirm_trades = metric(item, "trades")
    confirm_pf = metric(item, "pf_w")
    return {
        "evidence_level": (
            "DEVELOPMENT_CONFIRMATION" if confirm_trades != "" and confirm_pf != "" else "UNRANKED"
        ),
        "classification": classification,
        "id": sid,
        "name": item.get("name") or item.get("strategy_name") or sid,
        "direction": item.get("direction") or item.get("side") or "",
        "timeframes": ",".join(str(x) for x in timeframes),
        "bucket": (item.get("evidence_tuning") or {}).get("bucket", ""),
        "confirm_trades": confirm_trades,
        "confirm_win_weighted": metric(item, "win_w"),
        "confirm_pf_weighted": confirm_pf,
        "confirm_avg_weighted": metric(item, "avg_w"),
        "source": str(source.relative_to(PROJECT)),
    }


def main() -> int:
    rows: list[dict[str, Any]] = []
    roots = [
        (APP / "config/strategies/library", "ACTIVE_DEFINITION"),
        (APP / "config/strategies/parked", "PARKED_DEFINITION"),
        (APP / "config/strategies/examples", "EXAMPLE_DEFINITION"),
        (APP / "config/app/strategies", "LEGACY_APP_DEFINITION"),
        (APP / "config/v1/strategies", "LEGACY_V1_DEFINITION"),
    ]
    definition_sources: set[Path] = set()
    for root, classification in roots:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*.json")) + sorted(root.rglob("*.yaml")):
            if path.suffix == ".yaml":
                rows.append(
                    {
                        "evidence_level": "UNRANKED",
                        "classification": classification,
                        "id": path.stem,
                        "name": path.stem,
                        "direction": "",
                        "timeframes": "",
                        "bucket": "",
                        "confirm_trades": "",
                        "confirm_win_weighted": "",
                        "confirm_pf_weighted": "",
                        "confirm_avg_weighted": "",
                        "source": str(path.relative_to(PROJECT)),
                    }
                )
                continue
            definition_sources.add(path.resolve())
            for item in strategy_items(load_json(path)):
                rows.append(row(item, classification, path))

    candidate_roots = [APP / "var", PROJECT / "state", PROJECT / "state-long"]
    for root in candidate_roots:
        if not root.exists():
            continue
        for path in root.rglob("candidates.json"):
            text = str(path).lower()
            if "\\verify\\" in text or path.resolve() in definition_sources:
                continue
            value = load_json(path)
            for item in strategy_items(value):
                rows.append(row(item, "RESEARCH_CANDIDATE", path))

    fields = list(rows[0])
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    with OUTPUT.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(sorted(rows, key=sort_key))
    print(f"wrote {len(rows)} rows to {OUTPUT}")
    return 0


def sort_key(item: dict[str, Any]) -> tuple[Any, ...]:
    measured = item["evidence_level"] == "DEVELOPMENT_CONFIRMATION"
    try:
        pf = float(item["confirm_pf_weighted"])
    except (TypeError, ValueError):
        pf = -1.0
    order = {
        "RESEARCH_CANDIDATE": 0,
        "ACTIVE_DEFINITION": 1,
        "PARKED_DEFINITION": 2,
        "EXAMPLE_DEFINITION": 3,
        "LEGACY_APP_DEFINITION": 4,
        "LEGACY_V1_DEFINITION": 5,
    }
    return (0 if measured else 1, -pf, order.get(item["classification"], 9), item["id"], item["source"])


if __name__ == "__main__":
    raise SystemExit(main())

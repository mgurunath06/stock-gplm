"""Pure request handlers for the S28 read-only API."""
from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from ..drift import alerts_muted
from ..eventlog import Event, EventLog
from ..strategy_library import StrategyLibrary
from .auth import TokenStore


IST = ZoneInfo("Asia/Kolkata")
JSON_HEADERS = {"Content-Type": "application/json; charset=utf-8"}
_STOCK_PATH = re.compile(r"^/api/v1/stocks/([^/]+)$")


@dataclass(slots=True)
class ApiContext:
    event_log: EventLog
    strategy_library: StrategyLibrary
    token_store: TokenStore
    today: date | None = None


Response = tuple[int, dict[str, str], bytes | Iterable[bytes]]


def handle(request: Mapping[str, Any], context: ApiContext) -> Response:
    """Dispatch one request mapping without opening a socket."""

    method = str(request.get("method", "GET")).upper()
    target = str(request.get("path", "/"))
    parsed = urlsplit(target)
    path = parsed.path
    query = _query(request.get("query"), parsed.query)
    if method != "GET":
        return _json(405, {"error": "method_not_allowed"}, {"Allow": "GET"})
    if path == "/docs":
        return 200, {"Content-Type": "text/html; charset=utf-8"}, _docs_html()
    if path == "/openapi.json":
        return 200, JSON_HEADERS.copy(), _openapi_path().read_bytes()
    if path.startswith("/api/") and not _authorized(request, context.token_store):
        return _json(401, {"error": "unauthorized"}, {"WWW-Authenticate": "Bearer"})
    if path == "/api/v1/health":
        return health(context)
    if path == "/api/v1/signals":
        return signals(context, query)
    match = _STOCK_PATH.fullmatch(path)
    if match:
        return stock(context, match.group(1))
    if path == "/api/v1/strategies":
        return strategies(context)
    if path == "/api/v1/processes":
        return processes(context)
    if path == "/api/v1/why":
        return why(context, query)
    if path == "/api/v1/events":
        return events(context, query)
    return _json(404, {"error": "not_found"})


def health(context: ApiContext) -> Response:
    all_events = context.event_log.tail(0)
    return _json(200, {"status": "ok", "last_event_seq": all_events[-1].seq if all_events else 0})


def signals(context: ApiContext, query: Mapping[str, str]) -> Response:
    day = (context.today or datetime.now(IST).date()).isoformat()
    rows = []
    for event in context.event_log.tail(0):
        if event.kind != "signal":
            continue
        row = _signal(event)
        if not str(row.get("bar_time", "")).startswith(day):
            continue
        if not _matches(row, query, {"tf": "timeframe", "side": "direction", "strategy": "strategy", "state": "strategy_state"}):
            continue
        rows.append(row)
    return _json(200, {"date": day, "signals": rows})


def stock(context: ApiContext, raw_symbol: str) -> Response:
    symbol = raw_symbol.upper().removesuffix("-EQ")
    candles: dict[str, dict[str, Any]] = {}
    stock_signals: list[dict[str, Any]] = []
    fires: list[dict[str, Any]] = []
    paper_trades: list[dict[str, Any]] = []
    for event in context.event_log.tail(0):
        payload = _inner(event)
        if event.kind in {"bar", "bar_correction"}:
            payload = event.payload.get("bar" if event.kind == "bar" else "after", {})
            if isinstance(payload, Mapping) and _symbol(payload) == symbol:
                timeframe = str(payload.get("timeframe", "1m"))
                candidate = dict(payload)
                if str(candidate.get("minute_start", candidate.get("t", ""))) >= str(
                    candles.get(timeframe, {}).get("minute_start", "")
                ):
                    candles[timeframe] = candidate
        elif isinstance(payload, Mapping) and _symbol(payload) == symbol:
            if event.kind == "signal":
                stock_signals.append(_signal(event))
            elif event.kind == "alert":
                fires.append({"seq": event.seq, **dict(payload)})
            elif event.kind == "outcome":
                paper_trades.append({"seq": event.seq, **dict(payload)})
    return _json(200, {
        "symbol": symbol,
        "latest_candles": [candles[key] for key in sorted(candles)],
        "signals": stock_signals,
        "fires": fires,
        "paper_trades": paper_trades,
    })


def strategies(context: ApiContext) -> Response:
    inventory = context.strategy_library.load(record=False)
    saved = context.strategy_library.state().get("strategies") or {}
    outcomes: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for event in context.event_log.tail(0):
        payload = _inner(event)
        if event.kind == "outcome" and isinstance(payload, Mapping):
            key = (str(payload.get("strategy_id", payload.get("strategy", ""))),
                   str(payload.get("strategy_version", payload.get("version", ""))))
            outcomes.setdefault(key, []).append(payload)
    rows = []
    for strategy_id, strategy in sorted(inventory.strategies.items()):
        state_row = saved.get(strategy_id) or {}
        transitions = list(state_row.get("transitions") or [])
        version = str(strategy.version)
        paper = outcomes.get((strategy_id, version), [])
        rows.append({
            "id": strategy_id,
            "state": strategy.state,
            "version": strategy.version,
            "last_transition": transitions[-1] if transitions else None,
            "drift_alerts_muted": alerts_muted(context.event_log, strategy_id, version),
            "paper": {
                "closed": len(paper),
                "average_net_return_pct": _average(paper, "net_return_pct"),
                "average_r_multiple": _average(paper, "r_multiple"),
            },
        })
    return _json(200, {"strategies": rows})


def processes(context: ApiContext) -> Response:
    latest: dict[str, dict[str, Any]] = {}
    readiness: dict[str, Any] | None = None
    for event in context.event_log.tail(0):
        if event.kind == "process_status":
            process = str(event.payload.get("process", ""))
            latest[process] = {"process": process, "updated_at": event.payload.get("updated_at"),
                               **dict(event.payload.get("payload") or {})}
        payload = _inner(event)
        if isinstance(payload, Mapping) and (
            payload.get("record_type") == "readiness" or str(payload.get("kind", "")).upper().startswith("READINESS")
        ):
            readiness = {"seq": event.seq, **dict(payload)}
    return _json(200, {"processes": [latest[key] for key in sorted(latest)], "oracle_readiness": readiness})


def why(context: ApiContext, query: Mapping[str, str]) -> Response:
    required = ("symbol", "tf", "strategy")
    if any(not query.get(name) for name in required):
        return _json(400, {"ok": False, "error": "symbol, tf, and strategy are required"})
    symbol = query["symbol"].upper().removesuffix("-EQ")
    wanted_bar = query.get("bar", "")
    wanted_key: str | None = None
    for event in context.event_log.tail(0):
        if event.kind != "alert":
            continue
        payload = _inner(event)
        if not isinstance(payload, Mapping):
            continue
        if (_symbol(payload), str(payload.get("timeframe", "")), str(payload.get("strategy", ""))) != (
            symbol, query["tf"], query["strategy"]
        ):
            continue
        if wanted_bar and str(payload.get("bar_time", "")) != wanted_bar:
            continue
        wanted_key = str(event.payload.get("key", payload.get("key", "")))
    if wanted_key is None:
        return _json(404, {"ok": False, "error": "fired signal trace not found"})
    for event in reversed(context.event_log.tail(0)):
        if event.kind == "trace" and str(event.payload.get("key", "")) == wanted_key:
            trace = event.payload.get("payload")
            return _json(200, {"ok": True, "trace": trace,
                               "first_failing_condition": trace.get("first_failing_condition") if isinstance(trace, Mapping) else None})
    return _json(404, {"ok": False, "error": "fired signal trace not found"})


def events(context: ApiContext, query: Mapping[str, str]) -> Response:
    try:
        since = max(0, int(query.get("since", "0")))
    except ValueError:
        return _json(400, {"error": "since must be an integer"})

    def stream() -> Iterator[bytes]:
        for event in context.event_log.tail(since):
            data = json.dumps(_event(event), ensure_ascii=False, separators=(",", ":"))
            yield f"id: {event.seq}\nevent: {event.kind}\ndata: {data}\n\n".encode("utf-8")

    return 200, {"Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-cache"}, stream()


def _authorized(request: Mapping[str, Any], store: TokenStore) -> bool:
    headers = {str(key).casefold(): str(value) for key, value in dict(request.get("headers") or {}).items()}
    scheme, _, token = headers.get("authorization", "").partition(" ")
    return scheme.casefold() == "bearer" and store.verify(token.strip())


def _query(value: Any, raw: str) -> dict[str, str]:
    if isinstance(value, Mapping):
        return {str(key): str(item[-1] if isinstance(item, list) else item) for key, item in value.items()}
    return {key: items[-1] for key, items in parse_qs(raw, keep_blank_values=True).items()}


def _signal(event: Event) -> dict[str, Any]:
    row = dict(event.payload)
    nested = row.pop("payload", {})
    if isinstance(nested, Mapping):
        row.update(nested)
    return {"seq": event.seq, **row}


def _inner(event: Event) -> Mapping[str, Any] | None:
    payload = event.payload.get("payload")
    return payload if isinstance(payload, Mapping) else event.payload


def _symbol(payload: Mapping[str, Any]) -> str:
    return str(payload.get("symbol", payload.get("s", ""))).upper().removesuffix("-EQ")


def _matches(row: Mapping[str, Any], query: Mapping[str, str], names: Mapping[str, str]) -> bool:
    return all(not query.get(param) or str(row.get(field, "")).casefold() == query[param].casefold()
               for param, field in names.items())


def _average(rows: list[Mapping[str, Any]], field: str) -> float | None:
    values = [float(row[field]) for row in rows if row.get(field) is not None]
    return None if not values else round(sum(values) / len(values), 8)


def _event(event: Event) -> dict[str, Any]:
    return {"seq": event.seq, "kind": event.kind, "created_at": event.created_at, "payload": event.payload}


def _json(status: int, body: Any, extra: Mapping[str, str] | None = None) -> Response:
    headers = JSON_HEADERS.copy()
    headers.update(extra or {})
    return status, headers, json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _openapi_path() -> Path:
    return Path(__file__).with_name("openapi.json")


def _docs_html() -> bytes:
    return b"""<!doctype html><html><head><meta charset=\"utf-8\"><title>Stock GPLM API</title>
<style>body{font:15px system-ui;margin:2rem;max-width:72rem}pre{white-space:pre-wrap;background:#f4f4f4;padding:1rem}</style>
</head><body><h1>Stock GPLM API</h1><p>OpenAPI 3.1 contract: <a href=\"/openapi.json\">openapi.json</a></p>
<pre id=\"spec\">Loading...</pre><script>fetch('/openapi.json').then(r=>r.json()).then(x=>spec.textContent=JSON.stringify(x,null,2)).catch(e=>spec.textContent=e)</script></body></html>"""


__all__ = ["ApiContext", "Response", "events", "handle"]

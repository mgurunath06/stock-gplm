"""Pure request handlers for the S28 read-only API."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import hashlib
import hmac
import ipaddress
import json
import logging
import math
from pathlib import Path
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit
from zoneinfo import ZoneInfo

import numpy as np

from ..drift import alerts_muted, approve_recovery
from ..eventlog import Event, EventLog
from ..gate_stats import CampaignLedger
from ..live_lab import strategy_transition_response
from ..kite_download import DEFAULTS as KITE_DEFAULTS, LOGIN_URL
from ..recommend import Recommendation, recommend_all
from .. import s68_information as s68
from ..strategy_library import StrategyConfigError, StrategyLibrary
from ..supervisor import PROCESS_NAMES
from .. import strategy_dsl
from .auth import TokenStore, ensure_users_file, user_role, verify_password
from .reliability import SingleFlightCache, live_readiness, uptime_availability


IST = ZoneInfo("Asia/Kolkata")
LOGGER = logging.getLogger(__name__)
JSON_HEADERS = {"Content-Type": "application/json; charset=utf-8"}
_STOCK_PATH = re.compile(r"^/api/v1/stocks/([^/]+)$")
_STOCK_BARS_PATH = re.compile(r"^/api/v1/stocks/([^/]+)/bars$")
_STOCK_FIRES_PATH = re.compile(r"^/api/v1/stocks/([^/]+)/fires$")
_STRATEGY_PATH = re.compile(r"^/api/v1/strategies/([^/]+)$")
_STRATEGY_VERSIONS_PATH = re.compile(r"^/api/v1/strategies/([^/]+)/versions$")
_STRATEGY_STATE_PATH = re.compile(r"^/api/v1/strategies/([^/]+)/state$")
_STRATEGY_ALERTS_PATH = re.compile(r"^/api/v1/strategies/([^/]+)/alerts$")
_SIGNAL_ACTION_PATH = re.compile(r"^/api/v1/signals/([^/]+)/(took|skip)$")
_SIGNAL_TAKEN_PATH = re.compile(r"^/api/v1/signals/([^/]+)/taken$")
_DRIFT_APPROVAL_PATH = re.compile(r"^/api/v1/drift/([^/]+)/([^/]+)/approve-recovery$")
_DRIFT_DECISION_PATH = re.compile(r"^/api/v1/drift/([^/]+)/(resume|keep-paused)$")
_PROCESS_ACTION_PATH = re.compile(r"^/api/v1/processes/([^/]+)/(restart|stop|start)$")
_RECOMMENDATION_APPLY_PATH = re.compile(r"^/api/v1/recommendations/([^/]+)/apply$")
_JOURNAL_NOTE_PATH = re.compile(r"^/api/v1/journal/([^/]+)/note$")
_CONFIRM_PATH = re.compile(r"^/api/v1/confirmations/([^/]+)/confirm$")
_DEVICE_REVOKE_PATH = re.compile(r"^/api/v1/devices/([^/]+)/revoke$")
_CONFIRM_TTL = timedelta(minutes=2)
_PAIR_RATE_WINDOW = timedelta(minutes=1)
_PAIR_RATE_LIMIT = 5
_LOGIN_RATE_WINDOW = timedelta(minutes=15)
_LOGIN_RATE_LIMIT = 5
_READINESS_STEPS = ("SERVICE_UP", "AUTHENTICATED", "SUBSCRIBED", "FIRST_DATA_RECEIVED")
_API_EVENT_KINDS = (
    "signal", "alert", "trade_open", "outcome", "trace", "note", "audit", "confirmation", "drift",
    "readiness", "sector", "storage", "heartbeat", "process_heartbeat", "process_status",
)


@dataclass(slots=True)
class ApiContext:
    event_log: EventLog
    strategy_library: StrategyLibrary
    token_store: TokenStore
    today: date | None = None
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    supervisor_client: Any = None
    notifier: Any = None
    public_base_url: str = "http://127.0.0.1:8766"
    allowed_origins: tuple[str, ...] = ()
    trusted_tailscale_logins: list[str] = field(
        default_factory=lambda: ["m.gurunath@gmail.com"]
    )
    csrf_tokens: dict[str, str] = field(default_factory=dict)
    recommendation_provider: Callable[[], Iterable[Mapping[str, Any]]] | None = None
    universe: Any = None
    after_response: list[Callable[[], None]] = field(default_factory=list)
    pair_attempts: dict[str, list[datetime]] = field(default_factory=dict)
    login_failures: list[datetime] = field(default_factory=list)
    users_path: Path | None = None
    response_cache: SingleFlightCache = field(default_factory=SingleFlightCache)
    readiness_probe: Callable[[Any, datetime], Mapping[str, Any]] | None = None
    uptime_dir: Path | None = None
    constituents_path: Path | None = None
    storage_probe: Callable[[], Mapping[str, Any]] | None = None


Response = tuple[int, dict[str, str], bytes | Iterable[bytes]]


def handle(request: Mapping[str, Any], context: ApiContext) -> Response:
    """Dispatch one request mapping without opening a socket."""
    try:
        return _handle(request, context)
    except Exception as exc:  # noqa: BLE001 - the HTTP process must survive every handler failure
        where = urlsplit(str(request.get("path", "/"))).path
        LOGGER.exception("API handler failed at %s", where)
        return _json(500, {"error": str(exc) or type(exc).__name__, "where": where})


def _scoped(log: Any, kinds: Iterable[str], **bounds: Any) -> list[Event]:
    """Use indexed kind reads; the fallback exists only for small test doubles."""

    wanted = tuple(dict.fromkeys(kinds))
    reader = getattr(log, "by_kind", None)
    if callable(reader):
        return list(reader(wanted, **bounds))
    try:
        source = log.tail()
    except TypeError:  # older tiny test doubles require the otherwise-defaulted argument
        source = log.tail(since=0)
    rows = [event for event in source if event.kind in set(wanted)]
    if bounds.get("created_at_min") is not None:
        rows = [event for event in rows if event.created_at >= bounds["created_at_min"]]
    if bounds.get("seq_min") is not None:
        rows = [event for event in rows if event.seq >= bounds["seq_min"]]
    if bounds.get("seq_max") is not None:
        rows = [event for event in rows if event.seq <= bounds["seq_max"]]
    if bounds.get("newest_first"):
        rows.reverse()
    limit = bounds.get("limit")
    return rows if limit is None else rows[:limit]


def _process_status_events(log: Any) -> list[Event]:
    reader = getattr(log, "process_status_events", None)
    return list(reader()) if callable(reader) else _scoped(log, ("process_status",))


def _max_seq(log: Any, rows: Iterable[Event] = ()) -> int:
    reader = getattr(log, "max_seq", None)
    return int(reader()) if callable(reader) else max((int(row.seq) for row in rows), default=0)


def _current_bar_events(log: Any, symbol: str) -> list[Event]:
    reader = getattr(log, "current_bars", None)
    if not callable(reader):
        return _scoped(log, ("bar", "bar_correction"))
    return [Event(
        seq=0, kind="bar", created_at=str(row.get("retrieved_at", row["minute_start"])),
        payload={"bar": dict(row)},
    ) for row in reader(symbol=symbol)]


def _handle(request: Mapping[str, Any], context: ApiContext) -> Response:

    method = str(request.get("method", "GET")).upper()
    target = str(request.get("path", "/"))
    parsed = urlsplit(target)
    path = parsed.path
    query = _query(request.get("query"), parsed.query)
    if path == "/docs":
        if method != "GET":
            return _json(405, {"error": "method_not_allowed"}, {"Allow": "GET"})
        return 200, {"Content-Type": "text/html; charset=utf-8"}, _docs_html()
    if path == "/openapi.json":
        if method != "GET":
            return _json(405, {"error": "method_not_allowed"}, {"Allow": "GET"})
        return 200, JSON_HEADERS.copy(), _openapi_path().read_bytes()
    if path == "/api/v1/ping":
        if method != "GET":
            return _json(405, {"error": "method_not_allowed"}, {"Allow": "GET"})
        return _json(200, {"ok": True, "time": datetime.now(timezone.utc).isoformat(), "version": "s67"})

    headers = _headers(request)
    if path == "/api/v1/login":
        if method != "POST":
            return _json(405, {"error": "method_not_allowed"}, {"Allow": "POST"})
        return _login(request, context, headers)
    confirmation_match = _CONFIRM_PATH.fullmatch(path)
    action_token = query.get("token", "") if confirmation_match else ""
    device_id = _device_identity(
        headers,
        context.token_store,
        trusted_tailscale_logins=context.trusted_tailscale_logins,
        request=request,
    )
    if action_token and confirmation_match and _valid_action_token(context, confirmation_match.group(1), action_token):
        device_id = "ntfy-action"
    role = _device_role(context.token_store, device_id)
    if role == "viewer" and not _viewer_request_allowed(method, path):
        return _json(403, {"error": "forbidden_viewer"})
    if path == "/api/v1/pair":
        if method != "POST":
            return _json(405, {"error": "method_not_allowed"}, {"Allow": "POST"})
        return _pair_device(request, context, headers)
    # The /app/* pages are static HTML with no data in them; a browser cannot send a
    # Bearer header when it navigates, so they load without one and every /api/ call
    # they make still needs the token (owner, 30 Nov: the pages were unreachable).
    protected = path.startswith("/api/")
    if protected and device_id is None:
        return _json(401, {"error": "unauthorized"}, {"WWW-Authenticate": "Bearer"})
    if protected and headers.get("origin") and not _origin_allowed(headers, context):
        response = _json(403, {"error": "foreign_origin"})
        if method == "POST":
            _audit(context, str(device_id), "browser_write", {"path": path}, "rejected", response)
        return response

    if path in {"/app/strategies", "/app/today", "/app/stock", "/app/health"}:
        if method != "GET":
            return _json(405, {"error": "method_not_allowed"}, {"Allow": "GET"})
        return _static_page(f"{path.rsplit('/', 1)[-1]}.html")
    if path == "/app/reliability.js":
        if method != "GET":
            return _json(405, {"error": "method_not_allowed"}, {"Allow": "GET"})
        target = Path(__file__).parents[1] / "static" / "reliability.js"
        return 200, {"Content-Type": "text/javascript; charset=utf-8"}, target.read_bytes()
    if method == "POST" and headers.get("origin"):
        expected = context.csrf_tokens.get(str(device_id), "")
        if not expected or not hmac.compare_digest(headers.get("x-csrf-token", ""), expected):
            response = _json(403, {"error": "invalid_csrf_token"})
            _audit(context, str(device_id), "browser_write", {"path": path}, "rejected", response)
            return response

    if method == "GET" and path == "/api/v1/csrf":
        token = secrets.token_urlsafe(32)
        context.csrf_tokens[str(device_id)] = token
        return _json(200, {"csrf_token": token})
    if method == "GET" and path == "/api/v1/confirmations":
        return _json(200, {"confirmations": pending_confirmations(context)})
    if method == "GET" and path in {"/api/v1/devices", "/api/v1/paired-devices"}:
        return _json(200, {"devices": context.token_store.devices()})
    if method == "POST" and confirmation_match:
        idempotency_key = headers.get("idempotency-key", "").strip()
        if idempotency_key:
            replay = _idempotency_replay(context, str(device_id), idempotency_key)
            if replay is not None:
                _audit(context, str(device_id), "idempotency_replay", {"path": path}, "replayed", replay)
                return replay
        response = confirm_pending(context, confirmation_match.group(1), str(device_id))
        if idempotency_key:
            _audit(context, str(device_id), "idempotency_result", {"key": idempotency_key, "path": path},
                   "stored", response, idempotency_key=idempotency_key)
        return response
    if method == "POST" and path in {"/api/v1/pairing-code", "/api/v1/pairing-codes"}:
        return _create_pairing_code(request, context, str(device_id), headers)
    if method == "POST":
        return _handle_write(path, request, context, str(device_id), headers)
    if method != "GET":
        return _json(405, {"error": "method_not_allowed"}, {"Allow": "GET, POST"})
    if path == "/api/v1/health":
        return health(context, str(device_id))
    if path == "/api/v1/today":
        key = "today?" + parsed.query
        return context.response_cache.get(key, time.monotonic, lambda: today(context, query))
    if path == "/api/v1/signals":
        return signals(context, query)
    if path == "/api/v1/alerts":
        return alerts(context, query)
    if path == "/api/v1/journal":
        return journal(context)
    match = _STOCK_BARS_PATH.fullmatch(path)
    if match:
        return stock_bars(context, match.group(1), query)
    match = _STOCK_FIRES_PATH.fullmatch(path)
    if match:
        return stock_fires(context, match.group(1))
    match = _STOCK_PATH.fullmatch(path)
    if match:
        return stock(context, match.group(1))
    if path == "/api/v1/strategies":
        return context.response_cache.get("strategies?" + parsed.query, time.monotonic, lambda: strategies(context))
    if path == "/api/v1/universe":
        return universe(context)
    if path == "/api/v1/recommendations":
        return recommendations(context)
    match = _STRATEGY_PATH.fullmatch(path)
    if match:
        return strategy_versions(context, unquote(match.group(1)))
    if path in {"/api/v1/processes", "/api/v1/processes/"}:
        return processes(context)
    if path == "/api/v1/why":
        return why(context, query)
    if path == "/api/v1/events":
        return events(context, query)
    return _json(404, {"error": "not_found"})


def health(context: ApiContext, current_device_id: str | None = None) -> Response:
    start_seq = _max_seq(context.event_log)
    all_events = _scoped(context.event_log, (
        "readiness", "storage", "heartbeat", "process_heartbeat", "note",
    )) + _process_status_events(context.event_log)
    now = _now(context)
    readiness = _live_readiness(context, now)
    days = _readiness_history(all_events, context.today or now.astimezone(IST).date())
    processes_rows = _health_processes(context, all_events, now)
    collector = _collector_summary(all_events, now)
    computed_storage = dict(context.storage_probe()) if context.storage_probe is not None else {}
    storage = {**_storage_summary(all_events, now), **computed_storage}
    facts = readiness.get("facts", {}) if isinstance(readiness.get("facts"), Mapping) else {}
    kite_needs_login = str(collector.get("kite", "")).casefold() not in {
        "valid", "ok", "ready", "authenticated", "connected",
    }
    return _json(200, {
        "status": "ok",
        "last_event_seq": start_seq,
        "readiness": {**readiness, "live": readiness, "steps": list(_READINESS_STEPS), "days": days},
        "readiness_history": days,
        "availability": uptime_availability(context.uptime_dir, context.today or now.astimezone(IST).date())
        if context.uptime_dir is not None else [],
        "storage": storage,
        "processes": processes_rows,
        "collector": collector,
        "feed": {
            "source": collector.get("source_active", "none"),
            "kite_ws": collector.get("kite_ws", "off"),
            "cloud_last_line_at": collector.get("cloud_last_line_at"),
            "gaps_open": collector.get("gaps_open", facts.get("gaps_open", 0)),
            "last_bar_at": collector.get("last_bar_at", collector.get("last_bar_time")),
            "last_bar_age_seconds": facts.get("bar_age_seconds"),
        },
        "kite_login": {"needed": kite_needs_login, "status": collector.get("kite", "unknown"),
                       "url": LOGIN_URL if kite_needs_login else None},
        "paired_devices": context.token_store.devices(),
        "current_device_id": current_device_id,
    })


def _create_pairing_code(
    request: Mapping[str, Any],
    context: ApiContext,
    device_id: str,
    headers: Mapping[str, str],
) -> Response:
    record = context.token_store.create_pairing_code(now=_now(context))
    payload = {
        "v": 1,
        "api": _pairing_base_url(request, context, headers),
        "code": record["code"],
        "name": "Stock GPLM",
    }
    response = _json(201, {**record, "payload": payload, "qr_payload": json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    )})
    _audit(context, device_id, "pairing_code_create", {"expires": record["expires"]}, "created",
           _json(201, {"created": record["created"], "expires": record["expires"]}))
    return response


def _pair_device(request: Mapping[str, Any], context: ApiContext, headers: Mapping[str, str]) -> Response:
    now = _now(context)
    peer = str(request.get("remote_addr") or request.get("client") or "local")
    attempts = [stamp for stamp in context.pair_attempts.get(peer, []) if now - stamp < _PAIR_RATE_WINDOW]
    if len(attempts) >= _PAIR_RATE_LIMIT:
        context.pair_attempts[peer] = attempts
        response = _json(429, {"error": "pairing_rate_limited"}, {"Retry-After": "60"})
        _audit(context, "unpaired", "device_pair", {"peer": peer}, "rate_limited", response)
        return response
    attempts.append(now)
    context.pair_attempts[peer] = attempts
    try:
        body = _body(request)
    except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        response = _json(400, {"error": str(exc)})
        _audit(context, "unpaired", "device_pair", {"peer": peer}, "rejected", response)
        return response
    code = str(body.get("code", "")).strip()
    device_name = str(body.get("device_name", body.get("name", ""))).strip()
    if not code or not device_name:
        response = _json(400, {"error": "code and device_name are required"})
        _audit(context, "unpaired", "device_pair", {"peer": peer}, "rejected", response)
        return response
    exchanged = context.token_store.exchange_pairing_code(code, device_name, now=now)
    if exchanged is None:
        response = _json(401, {"error": "invalid_or_expired_pairing_code"})
        _audit(context, "unpaired", "device_pair", {"peer": peer, "device_name": device_name},
               "rejected", response)
        return response
    token, device = exchanged
    response = _json(201, {"token": token, "device": device})
    _audit(context, str(device["id"]), "device_pair", {"device_name": device_name}, "paired",
           _json(201, {"device": device}))
    return response


def _login(request: Mapping[str, Any], context: ApiContext, headers: Mapping[str, str]) -> Response:
    now = _now(context)
    failures = [stamp for stamp in context.login_failures if now - stamp < _LOGIN_RATE_WINDOW]
    context.login_failures[:] = failures
    username = ""
    if headers.get("content-type", "").partition(";")[0].strip().casefold() != "application/json":
        response = _json(415, {"error": "unsupported_media_type"})
        _audit(context, "login", "login", {"username": username}, "failure", response)
        return response
    try:
        body = _body(request)
        username = str(body.get("username", "")).strip().casefold()
        password = str(body.get("password", ""))
    except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        response = _json(400, {"error": "invalid_json"})
        _audit(context, "login", "login", {"username": username}, "failure", response)
        return response
    if len(failures) >= _LOGIN_RATE_LIMIT:
        retry_after = max(1, math.ceil((_LOGIN_RATE_WINDOW - (now - failures[0])).total_seconds()))
        response = _json(
            429,
            {"error": "too_many_attempts", "retry_after_seconds": retry_after},
            {"Retry-After": str(retry_after)},
        )
        _audit(context, "login", "login", {"username": username}, "rate_limited", response)
        return response
    users_path = context.users_path or context.token_store.path.with_name("web-users.json")
    ensure_users_file(users_path)
    if not verify_password(users_path, username, password):
        context.login_failures.append(now)
        response = _json(401, {"error": "invalid_login"})
        _audit(context, "login", "login", {"username": username}, "failure", response)
        return response
    user_agent = " ".join(headers.get("user-agent", "").split())[:80]
    role = user_role(users_path, username) or "viewer"
    token, device = context.token_store.create(
        f"login:{username} {user_agent}".strip(), role=role
    )
    device["last_seen"] = device["last_used"]
    response = _json(201, {"token": token, "device": device, "role": role})
    _audit(context, str(device["id"]), "login", {"username": username}, "success", _json(201, {"device": device}))
    return response


def _pairing_base_url(
    request: Mapping[str, Any],
    context: ApiContext,
    headers: Mapping[str, str],
) -> str:
    configured = context.public_base_url.rstrip("/")
    if configured and not re.match(r"^https?://(?:127\.0\.0\.1|localhost)(?::|/|$)", configured):
        return configured
    host = headers.get("host", "").strip()
    if host:
        scheme = headers.get("x-forwarded-proto", "http").split(",", 1)[0].strip().casefold()
        if scheme not in {"http", "https"}:
            scheme = "http"
        return f"{scheme}://{host}"
    return configured


def filter_today_signals(
    rows: Iterable[Mapping[str, Any]],
    timeframes: Iterable[str] = (),
    sides: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Filter signal dictionaries without changing their event-ledger values."""

    wanted_timeframes = {str(value).casefold() for value in timeframes if str(value).strip()}
    wanted_sides = {_side_name(value).casefold() for value in sides if str(value).strip()}
    answer: list[dict[str, Any]] = []
    for source in rows:
        row = dict(source)
        timeframe = str(row.get("timeframe", row.get("tf", ""))).casefold()
        side = _side_name(row.get("direction", row.get("side", ""))).casefold()
        if wanted_timeframes and timeframe not in wanted_timeframes:
            continue
        if wanted_sides and side not in wanted_sides:
            continue
        row["timeframe"] = str(row.get("timeframe", row.get("tf", "")))
        row["side"] = _side_name(row.get("direction", row.get("side", "")))
        answer.append(row)
    return answer


def today(context: ApiContext, query: Mapping[str, str]) -> Response:
    """Return the bounded, local-only data needed by the Today page."""

    start_seq = _max_seq(context.event_log)
    day_str = (context.today or datetime.now(IST).date()).isoformat()
    day = day_str
    bar_events = _scoped(context.event_log, ("bar", "bar_correction"), created_at_min=day_str)
    signal_events = _scoped(context.event_log, ("signal",), created_at_min=day_str)
    outcome_events = _scoped(context.event_log, ("outcome",), created_at_min=day_str)
    trade_open_events = _scoped(context.event_log, ("trade_open",), created_at_min=day_str)
    alert_events = _scoped(context.event_log, ("alert",), created_at_min=day_str)
    readiness_events = _scoped(context.event_log, ("readiness",), created_at_min=day_str)
    sector_events = _scoped(context.event_log, ("sector",), created_at_min=day_str)
    drift_events = _scoped(context.event_log, ("drift",), created_at_min=day_str)
    bars = _today_bars(bar_events, day)
    universe = _today_universes(context, day)
    symbols = _selected_symbols(query, universe)
    today_signal_events = [event for event in signal_events
                           if event.kind == "signal" and _event_day(_signal(event), event.created_at) == day]
    raw_signals = [_signal(event) for event in today_signal_events]
    timeframes = _csv_values(query.get("timeframes", query.get("tf", "")))
    sides = _csv_values(query.get("sides", query.get("side", "")))
    now = _now(context)
    lifecycle = s68.lifecycle_rows(
        today_signal_events, alert_events, outcome_events, bars, now, trade_open_events
    )
    signal_counts: dict[str, int] = {}
    for row in raw_signals:
        symbol = _symbol(row)
        signal_counts[symbol] = signal_counts.get(symbol, 0) + 1
    outcomes = [
        event for event in outcome_events
        if event.kind == "outcome" and _event_day(_inner(event) or {}, event.created_at) == day
    ]
    history_start = (date.fromisoformat(day) - timedelta(days=35)).isoformat()
    history_signals = _scoped(context.event_log, ("signal",), created_at_min=history_start)
    history_alerts = _scoped(context.event_log, ("alert",), created_at_min=history_start)
    history_outcomes = _scoped(context.event_log, ("outcome",), created_at_min=history_start)
    history_opens = _scoped(context.event_log, ("trade_open",), created_at_min=history_start)
    scoreboard = s68.strategy_scoreboard(
        history_signals, history_alerts + history_opens, history_outcomes, date.fromisoformat(day)
    )
    evidence_start = (date.fromisoformat(day) - timedelta(days=366)).isoformat()
    evidence = s68.positive_evidence(_scoped(context.event_log, ("note", "audit"), created_at_min=evidence_start))
    focus_ids = s68.focus_strategies(scoreboard, evidence)
    selected_lifecycle = [row for row in lifecycle if not symbols or _symbol(row) in symbols]
    if query.get("view", "focus").casefold() != "all" and focus_ids:
        selected_lifecycle = [row for row in selected_lifecycle
                              if str(row.get("strategy", row.get("strategy_id", ""))) in focus_ids]
    signal_rows = filter_today_signals(s68.group_rows(selected_lifecycle), timeframes, sides)
    constituents = context.constituents_path or Path(KITE_DEFAULTS["universe_file"])
    sector_rows = (s68.sector_summaries(constituents, bars, signal_counts)
                   if context.constituents_path is not None or callable(getattr(context.event_log, "by_kind", None)) else [])
    if not sector_rows:
        sector_rows = _sector_summaries(sector_events, bars, signal_counts, day)
    readiness = _live_readiness(context, now)
    try:
        open_gaps = len(context.event_log.gap_rows(status="open"))
    except (AttributeError, OSError, TypeError, ValueError):
        open_gaps = int(readiness.get("facts", {}).get("gaps_open", 0) or 0) if isinstance(
            readiness.get("facts"), Mapping) else 0
    decisions = s68.decision_rows(_decision_rows(context, drift_events), scoreboard, open_gaps,
                                  readiness, LOGIN_URL)
    focus_lifecycle = [row for row in lifecycle if str(
        row.get("strategy", row.get("strategy_id", ""))
    ) in focus_ids] if focus_ids else lifecycle
    all_numbers = s68.lifecycle_numbers(lifecycle)
    focus_numbers = s68.lifecycle_numbers(focus_lifecycle)
    return _json(200, {
        "date": day,
        "last_event_seq": start_seq,
        "readiness": readiness,
        "watchlists": universe,
        "indices": [_index_summary(name, aliases, bars) for name, aliases in (
            ("NIFTY 50", ("NIFTY", "NIFTY50", "NIFTY 50")),
            ("BANK NIFTY", ("BANKNIFTY", "NIFTYBANK", "NIFTY BANK", "BANK NIFTY")),
        )],
        "vix": _index_summary("INDIA VIX", ("INDIAVIX", "INDIA VIX", "VIX"), bars),
        "breadth": _breadth(bars, symbols),
        "sectors": sector_rows,
        "signals": signal_rows,
        "signal_view": "all" if query.get("view", "focus").casefold() == "all" else "focus",
        "focus_strategy_count": len(focus_ids),
        "scoreboard": scoreboard,
        "decisions": decisions,
        "numbers": {
            "signals": len(raw_signals),
            "paper_trades": len(outcomes),
            "open": all_numbers["open"],
            "closed_net_r": all_numbers["closed_net_r"],
            "focus": focus_numbers,
            "all": all_numbers,
        },
    })


def signals(context: ApiContext, query: Mapping[str, str]) -> Response:
    day = (context.today or datetime.now(IST).date()).isoformat()
    rows = []
    for event in _scoped(context.event_log, ("signal",), created_at_min=day):
        if event.kind != "signal":
            continue
        row = _signal(event)
        if not str(row.get("bar_time", "")).startswith(day):
            continue
        if not _matches(row, query, {"tf": "timeframe", "side": "direction", "strategy": "strategy", "state": "strategy_state"}):
            continue
        rows.append(row)
    return _json(200, {"date": day, "signals": rows})


def alerts(context: ApiContext, query: Mapping[str, str]) -> Response:
    """Return pushed phone alerts plus Shadow fires, newest first and cursor paged."""

    try:
        cursor = int(query["cursor"]) if query.get("cursor") else None
        limit = min(100, max(1, int(query.get("limit", "50"))))
    except ValueError:
        return _json(400, {"error": "cursor and limit must be integers"})
    rows = _alert_history(_scoped(context.event_log, ("alert", "signal", "outcome", "note")))
    if cursor is not None:
        rows = [row for row in rows if int(row["seq"]) < cursor]
    rows = [row for row in rows if _alert_filter(row, query)]
    page = rows[:limit]
    has_more = len(rows) > limit
    return _json(200, {
        "alerts": page,
        "next_cursor": str(page[-1]["seq"]) if page and has_more else None,
        "has_more": has_more,
    })


def journal(context: ApiContext) -> Response:
    """Return only owner-Taken trades, enriched with paper outcomes and latest notes."""

    events = _scoped(context.event_log, ("signal", "outcome", "note"))
    signals_by_key = _signal_details(events)
    outcomes = _outcomes_by_key(events)
    notes: dict[str, tuple[int, str]] = {}
    taken: dict[str, Event] = {}
    for event in events:
        payload = _inner(event)
        if event.kind != "note" or not isinstance(payload, Mapping):
            continue
        record_type = str(payload.get("record_type", ""))
        signal_key = str(payload.get("signal_key", ""))
        if record_type == "owner_signal_journal" and str(payload.get("action", "")).casefold() == "took":
            taken.setdefault(signal_key, event)
            if str(payload.get("note", "")):
                notes[signal_key] = (event.seq, str(payload["note"]))
        elif record_type == "owner_journal_note" and signal_key:
            if event.seq >= notes.get(signal_key, (0, ""))[0]:
                notes[signal_key] = (event.seq, str(payload.get("note", "")))
    rows: list[dict[str, Any]] = []
    for signal_key, decision in taken.items():
        source = signals_by_key.get(signal_key, {})
        outcome = outcomes.get(signal_key)
        entry_time = str((outcome or {}).get("entry_time", source.get("bar_time", decision.created_at)))
        exit_time = (outcome or {}).get("exit_time")
        rows.append({
            "signal_id": signal_key,
            "taken_at": decision.created_at,
            "symbol": _symbol(source),
            "side": _side_name(source.get("direction", source.get("side", ""))),
            "strategy": str(source.get("strategy", source.get("strategy_id", ""))),
            "timeframe": str(source.get("timeframe", source.get("tf", ""))),
            "entry_time": entry_time,
            "entry": (outcome or {}).get("entry_price", source.get("entry")),
            "exit_time": exit_time,
            "exit": (outcome or {}).get("exit_price"),
            "exit_reason": (outcome or {}).get("exit_reason"),
            "net_r": (outcome or {}).get("r_multiple"),
            "holding_seconds": _holding_seconds(entry_time, exit_time),
            "note": notes.get(signal_key, (0, ""))[1],
        })
    rows.sort(key=lambda row: str(row.get("entry_time", "")), reverse=True)
    return _json(200, {"journal": rows, "weekly_summary": _weekly_summary(rows, _now(context))})


def _alert_history(events: Iterable[Event]) -> list[dict[str, Any]]:
    event_rows = list(events)
    details = _signal_details(event_rows)
    outcomes = _outcomes_by_key(event_rows)
    pushed_sources: dict[int, tuple[int, Mapping[str, Any]]] = {}
    fallback_notes: list[Event] = []
    for event in event_rows:
        payload = _inner(event)
        if event.kind != "note" or not isinstance(payload, Mapping):
            continue
        if payload.get("record_type") == "phone_push" and isinstance(payload.get("notification"), Mapping):
            pushed_sources[int(payload.get("source_seq", 0))] = (event.seq, payload["notification"])
        elif _looks_like_pushed_signal(payload):
            fallback_notes.append(event)

    rows: dict[str, dict[str, Any]] = {}
    for event in event_rows:
        payload = _inner(event)
        if event.kind != "alert" or not isinstance(payload, Mapping):
            continue
        key = str(payload.get("key", event.payload.get("key", "")))
        shadow = str(payload.get("strategy_state", "")).casefold() == "shadow"
        matching_note = next((note for note in fallback_notes
                              if str((_inner(note) or {}).get("key", note.payload.get("key", ""))) == key), None)
        marker = pushed_sources.get(matching_note.seq) if matching_note is not None else None
        if not shadow and matching_note is None:
            continue
        display_seq = marker[0] if marker is not None else event.seq
        rows[key] = _alert_row(display_seq, key, payload, outcomes.get(key), shadow=shadow, pushed=not shadow)

    # Drift and system notifications have no engine alert record. Only durable phone_push markers prove delivery.
    for _source_seq, (marker_seq, notification) in pushed_sources.items():
        kind = _notification_kind(notification)
        if kind == "signal":
            continue
        key = str(notification.get("key", notification.get("decision_id", f"push-{marker_seq}")))
        rows.setdefault(key, _alert_row(marker_seq, key, notification, None, shadow=False, pushed=True, kind=kind))
    return sorted(rows.values(), key=lambda row: int(row["seq"]), reverse=True)


def _alert_row(
    seq: int,
    key: str,
    payload: Mapping[str, Any],
    outcome: Mapping[str, Any] | None,
    *,
    shadow: bool,
    pushed: bool,
    kind: str = "signal",
) -> dict[str, Any]:
    raw_reason = str((outcome or {}).get("exit_reason", ""))
    return {
        "seq": seq,
        "id": key,
        "kind": kind,
        "time": str(payload.get("bar_time", payload.get("time", payload.get("created", "")))),
        "symbol": _symbol(payload),
        "side": _side_name(payload.get("direction", payload.get("side", ""))),
        "strategy": str(payload.get("strategy", payload.get("strategy_id", ""))),
        "timeframe": str(payload.get("timeframe", payload.get("tf", ""))),
        "entry": payload.get("entry", payload.get("reference_entry")),
        "stop": payload.get("stop"),
        "target": payload.get("target"),
        "shadow": shadow,
        "pushed": pushed,
        "outcome": _outcome_name(raw_reason) if outcome is not None else None,
        "net_r": (outcome or {}).get("r_multiple"),
    }


def _signal_details(events: Iterable[Event]) -> dict[str, dict[str, Any]]:
    answer: dict[str, dict[str, Any]] = {}
    for event in events:
        payload = _inner(event)
        if event.kind == "alert" and isinstance(payload, Mapping):
            key = str(payload.get("key", event.payload.get("key", "")))
            answer[key] = dict(payload)
        elif event.kind == "signal":
            row = _signal(event)
            key = "|".join(str(row.get(name, "")) for name in (
                "strategy", "version", "symbol", "timeframe", "bar_time"
            ))
            answer.setdefault(key, row)
    return answer


def _outcomes_by_key(events: Iterable[Event]) -> dict[str, Mapping[str, Any]]:
    return {
        str(event.payload.get("key", "")): payload
        for event in events
        if event.kind == "outcome" and isinstance((payload := _inner(event)), Mapping)
    }


def _looks_like_pushed_signal(payload: Mapping[str, Any]) -> bool:
    raw_states = payload.get("strategy_states", payload.get("strategy_state", ()))
    if isinstance(raw_states, str):
        states = {raw_states}
    else:
        try:
            states = {str(item.get("state") if isinstance(item, Mapping) else item) for item in raw_states}
        except TypeError:
            states = set()
    return (_notification_kind(payload) == "signal" and "Active" in states
            and not bool(payload.get("catch_up", False)))


def _notification_kind(payload: Mapping[str, Any]) -> str:
    kind = str(payload.get("kind", "system")).casefold().replace("-", "_")
    if kind in {"setup", "signal"}:
        return "signal"
    return "drift" if kind.startswith("drift") else "system"


def _alert_filter(row: Mapping[str, Any], query: Mapping[str, str]) -> bool:
    if not _matches(row, query, {"kind": "kind", "strategy": "strategy", "symbol": "symbol"}):
        return False
    day = str(row.get("time", ""))[:10]
    return (not query.get("from") or day >= query["from"]) and (not query.get("to") or day <= query["to"])


def _outcome_name(value: str) -> str:
    normalized = value.casefold().replace("-", "_")
    if normalized.startswith("target"):
        return "target"
    if "stop" in normalized:
        return "stop"
    return "time_exit"


def _holding_seconds(entry: str, exit_value: Any) -> int | None:
    if not entry or not exit_value:
        return None
    try:
        return max(0, int((_parse_time(str(exit_value)) - _parse_time(entry)).total_seconds()))
    except (TypeError, ValueError):
        return None


def _weekly_summary(rows: Iterable[Mapping[str, Any]], now: datetime) -> dict[str, Any]:
    local_day = now.astimezone(IST).date()
    week_start = local_day - timedelta(days=local_day.weekday())
    week_end = week_start + timedelta(days=7)
    closed = [row for row in rows if week_start.isoformat() <= str(row.get("exit_time", ""))[:10] < week_end.isoformat()
              and row.get("net_r") is not None]
    values = [float(row["net_r"]) for row in closed]
    return {
        "week_start": week_start.isoformat(),
        "trades": len(values),
        "wins": sum(value > 0 for value in values),
        "win_rate": None if not values else round(sum(value > 0 for value in values) / len(values), 8),
        "average_net_r": None if not values else round(sum(values) / len(values), 8),
        "best_net_r": max(values) if values else None,
        "worst_net_r": min(values) if values else None,
    }


def _is_taken(events: Iterable[Event], signal_key: str) -> bool:
    return any(
        event.kind == "note" and isinstance((payload := _inner(event)), Mapping)
        and payload.get("record_type") == "owner_signal_journal"
        and str(payload.get("signal_key", "")) == signal_key
        and str(payload.get("action", "")).casefold() == "took"
        for event in events
    )


def stock(context: ApiContext, raw_symbol: str) -> Response:
    symbol = raw_symbol.upper().removesuffix("-EQ")
    candles: dict[str, dict[str, Any]] = {}
    stock_signals: list[dict[str, Any]] = []
    fires: list[dict[str, Any]] = []
    paper_trades: list[dict[str, Any]] = []
    events = _current_bar_events(context.event_log, symbol)
    events += _scoped(context.event_log, ("signal", "alert", "outcome"))
    for event in events:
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


def stock_bars(context: ApiContext, raw_symbol: str, query: Mapping[str, str]) -> Response:
    """Return corrected local candles and the engine's exact EMA convention."""

    start_seq = _max_seq(context.event_log)
    symbol = raw_symbol.upper().removesuffix("-EQ")
    timeframe = query.get("tf", "15m").strip() or "15m"
    by_time: dict[str, dict[str, Any]] = {}
    minute_rows: dict[str, dict[str, Any]] = {}
    found_symbol = False
    all_events = _current_bar_events(context.event_log, symbol)
    all_events += _scoped(context.event_log, ("signal", "drift", "readiness"))
    for event in all_events:
        payload = _inner(event)
        if isinstance(payload, Mapping) and _symbol(payload) == symbol:
            found_symbol = True
        if event.kind not in {"bar", "bar_correction"}:
            continue
        field = "bar" if event.kind == "bar" else "after"
        bar = event.payload.get(field)
        if not isinstance(bar, Mapping) or _symbol(bar) != symbol:
            continue
        found_symbol = True
        stamp = str(bar.get("minute_start", bar.get("t", "")))
        bar_timeframe = str(bar.get("timeframe", "1m"))
        if stamp and bar_timeframe == "1m":
            minute_rows[stamp] = dict(bar)
        if stamp and bar_timeframe == timeframe:
            by_time[stamp] = dict(bar)
    if not found_symbol:
        return _json(404, {"error": "unknown_symbol", "symbol": symbol})

    rows = [by_time[key] for key in sorted(by_time)]
    if not rows and timeframe != "1m":
        rows = _aggregate_chart_bars([minute_rows[key] for key in sorted(minute_rows)], timeframe)
    closes = np.asarray([float(row.get("close", row.get("c"))) for row in rows], dtype=float)
    values = {period: strategy_dsl.ema(closes, period) for period in (13, 20, 200)}
    candles: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        candle = {
            "time": str(row.get("minute_start", row.get("t", ""))),
            "open": float(row.get("open", row.get("o"))),
            "high": float(row.get("high", row.get("h"))),
            "low": float(row.get("low", row.get("l"))),
            "close": float(row.get("close", row.get("c"))),
            "volume": float(row.get("volume", row.get("v", 0.0)) or 0.0),
        }
        for period, series in values.items():
            value = float(series[index])
            candle[f"ema{period}"] = round(value, 8) if np.isfinite(value) else None
        candles.append(candle)
    return _json(200, {
        "symbol": symbol,
        "timeframe": timeframe,
        "candles": candles,
        "last_event_seq": start_seq,
        "trust": {**_stock_trust(all_events, candles, timeframe, _now(context).astimezone(IST)),
                  "readiness": _live_readiness(context, _now(context))},
    })


def stock_fires(context: ApiContext, raw_symbol: str) -> Response:
    """Return every locally recorded Active/Shadow fire and its paper outcome."""

    start_seq = _max_seq(context.event_log)
    symbol = raw_symbol.upper().removesuffix("-EQ")
    events = _scoped(context.event_log, ("signal", "alert", "trade_open", "outcome", "note"))
    current_bars = _current_bar_events(context.event_log, symbol)
    latest_close: float | None = None
    for bar_event in current_bars:
        bar = bar_event.payload.get("bar", {})
        if (isinstance(bar, Mapping) and _symbol(bar) == symbol
                and str(bar.get("timeframe", "1m")) == "1m"):
            value = bar.get("close", bar.get("c"))
            try:
                latest_close = float(value)
            except (TypeError, ValueError):
                pass
    found_symbol = False
    outcomes: dict[str, Mapping[str, Any]] = {}
    opened: dict[str, Mapping[str, Any]] = {}
    for event in events:
        payload = _inner(event)
        if isinstance(payload, Mapping) and _symbol(payload) == symbol:
            found_symbol = True
        if event.kind == "outcome" and isinstance(payload, Mapping):
            key = str(event.payload.get("key", payload.get("key", "")))
            if key:
                outcomes[key] = payload
        elif event.kind == "trade_open" and isinstance(payload, Mapping):
            key = str(event.payload.get("key", payload.get("signal_key", ""))).removeprefix("trade-open:")
            if key:
                opened[key] = payload
    if not found_symbol:
        return _json(404, {"error": "unknown_symbol", "symbol": symbol})

    state_by_strategy = _strategy_states(context)
    fires: list[dict[str, Any]] = []
    for event in events:
        payload = _inner(event)
        if event.kind != "alert" or not isinstance(payload, Mapping) or _symbol(payload) != symbol:
            continue
        strategy = str(payload.get("strategy_id", payload.get("strategy", "")))
        state = str(payload.get("strategy_state", payload.get("state", state_by_strategy.get(strategy, ""))))
        if state and state not in {"Active", "Shadow"}:
            continue
        key = str(event.payload.get("key", payload.get("key", "")))
        outcome = outcomes.get(key, {})
        row = {"seq": event.seq, "key": key, **dict(payload)}
        if key in opened:
            row.update(dict(opened[key]))
        row["strategy"] = strategy
        row["state"] = state or "Active"
        row["side"] = _side_name(payload.get("direction", payload.get("side", "long")))
        row["time"] = str(payload.get("bar_time", payload.get("entry_time", event.created_at)))
        row = s68.lifecycle_for_row(row, outcome or None, latest_close, _now(context))
        row["outcome"] = row["lifecycle"]
        fires.append(row)
    fires.sort(key=lambda row: (str(row.get("time", "")), int(row.get("seq", 0))))
    today_day = (context.today or _now(context).astimezone(IST).date()).isoformat()
    today_fires = [row for row in fires if str(row.get("bar_time", row.get("time", ""))).startswith(today_day)]
    return _json(200, {
        "symbol": symbol,
        "last_event_seq": start_seq,
        "fires": fires,
        "today_fires": today_fires,
        "open_plan": _open_plan(fires, outcomes),
        "timeline": [{"time": row["time"], "strategy": row["strategy"], "state": row["state"],
                      "side": row["side"], "outcome": row["outcome"]} for row in fires],
    })


def _strategy_states(context: ApiContext) -> dict[str, str]:
    try:
        inventory = context.strategy_library.load(record=False)
        return {strategy_id: str(strategy.state) for strategy_id, strategy in inventory.strategies.items()}
    except (AttributeError, OSError, TypeError, ValueError):
        return {}


def _open_plan(fires: list[dict[str, Any]], outcomes: Mapping[str, Mapping[str, Any]]) -> dict[str, Any] | None:
    for row in reversed(fires):
        if str(row.get("key", "")) in outcomes:
            continue
        entry = row.get("entry", row.get("entry_price"))
        stop = row.get("stop", row.get("stop_price"))
        target = row.get("target", row.get("target_price"))
        if entry is None or stop is None or target is None:
            continue
        entry_value, stop_value, target_value = float(entry), float(stop), float(target)
        risk = abs(entry_value - stop_value)
        reward = abs(target_value - entry_value)
        return {
            "strategy": row.get("strategy"), "state": row.get("state"), "side": row.get("side"),
            "entry": entry_value, "stop": stop_value, "target": target_value,
            "r": round(reward / risk, 4) if risk else None,
            "size_hint": f"Risk budget ÷ ₹{risk:.2f} per share" if risk else "No valid risk distance",
            "source": "entry_levels",
        }
    return None


def _aggregate_chart_bars(rows: list[dict[str, Any]], timeframe: str) -> list[dict[str, Any]]:
    minute_match = re.fullmatch(r"(5|15|30|60)m", timeframe)
    if not minute_match and timeframe not in {"1d", "1w"}:
        return []
    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        try:
            stamp = _parse_time(row.get("minute_start", row.get("t"))).astimezone(IST)
        except (TypeError, ValueError):
            continue
        if minute_match:
            size = int(minute_match.group(1))
            session_start = stamp.replace(hour=9, minute=15, second=0, microsecond=0)
            offset = max(0, int((stamp - session_start).total_seconds() // 60))
            bucket_start = session_start + timedelta(minutes=(offset // size) * size)
            key = bucket_start.isoformat()
        elif timeframe == "1d":
            key = stamp.date().isoformat()
        else:
            key = (stamp.date() - timedelta(days=stamp.weekday())).isoformat()
        buckets.setdefault(key, []).append(row)
    answer: list[dict[str, Any]] = []
    for key in sorted(buckets):
        group = buckets[key]
        answer.append({
            "symbol": _symbol(group[0]), "timeframe": timeframe, "minute_start": key,
            "open": float(group[0].get("open", group[0].get("o"))),
            "high": max(float(row.get("high", row.get("h"))) for row in group),
            "low": min(float(row.get("low", row.get("l"))) for row in group),
            "close": float(group[-1].get("close", group[-1].get("c"))),
            "volume": sum(float(row.get("volume", row.get("v", 0.0)) or 0.0) for row in group),
        })
    return answer


def _stock_trust(events: Iterable[Event], candles: list[dict[str, Any]], timeframe: str,
                 now: datetime) -> dict[str, Any]:
    event_rows = list(events)
    readiness = _readiness_summary(event_rows)
    parity: bool | None = None
    for event in reversed(event_rows):
        payload = _inner(event)
        if not isinstance(payload, Mapping):
            continue
        if event.kind == "parity" or payload.get("record_type") == "parity":
            parity = bool(payload.get("ok", payload.get("match", False)))
            break
    last_bar = candles[-1]["time"] if candles else None
    fresh = False
    if last_bar:
        try:
            stamp = _parse_time(last_bar).astimezone(IST)
            allowance = {"1d": timedelta(days=2), "1w": timedelta(days=10)}.get(timeframe)
            if allowance is None:
                minutes = int(timeframe.removesuffix("m")) if timeframe.removesuffix("m").isdigit() else 1
                allowance = timedelta(minutes=minutes * 2 + 5)
            fresh = now - stamp <= allowance
        except (TypeError, ValueError):
            fresh = False
    return {
        "data_fresh": fresh,
        "last_bar": candles[-1]["time"] if candles else None,
        "parity_ok": parity,
        "readiness": readiness,
    }


def strategies(context: ApiContext) -> Response:
    start_seq = _max_seq(context.event_log)
    inventory = context.strategy_library.load(record=False)
    saved = context.strategy_library.state().get("strategies") or {}
    day = context.today or _now(context).astimezone(IST).date()
    history_start = (day - timedelta(days=35)).isoformat()
    history_signals = _scoped(context.event_log, ("signal",), created_at_min=history_start)
    history_alerts = _scoped(context.event_log, ("alert", "trade_open"), created_at_min=history_start)
    history_outcomes = _scoped(context.event_log, ("outcome",), created_at_min=history_start)
    scoreboard = {row["strategy"]: row for row in s68.strategy_scoreboard(
        history_signals, history_alerts, history_outcomes, day
    )}
    outcomes: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for event in history_outcomes:
        payload = _inner(event)
        if event.kind == "outcome" and isinstance(payload, Mapping):
            key = (str(payload.get("strategy_id", payload.get("strategy", ""))),
                   str(payload.get("strategy_version", payload.get("version", ""))))
            outcomes.setdefault(key, []).append(payload)
    recommendation_by_id = {item.strategy_id: item.as_dict() for item in _current_recommendations(context)}
    rows = []
    for strategy_id, strategy in sorted(inventory.strategies.items()):
        state_row = saved.get(strategy_id) or {}
        transitions = list(state_row.get("transitions") or [])
        version = str(strategy.version)
        paper = outcomes.get((strategy_id, version), [])
        rows.append({
            "id": strategy_id,
            "name": str(strategy.doc.get("name", strategy_id)),
            "side": strategy.direction,
            "timeframes": strategy.timeframes,
            "scope": _strategy_scope(strategy.doc),
            "state": strategy.state,
            "version": strategy.version,
            "last_transition": transitions[-1] if transitions else None,
            "drift_alerts_muted": alerts_muted(context.event_log, strategy_id, version),
            "alert_push_enabled": _alert_push_enabled(context, strategy_id, strategy.state),
            "recommendation": recommendation_by_id.get(strategy_id),
            "paper": {
                "closed": len(paper),
                "average_net_return_pct": _average(paper, "net_return_pct"),
                "average_r_multiple": _average(paper, "r_multiple"),
            },
            "scoreboard": scoreboard.get(strategy_id, {
                "strategy": strategy_id,
                "today": {"signals": 0, "triggered": 0, "closed": 0, "win_pct": None,
                          "net_r": 0.0, "avg_r": None},
                "last20": {"signals": 0, "triggered": 0, "closed": 0, "win_pct": None,
                           "net_r": 0.0, "avg_r": None},
            }),
        })
    rows.sort(key=lambda row: (-float(row["scoreboard"]["last20"]["net_r"]), row["id"]))
    return _json(200, {"strategies": rows, "last_event_seq": start_seq})


def strategy_versions(context: ApiContext, strategy_id: str) -> Response:
    versions = context.strategy_library.versions_of(strategy_id)
    if not versions:
        return _json(404, {"error": f"unknown strategy {strategy_id}"})
    state_row = (context.strategy_library.state().get("strategies") or {}).get(strategy_id) or {}
    saved_versions = state_row.get("versions") or {}
    rows = []
    for strategy in versions:
        saved = saved_versions.get(f"{strategy.version}:{strategy.sha256}") or {}
        transitions = list(saved.get("transitions") or [])
        rows.append({
            "id": strategy.id,
            "version": strategy.version,
            "definition_sha256": strategy.sha256,
            "state": strategy.state,
            "last_transition": transitions[-1] if transitions else None,
            "definition": strategy.doc,
        })
    current = versions[-1]
    paper = []
    for event in _scoped(context.event_log, ("outcome",)):
        payload = _inner(event)
        if (event.kind == "outcome" and isinstance(payload, Mapping)
                and str(payload.get("strategy_id", payload.get("strategy", ""))) == strategy_id
                and str(payload.get("strategy_version", payload.get("version", ""))) == str(current.version)):
            paper.append(payload)
    gate_rows = [row for row in _campaign_ledger(context).rows()
                 if str(row.get("strategy_id", "")) == strategy_id]
    recommendation = next((item.as_dict() for item in _current_recommendations(context)
                           if item.strategy_id == strategy_id), None)
    return _json(200, {
        "id": strategy_id,
        "name": str(current.doc.get("name", strategy_id)),
        "side": current.direction,
        "timeframes": current.timeframes,
        "scope": _strategy_scope(current.doc),
        "state": current.state,
        "alert_push_enabled": _alert_push_enabled(context, strategy_id, current.state),
        "definition_words": _definition_words(current.doc),
        "definition": current.doc,
        "versions": rows,
        "history": list(state_row.get("transitions") or []),
        "gate_rows": gate_rows,
        "paper": {
            "closed": len(paper),
            "average_net_return_pct": _average(paper, "net_return_pct"),
            "average_r_multiple": _average(paper, "r_multiple"),
        },
        "recommendation": recommendation,
    })


def recommendations(context: ApiContext) -> Response:
    """List pure recommendations; reading them never mutates lifecycle state."""

    return _json(200, {"recommendations": [item.as_dict() for item in _current_recommendations(context)]})


def universe(context: ApiContext) -> Response:
    """Return the configured live universe without contacting a provider."""

    day = (context.today or _now(context).astimezone(IST).date()).isoformat()
    source = context.universe
    if source is None:
        return _json(200, {"date": day, "symbols": []})
    try:
        symbols = list(source.effective_universe(day))
    except (AttributeError, OSError, TypeError, ValueError) as exc:
        return _json(503, {"error": "universe_unavailable", "detail": str(exc)})
    return _json(200, {"date": day, "symbols": symbols})


def processes(context: ApiContext) -> Response:
    lifecycle, detail = _process_status_rows(_process_status_events(context.event_log))
    readiness: dict[str, Any] | None = None
    process_events = _scoped(context.event_log, ("readiness", "note"))
    for event in process_events:
        payload = _inner(event)
        if isinstance(payload, Mapping) and (
            payload.get("record_type") == "readiness" or str(payload.get("kind", "")).upper().startswith("READINESS")
        ):
            readiness = {"seq": event.seq, **dict(payload)}
    rows = []
    for name in sorted(set(lifecycle) | set(detail)):
        life = lifecycle.get(name, {})
        child = detail.get(name, {})
        rows.append({
            "process": name,
            "lifecycle": life,
            "detail": child,
            **child,
            **life,
        })
    return _json(200, {"processes": rows, "oracle_readiness": readiness})


def why(context: ApiContext, query: Mapping[str, str]) -> Response:
    required = ("symbol", "tf", "strategy")
    if any(not query.get(name) for name in required):
        return _json(400, {"ok": False, "error": "symbol, tf, and strategy are required"})
    symbol = query["symbol"].upper().removesuffix("-EQ")
    wanted_bar = query.get("bar", "")
    wanted_key: str | None = None
    for event in _scoped(context.event_log, ("alert",)):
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
    for event in _scoped(context.event_log, ("trace",), newest_first=True):
        if event.kind == "trace" and str(event.payload.get("key", "")) == wanted_key:
            trace = event.payload.get("payload")
            if isinstance(trace, Mapping):
                trace = dict(trace)
                conditions = []
                for condition in trace.get("conditions", ()):
                    if not isinstance(condition, Mapping):
                        continue
                    expression = str(condition.get("expression", ""))
                    conditions.append({**dict(condition), "words": _rule_words(expression)})
                trace["conditions"] = conditions
            return _json(200, {"ok": True, "trace": trace,
                               "first_failing_condition": trace.get("first_failing_condition") if isinstance(trace, Mapping) else None})
    return _json(404, {"ok": False, "error": "fired signal trace not found"})


def events(context: ApiContext, query: Mapping[str, str]) -> Response:
    if any(name in query for name in ("page", "page_size", "kind")):
        try:
            page = int(query.get("page", "1"))
            page_size = int(query.get("page_size", "25"))
        except ValueError:
            return _json(400, {"error": "page and page_size must be integers"})
        if page < 1 or not 1 <= page_size <= 100:
            return _json(400, {"error": "page must be positive and page_size must be 1..100"})
        wanted = query.get("kind", "").strip()
        selected_kinds = (wanted,) if wanted else _API_EVENT_KINDS
        rows = _scoped(context.event_log, selected_kinds, limit=page * page_size, newest_first=True)
        kinds = sorted(set(_API_EVENT_KINDS) | ({wanted} if wanted else set()))
        start = (page - 1) * page_size
        selected = rows[start:start + page_size]
        return _json(200, {
            "events": [_event(event) for event in selected],
            "kinds": kinds,
            "page": page,
            "page_size": page_size,
            "total": len(rows),
            "has_more": start + page_size < len(rows),
        })
    try:
        since = max(0, int(query.get("since", "0")))
        wait_seconds = min(25.0, max(0.0, float(query.get("wait", "25"))))
    except ValueError:
        return _json(400, {"error": "since must be an integer and wait must be a number"})

    latest_seq = _max_seq(context.event_log)
    if since == 0 or latest_seq - since > 500:
        marker = f"id: {latest_seq}\n: caught-up\n\n".encode("utf-8")
        return 200, {"Content-Type": "text/event-stream; charset=utf-8",
                     "Cache-Control": "no-cache"}, (marker,)

    deadline = time.monotonic() + wait_seconds
    selected: list[Event] = []
    while True:
        candidates = _scoped(
            context.event_log, ("signal", "alert", "trade_open", "outcome", "note", "process_status"),
            seq_min=since + 1, limit=501,
        )
        selected = [event for event in candidates if _ui_relevant(event)][:500]
        if selected or time.monotonic() >= deadline:
            break
        time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))

    def stream() -> Iterator[bytes]:
        for event in selected:
            data = json.dumps(_compact_ui_event(event), ensure_ascii=False, separators=(",", ":"))
            yield f"id: {event.seq}\nevent: {event.kind}\ndata: {data}\n\n".encode("utf-8")

    return 200, {"Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-cache"}, stream()


_UI_NOTE_TYPES = frozenset({
    "owner_signal_journal", "owner_journal_note", "drift_pause", "drift_alert",
    "drift_recovery_proposed", "strategy_state", "strategy_alert_setting", "phone_push",
    "confirmation", "recommendation",
    "readiness",
})


def _ui_relevant(event: Event) -> bool:
    if event.kind in {"signal", "alert", "trade_open", "outcome"}:
        return True
    if event.kind == "process_status":
        return bool(event.payload.get("state_changed", True))
    if event.kind != "note":
        return False
    payload = _inner(event)
    return isinstance(payload, Mapping) and str(payload.get("record_type", "")) in _UI_NOTE_TYPES


def _compact_ui_event(event: Event) -> dict[str, Any]:
    payload = _inner(event)
    source = {**event.payload, **(dict(payload) if isinstance(payload, Mapping) else {})}
    row: dict[str, Any] = {"seq": event.seq, "kind": event.kind}
    symbol = source.get("symbol")
    strategy = source.get("strategy", source.get("strategy_id"))
    if symbol:
        row["symbol"] = symbol
    if strategy:
        row["strategy"] = strategy
    return row


def _handle_write(
    path: str,
    request: Mapping[str, Any],
    context: ApiContext,
    device_id: str,
    headers: Mapping[str, str],
) -> Response:
    try:
        body = _body(request)
    except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        response = _json(400, {"error": str(exc)})
        _audit(context, device_id, "invalid_request", {"path": path}, "rejected", response)
        return response

    idempotency_key = headers.get("idempotency-key", "").strip()
    if idempotency_key:
        replay = _idempotency_replay(context, device_id, idempotency_key)
        if replay is not None:
            _audit(context, device_id, "idempotency_replay", {"path": path}, "replayed", replay)
            return replay

    direct_action: str | None = None
    direct_args: dict[str, Any] = {}
    if path == "/api/v1/strategies":
        direct_action = "strategy_create"
        direct_args = {"strategy_id": str(body.get("id", ""))}
        try:
            strategy = context.strategy_library.create(body)
            response = _json(201, {"strategy": _created_strategy(strategy)})
            direct_result = "created"
        except (TypeError, ValueError, StrategyConfigError) as exc:
            response = _json(400, {"error": str(exc)})
            direct_result = "rejected"
    else:
        version_match = _STRATEGY_VERSIONS_PATH.fullmatch(path)
        if version_match:
            direct_action = "strategy_edit"
            strategy_id = unquote(version_match.group(1))
            direct_args = {"strategy_id": strategy_id}
            try:
                if "changes" in body:
                    extras = set(body) - {"changes"}
                    if extras:
                        raise StrategyConfigError(f"unknown field {sorted(extras)[0]}")
                    changes = body["changes"]
                else:
                    changes = body
                if not isinstance(changes, Mapping):
                    raise StrategyConfigError("changes must be an object")
                strategy = context.strategy_library.edit(strategy_id, changes)
                response = _json(201, {"strategy": _created_strategy(strategy)})
                direct_result = "created"
            except (TypeError, ValueError, StrategyConfigError) as exc:
                response = _json(400, {"error": str(exc)})
                direct_result = "rejected"
    if direct_action is not None:
        _audit(context, device_id, direct_action, direct_args, direct_result, response)
    else:
        match = _SIGNAL_ACTION_PATH.fullmatch(path)
        if match:
            response = _record_signal_action(
                context,
                unquote(match.group(1)),
                match.group(2),
                body,
                device_id,
            )
        else:
            match = _SIGNAL_TAKEN_PATH.fullmatch(path)
        if match and _SIGNAL_TAKEN_PATH.fullmatch(path):
            response = _request_confirmation(
                context,
                device_id,
                "signal_action",
                {"signal_key": unquote(match.group(1)), "action": "took",
                 "note": str(body.get("note", ""))},
            )
        elif not _SIGNAL_ACTION_PATH.fullmatch(path):
            action: str | None = None
            args: dict[str, Any] = {}
            match = _STRATEGY_STATE_PATH.fullmatch(path)
            if match:
                reason = str(body.get("reason", "")).strip()
                if len(reason) < 3:
                    response = _json(400, {"error": "reason must be at least 3 characters"})
                    action = None
                else:
                    action = "strategy_state"
                    args = {"strategy_id": unquote(match.group(1)), "to_state": body.get("to_state"),
                            "reason": reason}
            match = _STRATEGY_ALERTS_PATH.fullmatch(path)
            if match:
                strategy_id = unquote(match.group(1))
                strategy = context.strategy_library.load(record=False).strategies.get(strategy_id)
                enabled = body.get("enabled")
                reason = str(body.get("reason", "")).strip()
                if strategy is None:
                    response = _json(404, {"error": f"unknown strategy {strategy_id}"})
                    action = None
                elif not isinstance(enabled, bool):
                    response = _json(400, {"error": "enabled must be true or false"})
                    action = None
                elif len(reason) < 3:
                    response = _json(400, {"error": "reason must be at least 3 characters"})
                    action = None
                elif enabled and strategy.state != "Active":
                    response = _json(400, {"error": "only Active strategies can enable pushes"})
                    action = None
                else:
                    action = "strategy_alerts"
                    args = {"strategy_id": strategy_id, "version": strategy.version,
                            "enabled": enabled, "reason": reason}
            match = _DRIFT_APPROVAL_PATH.fullmatch(path)
            if match:
                action = "approve_recovery"
                args = {"strategy_id": unquote(match.group(1)), "version": unquote(match.group(2)),
                        "reason": body.get("reason", "")}
            match = _DRIFT_DECISION_PATH.fullmatch(path)
            if match:
                action = "drift_decision"
                args = {"decision_id": unquote(match.group(1)), "decision": match.group(2),
                        "strategy_id": str(body.get("strategy_id", "")),
                        "version": str(body.get("version", "")),
                        "reason": str(body.get("reason", ""))}
            match = _PROCESS_ACTION_PATH.fullmatch(path)
            if match:
                name = unquote(match.group(1))
                if name not in PROCESS_NAMES:
                    response = _json(400, {"error": f"unknown process: {name}"})
                    _audit(context, device_id, "process_control",
                           {"name": name, "command": match.group(2)}, "rejected", response)
                    action = None
                else:
                    action = "process_control"
                    args = {"name": name, "command": match.group(2)}
            match = _RECOMMENDATION_APPLY_PATH.fullmatch(path)
            if match:
                strategy_id = unquote(match.group(1))
                item = next((row for row in _current_recommendations(context)
                             if row.strategy_id == strategy_id), None)
                if item is None:
                    response = _json(404, {"error": f"no recommendation for strategy {strategy_id}"})
                    _audit(context, device_id, "apply_recommendation", {"strategy_id": strategy_id},
                           "rejected", response)
                    action = None
                elif item.target_state is None:
                    response = _json(400, {"error": f"{item.badge} does not change strategy state"})
                    _audit(context, device_id, "apply_recommendation", {"strategy_id": strategy_id},
                           "rejected", response)
                    action = None
                else:
                    owner_reason = str(body.get("reason", "")).strip()
                    if len(owner_reason) < 3:
                        response = _json(400, {"error": "reason must be at least 3 characters"})
                        _audit(context, device_id, "apply_recommendation",
                               {"strategy_id": strategy_id, "reason": owner_reason}, "rejected", response)
                        action = None
                        item = None
                if item is not None and item.target_state is not None:
                    action = "apply_recommendation"
                    args = {"strategy_id": item.strategy_id, "version": item.version,
                            "badge": item.badge, "target_state": item.target_state,
                            "reasons": list(item.reasons), "owner_reason": owner_reason}
            match = _JOURNAL_NOTE_PATH.fullmatch(path)
            if match:
                note = body.get("note")
                if not isinstance(note, str):
                    response = _json(400, {"error": "note must be a string"})
                    action = None
                elif len(note) > 2_000:
                    response = _json(400, {"error": "note must be at most 2000 characters"})
                    action = None
                else:
                    signal_key = unquote(match.group(1))
                    if not _is_taken(_scoped(context.event_log, ("note",)), signal_key):
                        response = _json(404, {"error": "taken_trade_not_found"})
                        action = None
                    else:
                        action = "journal_note"
                        args = {"signal_key": signal_key, "note": note.strip()}
            match = _DEVICE_REVOKE_PATH.fullmatch(path)
            if match:
                token_id = unquote(match.group(1))
                device = next((item for item in context.token_store.devices()
                               if str(item.get("id")) == token_id), None)
                if device is None:
                    response = _json(404, {"error": "device_not_found"})
                    _audit(context, device_id, "device_revoke", {"device_id": token_id}, "rejected", response)
                    action = None
                elif bool(device.get("revoked")):
                    response = _json(409, {"error": "device_already_revoked"})
                    _audit(context, device_id, "device_revoke", {"device_id": token_id}, "rejected", response)
                    action = None
                else:
                    action = "device_revoke"
                    args = {"device_id": token_id, "device_name": str(device.get("name", ""))}
            if action is None:
                read_only = path in {"/api/v1/health", "/api/v1/signals", "/api/v1/processes",
                                     "/api/v1/why", "/api/v1/events", "/api/v1/recommendations",
                                     "/api/v1/universe", "/api/v1/alerts", "/api/v1/journal"} \
                    or bool(_STOCK_PATH.fullmatch(path)) \
                    or bool(_STRATEGY_PATH.fullmatch(path))
                if (not _RECOMMENDATION_APPLY_PATH.fullmatch(path)
                        and not _STRATEGY_STATE_PATH.fullmatch(path)
                        and not _STRATEGY_ALERTS_PATH.fullmatch(path)
                        and not _DRIFT_DECISION_PATH.fullmatch(path)
                        and not _PROCESS_ACTION_PATH.fullmatch(path)
                        and not _JOURNAL_NOTE_PATH.fullmatch(path)
                        and not _DEVICE_REVOKE_PATH.fullmatch(path)):
                    response = (_json(405, {"error": "method_not_allowed"}, {"Allow": "GET"}) if read_only
                                else _json(404, {"error": "not_found"}))
                    _audit(context, device_id, "unknown_write", {"path": path}, "rejected", response)
            else:
                response = _request_confirmation(context, device_id, action, args)

    if idempotency_key:
        _audit(context, device_id, "idempotency_result", {"key": idempotency_key, "path": path},
               "stored", response, idempotency_key=idempotency_key)
    return response


def _created_strategy(strategy: Any) -> dict[str, Any]:
    return {"id": strategy.id, "version": strategy.version, "state": strategy.state,
            "definition_sha256": strategy.sha256, "definition": strategy.doc}


def _record_signal_action(
    context: ApiContext,
    signal_key: str,
    action: str,
    body: Mapping[str, Any],
    device_id: str,
) -> Response:
    args = {"signal_key": signal_key, "action": action, "note": str(body.get("note", ""))}
    journal_key = f"owner-journal|{signal_key}|{action}"
    first = next((event for event in _scoped(context.event_log, ("note",))
                  if event.kind == "note" and event.payload.get("key") == journal_key), None)
    if first is None:
        context.event_log.append_note(journal_key, {
            "record_type": "owner_signal_journal",
            "signal_key": signal_key,
            "action": action,
            "note": args["note"],
            "device_id": device_id,
            "created": _iso(_now(context)),
        })
        result = "recorded"
    else:
        result = "already_recorded"
    response = _json(200, {"ok": True, "signal_key": signal_key, "action": action, "result": result})
    _audit(context, device_id, f"signal_{action}", args, result, response)
    return response


def _request_confirmation(context: ApiContext, device_id: str, action: str, args: Mapping[str, Any]) -> Response:
    now = _now(context)
    # This ID is also a positional CLI argument. token_urlsafe() may begin
    # with '-' and is then parsed as an option by ``gplm approve``.
    confirmation_id = secrets.token_hex(12)
    action_token = secrets.token_urlsafe(32)
    record = {
        "confirmation_id": confirmation_id,
        "action": action,
        "args": dict(args),
        "requested_by": device_id,
        "created": _iso(now),
        "expires": _iso(now + _CONFIRM_TTL),
        # Keep injected-clock precision internally. Public timestamps remain the
        # stable seconds-resolution API contract, but expiry is elapsed >= 120 s.
        "created_precise": now.isoformat(timespec="microseconds"),
        "action_token_hash": _token_hash(action_token),
    }
    response = _json(202, {key: record[key] for key in (
        "confirmation_id", "action", "args", "requested_by", "created", "expires"
    )})
    _audit(context, device_id, action, dict(args), "requested", response, confirmation=record)
    confirm_url = (
        f"{context.public_base_url.rstrip('/')}/api/v1/confirmations/{quote(confirmation_id)}/confirm"
        f"?token={quote(action_token)}"
    )
    if context.notifier is not None:
        context.notifier.publish({
            "title": "Stock GPLM confirmation",
            "message": f"Approve {action} before {_iso(now + _CONFIRM_TTL)}",
            "confirmation_id": confirmation_id,
            "confirm_url": confirm_url,
            "actions": f"http, Confirm, {confirm_url}, method=POST",
        })
    return response


def pending_confirmations(context: ApiContext) -> list[dict[str, Any]]:
    now = _now(context)
    rows: list[dict[str, Any]] = []
    for record in _confirmation_requests(context).values():
        confirmation_id = str(record["confirmation_id"])
        if _confirmation_finished(context, confirmation_id):
            continue
        if _confirmation_expired(record, now):
            continue
        rows.append({key: record[key] for key in (
            "confirmation_id", "action", "args", "requested_by", "created", "expires"
        )})
    return sorted(rows, key=lambda row: str(row["created"]))


def confirm_pending(context: ApiContext, confirmation_id: str, device_id: str) -> Response:
    record = _confirmation_requests(context).get(confirmation_id)
    if record is None:
        response = _json(404, {"error": "confirmation_not_found"})
        _audit(context, device_id, "confirmation", {"confirmation_id": confirmation_id}, "rejected", response)
        return response
    args = dict(record.get("args") or {})
    action = str(record.get("action", ""))
    if _confirmation_finished(context, confirmation_id):
        response = _json(410, {"error": "confirmation_gone"})
        _audit(context, device_id, action, args, "rejected", response, confirmation_id=confirmation_id)
        return response
    if _confirmation_expired(record, _now(context)):
        response = _json(410, {"error": "confirmation_expired"})
        _audit(context, device_id, action, args, "expired", response, confirmation_id=confirmation_id)
        return response

    claim_key = f"confirmation-claim|{confirmation_id}"
    claim = context.event_log.append_note(claim_key, {"confirmation_id": confirmation_id})
    if claim is None:
        response = _json(410, {"error": "confirmation_gone"})
        _audit(context, device_id, action, args, "rejected", response, confirmation_id=confirmation_id)
        return response
    response = _execute_confirmation(context, action, args)
    result = "confirmed" if response[0] < 400 else "rejected"
    _audit(context, device_id, action, args, result, response, confirmation_id=confirmation_id)
    return response


def _execute_confirmation(context: ApiContext, action: str, args: Mapping[str, Any]) -> Response:
    try:
        if action == "signal_action":
            return _record_signal_action(
                context,
                str(args["signal_key"]),
                str(args["action"]),
                {"note": str(args.get("note", ""))},
                "confirmed-owner",
            )
        if action == "journal_note":
            signal_key = str(args["signal_key"])
            if not _is_taken(_scoped(context.event_log, ("note",)), signal_key):
                return _json(404, {"ok": False, "error": "taken_trade_not_found"})
            context.event_log.append_note(
                f"journal-note|{signal_key}|{secrets.token_urlsafe(8)}",
                {"record_type": "owner_journal_note", "signal_key": signal_key,
                 "note": str(args.get("note", "")), "actor": "owner",
                 "created": _iso(_now(context))},
            )
            return _json(200, {"ok": True, "signal_id": signal_key,
                               "note": str(args.get("note", ""))})
        if action == "drift_decision":
            decision = str(args.get("decision", ""))
            decision_id = str(args.get("decision_id", ""))
            if decision not in {"resume", "keep-paused"} or not decision_id:
                return _json(400, {"ok": False, "error": "invalid drift decision"})
            if decision == "resume":
                approved = approve_recovery(
                    context.event_log,
                    str(args.get("strategy_id", "")),
                    str(args.get("version", "")),
                    actor="owner",
                    reason=str(args.get("reason", "")),
                )
                if not approved:
                    return _json(400, {"ok": False, "error": "strategy version is not muted"})
            context.event_log.append_note(
                f"drift-owner-decision|{decision_id}",
                {"record_type": "drift_owner_decision", "decision_id": decision_id,
                 "decision": decision, "strategy_id": str(args.get("strategy_id", "")),
                 "version": str(args.get("version", "")), "actor": "owner",
                 "reason": str(args.get("reason", ""))},
            )
            return _json(200, {"ok": True, "decision_id": decision_id, "decision": decision})
        if action == "strategy_state":
            adapter = type("TransitionAdapter", (), {
                "strategy_library": context.strategy_library,
                "pending_strategy_effective": {},
            })()
            status, payload = strategy_transition_response(
                adapter,
                str(args["strategy_id"]),
                {"to_state": args.get("to_state", ""), "reason": args.get("reason", "")},
                _now(context).astimezone(IST),
            )
            return _json(status, payload)
        if action == "approve_recovery":
            approved = approve_recovery(
                context.event_log,
                str(args["strategy_id"]),
                str(args["version"]),
                actor="owner",
                reason=str(args.get("reason", "")),
            )
            if not approved:
                return _json(400, {"ok": False, "error": "strategy version is not muted"})
            return _json(200, {"ok": True, "approved": True})
        if action == "process_control":
            if context.supervisor_client is None:
                return _json(503, {"error": "supervisor_unavailable"})
            command = str(args["command"])
            name = str(args["name"])
            if name not in PROCESS_NAMES or command not in {"start", "stop", "restart"}:
                return _json(400, {"error": f"unknown process action: {name} {command}"})
            if name == "api" and command == "restart":
                context.after_response.append(lambda: context.supervisor_client.restart("api"))
                return _json(200, {"ok": True, "status": "restart_scheduled"})
            snapshot = getattr(context.supervisor_client, command)(name)
            return _json(200, {"ok": True, "status": snapshot})
        if action == "apply_recommendation":
            effective = _now(context).astimezone(IST).replace(second=0, microsecond=0) + timedelta(minutes=1)
            reasons = [str(item) for item in args.get("reasons", ())]
            if str(args.get("owner_reason", "")).strip():
                reasons.append(f"Owner reason: {str(args['owner_reason']).strip()}")
            record = context.strategy_library.transition(
                str(args["strategy_id"]),
                str(args["target_state"]),
                effective_from_bar=effective.isoformat(timespec="minutes"),
                actor="recommender",
                reason="; ".join(reasons),
                version=int(args["version"]),
            )
            return _json(200, {"ok": True, "recommendation": args.get("badge"),
                               "transition": record.as_dict()})
        if action == "strategy_alerts":
            strategy_id = str(args["strategy_id"])
            strategy = context.strategy_library.load(record=False).strategies.get(strategy_id)
            enabled = bool(args.get("enabled"))
            if strategy is None:
                return _json(404, {"ok": False, "error": f"unknown strategy {strategy_id}"})
            if enabled and strategy.state != "Active":
                return _json(400, {"ok": False, "error": "only Active strategies can enable pushes"})
            context.event_log.append_note(
                f"strategy-alert-setting|{strategy_id}|{secrets.token_urlsafe(8)}",
                {"record_type": "strategy_alert_setting", "strategy_id": strategy_id,
                 "version": int(args["version"]), "enabled": enabled,
                 "reason": str(args.get("reason", "")), "actor": "owner"},
            )
            return _json(200, {"ok": True, "strategy_id": strategy_id, "enabled": enabled})
        if action == "device_revoke":
            token_id = str(args["device_id"])
            if not context.token_store.revoke(token_id):
                return _json(409, {"ok": False, "error": "device_already_revoked"})
            context.csrf_tokens.pop(token_id, None)
            return _json(200, {"ok": True, "device_id": token_id, "revoked": True})
    except (KeyError, PermissionError, ValueError, StrategyConfigError) as exc:
        return _json(400, {"ok": False, "error": str(exc)})
    except Exception as exc:  # the supervisor client exposes a RuntimeError subclass
        return _json(503, {"ok": False, "error": str(exc)})
    return _json(400, {"ok": False, "error": "unknown confirmation action"})


def _current_recommendations(context: ApiContext) -> list[Recommendation]:
    source = (context.recommendation_provider() if context.recommendation_provider is not None
              else _recorded_recommendation_evidence(context))
    return recommend_all(source)


def _recorded_recommendation_evidence(context: ApiContext) -> list[dict[str, Any]]:
    """Join the immutable gate ledger with paper/drift events for API reads."""

    inventory = context.strategy_library.load(record=False)
    ledger = _campaign_ledger(context)
    gate_rows = ledger.rows()
    verdicts = ledger.verdicts()
    events = _scoped(context.event_log, ("outcome", "note", "drift"))
    evidence: list[dict[str, Any]] = []
    for strategy_id, strategy in sorted(inventory.strategies.items()):
        matched = [row for row in gate_rows
                   if str(row.get("strategy_id")) == strategy_id
                   and int(row.get("version", 0)) == strategy.version
                   and str(row.get("sha", "")) == strategy.sha256]
        metrics = [row.get("metrics") for row in matched if isinstance(row.get("metrics"), Mapping)]
        counts = [int(row.get("trade_count", 0)) for row in metrics]
        total = sum(counts)
        weighted = sum(float(row.get("average_net_r", 0.0)) * count
                       for row, count in zip(metrics, counts, strict=True))
        factors = [float(row["profit_factor"]) for row in metrics if row.get("profit_factor") is not None]
        outcomes: list[Mapping[str, Any]] = []
        parity: bool | None = None
        for event in events:
            payload = _inner(event)
            if not isinstance(payload, Mapping):
                continue
            same = (str(payload.get("strategy_id", payload.get("strategy", ""))) == strategy_id
                    and str(payload.get("strategy_version", payload.get("version", ""))) == str(strategy.version))
            if event.kind == "outcome" and same:
                outcomes.append(payload)
            if event.kind == "note" and same and payload.get("record_type") in {"parity", "parity_status"}:
                parity = bool(payload.get("ok", payload.get("equal", False)))
        sessions = {str(row.get("entry_time", row.get("exit_time", "")))[:10]
                    for row in outcomes if row.get("entry_time") or row.get("exit_time")}
        muted = alerts_muted(context.event_log, strategy_id, str(strategy.version))
        paper_average = _average(outcomes, "r_multiple")
        if paper_average is None:
            paper_average = _average(outcomes, "net_return_pct")
        evidence.append({
            "strategy_id": strategy_id,
            "version": strategy.version,
            "state": strategy.state,
            "gate_complete": bool(matched),
            "bh_verdict": bool(matched) and all(verdicts.get(_ledger_key(row), False) for row in matched),
            "economic_verdict": bool(matched) and all(
                bool((row.get("economic_gate") or {}).get("passed", False)) for row in metrics
            ),
            "trade_count": total,
            "average_net_r": None if not total else weighted / total,
            "profit_factor": min(factors) if factors else None,
            "paper_trades": len(outcomes),
            "paper_sessions": len(sessions),
            "daily_replay_equal": parity,
            "paper_inside_expected_range": (not muted) if len(outcomes) >= 20 else None,
            "drift_alerts_muted": muted,
            "paper_average_net_r": paper_average,
        })
    return evidence


def _ledger_key(row: Mapping[str, Any]) -> str:
    from ..gate_stats import ledger_identity

    return ledger_identity(row)


def _audit(
    context: ApiContext,
    device_id: str,
    action: str,
    args: Mapping[str, Any],
    result: str,
    response: Response,
    **extra: Any,
) -> None:
    status, _headers_out, raw = response
    body = json.loads(raw.decode("utf-8")) if isinstance(raw, bytes) else {"stream": True}
    context.event_log._append_event("audit", {  # audit is permanent under the S22 compaction contract
        "device_id": device_id,
        "action": action,
        "args": dict(args),
        "result": result,
        "response": {"status": status, "body": body},
        **extra,
    })


def _idempotency_replay(context: ApiContext, device_id: str, key: str) -> Response | None:
    for event in _scoped(context.event_log, ("audit",)):
        if event.kind != "audit" or event.payload.get("idempotency_key") != key:
            continue
        if event.payload.get("device_id") != device_id:
            continue
        response = event.payload.get("response") or {}
        return _json(int(response.get("status", 500)), response.get("body", {}))
    return None


def _confirmation_requests(context: ApiContext) -> dict[str, Mapping[str, Any]]:
    records: dict[str, Mapping[str, Any]] = {}
    for event in _scoped(context.event_log, ("audit",)):
        if event.kind != "audit" or event.payload.get("result") != "requested":
            continue
        confirmation = event.payload.get("confirmation")
        if isinstance(confirmation, Mapping):
            records[str(confirmation.get("confirmation_id", ""))] = confirmation
    return records


def _confirmation_finished(context: ApiContext, confirmation_id: str) -> bool:
    return any(
        event.kind == "note" and event.payload.get("key") == f"confirmation-claim|{confirmation_id}"
        for event in _scoped(context.event_log, ("note",))
    )


def _confirmation_expired(record: Mapping[str, Any], now: datetime) -> bool:
    """The injected context clock owns the explicit 120-second boundary."""

    created = _parse_time(record.get("created_precise", record["created"]))
    return now - created >= _CONFIRM_TTL


def _valid_action_token(context: ApiContext, confirmation_id: str, token: str) -> bool:
    record = _confirmation_requests(context).get(confirmation_id)
    return bool(record and hmac.compare_digest(str(record.get("action_token_hash", "")), _token_hash(token)))


def _today_bars(events: Iterable[Event], day: str) -> dict[str, list[dict[str, Any]]]:
    rows: dict[str, dict[str, dict[str, Any]]] = {}
    for event in events:
        if event.kind not in {"bar", "bar_correction"}:
            continue
        field = "bar" if event.kind == "bar" else "after"
        payload = event.payload.get(field)
        if not isinstance(payload, Mapping) or _event_day(payload, event.created_at) != day:
            continue
        symbol = _symbol(payload)
        stamp = str(payload.get("minute_start", payload.get("t", event.created_at)))
        rows.setdefault(symbol, {})[stamp] = dict(payload)
    return {symbol: [by_time[key] for key in sorted(by_time)] for symbol, by_time in rows.items()}


def _today_universes(context: ApiContext, day: str) -> dict[str, dict[str, Any]]:
    result = {
        "nifty200": {"label": "Nifty 200", "available": False, "symbols": []},
        "nifty50": {"label": "Nifty 50", "available": False, "symbols": []},
        "my": {"label": "My watchlist", "available": True, "storage": "browser", "symbols": []},
        "fno": {"label": "F&O stocks", "available": False, "symbols": []},
    }
    source = context.universe
    if source is None:
        return result
    try:
        result["nifty200"].update(available=True, symbols=list(source.effective_universe(day)))
        base = source._base()  # LiveUniverse is the audited parser; no provider file is changed here.
        groups = base[1] if isinstance(base, tuple) and len(base) > 1 else {}
        for key, values in dict(groups).items():
            normal = re.sub(r"[^A-Z0-9]", "", str(key).upper())
            if normal == "NIFTY50":
                result["nifty50"].update(available=True, symbols=list(values))
            if normal in {"FNO", "NIFTYFNO", "FUTURESOPTIONS"} or normal.endswith("FOSTOCKS"):
                result["fno"].update(available=True, symbols=list(values))
    except (AttributeError, OSError, TypeError, ValueError):
        pass
    return result


def _selected_symbols(query: Mapping[str, str], universes: Mapping[str, Mapping[str, Any]]) -> set[str]:
    explicit = {_symbol({"symbol": value}) for value in _csv_values(query.get("symbols", ""))}
    if explicit:
        return explicit
    selected = query.get("watchlist", "nifty200").casefold()
    row = universes.get(selected, universes.get("nifty200", {}))
    return {_symbol({"symbol": value}) for value in row.get("symbols", [])}


def _index_summary(
    name: str, aliases: Iterable[str], bars: Mapping[str, list[dict[str, Any]]]
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for alias in aliases:
        rows = bars.get(re.sub(r"-EQ$", "", alias.upper()), [])
        if rows:
            break
    closes = [float(row.get("close", row.get("c"))) for row in rows
              if row.get("close", row.get("c")) is not None]
    if not closes:
        return {"name": name, "available": False, "sparkline": [], "trend_vs_ema20": None}
    latest = closes[-1]
    first_row = rows[0]
    base = first_row.get("prev_close", first_row.get("previous_close", first_row.get("open", first_row.get("o"))))
    base_value = float(base) if base not in (None, 0, "") else closes[0]
    ema = closes[0]
    alpha = 2.0 / 21.0
    for close in closes[1:]:
        ema = alpha * close + (1.0 - alpha) * ema
    return {
        "name": name,
        "available": True,
        "last": latest,
        "change_pct": round((latest / base_value - 1.0) * 100.0, 3) if base_value else None,
        "ema20": round(ema, 4),
        "trend_vs_ema20": "above" if latest >= ema else "below",
        "sparkline": closes[-120:],
        "asof": str(rows[-1].get("minute_start", rows[-1].get("t", ""))),
    }


def _breadth(bars: Mapping[str, list[dict[str, Any]]], symbols: set[str]) -> dict[str, int]:
    advancing = declining = unchanged = 0
    for symbol in symbols:
        rows = bars.get(symbol, [])
        if not rows:
            continue
        latest = rows[-1]
        close = latest.get("close", latest.get("c"))
        base = latest.get("prev_close", latest.get("previous_close"))
        if base is None:
            base = rows[0].get("open", rows[0].get("o", rows[0].get("close", rows[0].get("c"))))
        if close is None or base is None:
            continue
        if float(close) > float(base):
            advancing += 1
        elif float(close) < float(base):
            declining += 1
        else:
            unchanged += 1
    return {"advancers": advancing, "decliners": declining, "unchanged": unchanged,
            "covered": advancing + declining + unchanged, "selected": len(symbols)}


def _sector_summaries(
    events: Iterable[Event],
    bars: Mapping[str, list[dict[str, Any]]],
    signal_counts: Mapping[str, int],
    day: str,
) -> list[dict[str, Any]]:
    explicit: dict[str, dict[str, Any]] = {}
    for event in events:
        payload = _inner(event)
        if not isinstance(payload, Mapping) or _event_day(payload, event.created_at) != day:
            continue
        if event.kind == "sector" or payload.get("record_type") == "sector_summary":
            name = str(payload.get("sector", payload.get("name", ""))).strip()
            if name:
                explicit[name] = {"name": name, "change_pct": payload.get("change_pct"),
                                  "signal_count": int(payload.get("signal_count", 0) or 0)}
    if explicit:
        return [explicit[key] for key in sorted(explicit)]
    grouped: dict[str, list[tuple[float, int]]] = {}
    for symbol, rows in bars.items():
        if not rows:
            continue
        latest = rows[-1]
        sector = str(latest.get("sector", "")).strip()
        close = latest.get("close", latest.get("c"))
        base = latest.get("prev_close", latest.get("previous_close", rows[0].get("open", rows[0].get("o"))))
        if not sector or close is None or base in (None, 0, ""):
            continue
        grouped.setdefault(sector, []).append(((float(close) / float(base) - 1.0) * 100.0,
                                                signal_counts.get(symbol, 0)))
    return [{"name": name, "change_pct": round(sum(value for value, _ in rows) / len(rows), 3),
             "signal_count": sum(count for _, count in rows)} for name, rows in sorted(grouped.items())]


def _readiness_history(events: Iterable[Event], today: date) -> list[dict[str, Any]]:
    snapshots: dict[str, dict[str, Any]] = {}
    for event in events:
        payload = _inner(event)
        if not isinstance(payload, Mapping):
            continue
        states = payload.get("states")
        step_name = str(payload.get("step", payload.get("state", ""))).upper()
        is_readiness = (
            event.kind == "readiness"
            or str(payload.get("record_type", "")) == "readiness"
            or isinstance(states, Mapping)
            or step_name in _READINESS_STEPS
        )
        if not is_readiness:
            continue
        day = str(payload.get("date") or payload.get("updated_at") or payload.get("at")
                  or event.created_at)[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            continue
        row = snapshots.setdefault(day, {"date": day, "steps": {}})
        row.update({key: value for key, value in payload.items() if key != "states"})
        if isinstance(states, Mapping):
            for name in _READINESS_STEPS:
                value = states.get(name)
                if isinstance(value, Mapping):
                    row["steps"][name] = _readiness_step(value)
        elif step_name in _READINESS_STEPS:
            row["steps"][step_name] = _readiness_step(payload)

    from datetime import datetime as _dt, time as _time
    from ..research_process import is_trading_day  # NSE calendar, not just weekdays

    trading_days: list[date] = []
    cursor = today
    while len(trading_days) < 10:
        if is_trading_day(_dt.combine(cursor, _time(12, 0))):
            trading_days.append(cursor)
        cursor -= timedelta(days=1)
    output: list[dict[str, Any]] = []
    for day in trading_days:
        key = day.isoformat()
        recorded = snapshots.get(key, {})
        steps = dict(recorded.get("steps") or {})
        missing = not bool(steps)
        for name in _READINESS_STEPS:
            steps.setdefault(name, {
                "status": "missing", "message": "No readiness event recorded",
                "deadline": "08:45" if name != "FIRST_DATA_RECEIVED" else "09:16",
            })
        output.append({
            "date": key,
            "missing": missing,
            "state": "missing" if missing else str(recorded.get("state", recorded.get("status", "pending"))),
            "updated_at": recorded.get("updated_at"),
            "steps": steps,
        })
    return output


def _readiness_step(value: Mapping[str, Any]) -> dict[str, Any]:
    status = str(value.get("status", "pending")).casefold()
    if status not in {"green", "amber", "red", "missing", "closed"}:
        status = "green" if status in {"ready", "ok", "passed"} else "red" if status in {
            "failed", "error"
        } else "amber"
    return {
        "status": status,
        "message": str(value.get("message", "Readiness check pending")),
        "deadline": value.get("deadline"),
        "green_at": value.get("green_at"),
        "needs_owner": bool(value.get("needs_owner", False)),
    }


def _storage_summary(events: Iterable[Event], now: datetime) -> dict[str, Any]:
    latest: dict[str, Any] = {}
    for event in events:
        payload = _inner(event)
        if not isinstance(payload, Mapping):
            continue
        if event.kind == "storage" or str(payload.get("record_type", "")) in {
            "storage", "storage_status", "system_storage"
        }:
            latest = dict(payload)
    oracle = latest.get("oracle") if isinstance(latest.get("oracle"), Mapping) else {}
    pc = latest.get("pc") if isinstance(latest.get("pc"), Mapping) else {}
    oracle = dict(oracle)
    pc = dict(pc)
    if not oracle and latest.get("oracle_disk_percent") is not None:
        oracle["used_percent"] = latest.get("oracle_disk_percent")
    if not pc and latest.get("pc_disk_percent") is not None:
        pc["used_percent"] = latest.get("pc_disk_percent")
    minute = latest.get("minute_files") if isinstance(latest.get("minute_files"), Mapping) else {}
    warnings = [str(item) for item in latest.get("warnings", ())] if isinstance(
        latest.get("warnings"), (list, tuple)
    ) else []
    levels: list[dict[str, str]] = []
    for label, disk in (("Oracle", oracle), ("PC", pc)):
        value = disk.get("used_percent", disk.get("percent"))
        try:
            percent = float(value)
        except (TypeError, ValueError):
            continue
        if percent >= 90:
            levels.append({"level": "red", "message": f"{label} disk is {percent:.1f}% used"})
        elif percent >= 80:
            levels.append({"level": "amber", "message": f"{label} disk is {percent:.1f}% used"})
    missing = minute.get("missing", [])
    if isinstance(missing, (list, tuple)) and missing:
        levels.append({"level": "amber", "message": f"{len(missing)} minute files are missing today"})
    backup = latest.get("last_backup_time", latest.get("last_backup_at"))
    age = _age_seconds(backup, now)
    if age is not None and age >= 48 * 3600:
        levels.append({"level": "red", "message": "Last verified backup is more than 48 hours old"})
    elif age is not None and age >= 24 * 3600:
        levels.append({"level": "amber", "message": "Last verified backup is more than 24 hours old"})
    levels.extend({"level": "amber", "message": item} for item in warnings)
    return {
        "oracle": oracle,
        "pc": pc,
        "minute_files": dict(minute),
        "last_backup_time": backup,
        "backup_age_seconds": age,
        "warnings": levels,
        "updated_at": latest.get("updated_at"),
    }


def _health_processes(context: ApiContext, events: Iterable[Event], now: datetime) -> list[dict[str, Any]]:
    lifecycle, detail = _process_status_rows(events)
    heartbeats: dict[str, str] = {}
    for event in events:
        payload = _inner(event)
        if not isinstance(payload, Mapping):
            continue
        name = str(event.payload.get("process", payload.get("process", payload.get("name", ""))))
        if (event.kind in {"heartbeat", "process_heartbeat"}
                or str(payload.get("record_type", "")) == "process_heartbeat") and name in PROCESS_NAMES:
            heartbeats[name] = str(payload.get("at", payload.get("updated_at", event.created_at)))
    client_status = getattr(context.supervisor_client, "status", None)
    if callable(client_status):
        try:
            snapshot = client_status()
            if isinstance(snapshot, Mapping):
                for name in PROCESS_NAMES:
                    value = snapshot.get(name)
                    if isinstance(value, Mapping):
                        nested = value.get("lifecycle")
                        live = nested if isinstance(nested, Mapping) else value
                        lifecycle[name] = {**lifecycle.get(name, {}), **dict(live)}
        except (OSError, RuntimeError, TypeError, ValueError):
            pass
    output: list[dict[str, Any]] = []
    for name in PROCESS_NAMES:
        life = lifecycle.get(name, {})
        child = detail.get(name, {})
        row = {**child, **life}
        started = row.get("started_at")
        heartbeat = heartbeats.get(
            name, str(child.get("updated_at") or life.get("updated_at") or "") or None,
        )
        output.append({
            "name": name,
            "display_name": "research_process" if name == "research" else name,
            "lifecycle": life,
            "detail": child,
            "state": row.get("state", "unknown"),
            "pid": row.get("pid"),
            "started_at": started,
            "uptime_seconds": _age_seconds(started, now),
            "last_heartbeat_at": heartbeat,
            "last_heartbeat_age_seconds": _age_seconds(heartbeat, now),
            "last_exit_code": row.get("last_exit_code"),
            "last_error": row.get("last_error"),
            "restarts": row.get("restarts", 0),
            **({key: child.get(key) for key in (
                "source_active", "kite_ws", "kite_last_tick_at", "cloud_last_line_at", "kite",
                "gaps_open", "last_bar_at",
            )} if name == "receiver" else {}),
        })
    return output


def _collector_summary(events: Iterable[Event], now: datetime) -> dict[str, Any]:
    status: dict[str, Any] = {}
    lifecycle: dict[str, Any] = {}
    last_heartbeat: Any = None
    last_bar: Any = None
    auth_error = False
    for event in events:
        payload = _inner(event)
        if not isinstance(payload, Mapping):
            continue
        record_type = str(payload.get("record_type", ""))
        name = str(payload.get("process", payload.get("name", "")))
        if (event.kind in {"collector_status", "oracle_collector", "collector_heartbeat"}
                or record_type in {"collector_status", "oracle_collector", "collector_heartbeat"}
                or (event.kind == "heartbeat" and name in {"collector", "oracle_collector"})):
            status = dict(payload)
            last_heartbeat = payload.get("at", payload.get("updated_at", event.created_at))
        process = str(event.payload.get("process", ""))
        if event.kind == "process_status" and process == "receiver":
            status = dict(payload)
            last_heartbeat = event.payload.get("updated_at", event.created_at)
        if event.kind == "process_status" and process == "supervisor:receiver":
            lifecycle = dict(payload)
        if event.kind in {"bar", "bar_correction"}:
            bar = payload.get("bar") if isinstance(payload.get("bar"), Mapping) else payload
            last_bar = bar.get("minute_start", bar.get("bar_time", bar.get("t", last_bar)))
        states = payload.get("states")
        authenticated = states.get("AUTHENTICATED") if isinstance(states, Mapping) else None
        if isinstance(authenticated, Mapping) and (
            authenticated.get("needs_owner") or str(authenticated.get("status", "")).casefold() == "red"
        ):
            auth_error = True
        if payload.get("last_exit_code", payload.get("exit_code")) == 78:
            auth_error = True
    combined = {**status, **lifecycle}
    return {
        "state": combined.get("state", "unknown"),
        "last_heartbeat_at": last_heartbeat,
        "heartbeat_age_seconds": _age_seconds(last_heartbeat, now),
        "last_bar_time": status.get("last_bar_time", last_bar),
        "auth_error": auth_error,
        "exit_code": combined.get("last_exit_code", combined.get("exit_code")),
        "message": status.get("message"),
        "source_active": status.get("source_active", "none"),
        "cloud_last_line_at": status.get("cloud_last_line_at"),
        "kite_ws": status.get("kite_ws", "off"),
        "kite_last_tick_at": status.get("kite_last_tick_at"),
        "kite": status.get("kite", "needs_login"),
        "gaps_open": status.get("gaps_open", 0),
        "last_bar_at": status.get("last_bar_at"),
    }


def _process_status_rows(
    events: Iterable[Event],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Split supervisor lifecycle rows from child-owned detailed status rows."""

    lifecycle: dict[str, dict[str, Any]] = {}
    detail: dict[str, dict[str, Any]] = {}
    for event in events:
        if event.kind != "process_status":
            continue
        process = str(event.payload.get("process", ""))
        payload = _inner(event)
        if not isinstance(payload, Mapping):
            continue
        row = {"updated_at": event.payload.get("updated_at", event.created_at), **dict(payload)}
        if process.startswith("supervisor:"):
            name = process.removeprefix("supervisor:")
            if name in PROCESS_NAMES:
                lifecycle[name] = row
        elif process in PROCESS_NAMES:
            detail[process] = row
    return lifecycle, detail


def _age_seconds(value: Any, now: datetime) -> int | None:
    if not value:
        return None
    try:
        return max(0, int((now - _parse_time(value)).total_seconds()))
    except (TypeError, ValueError):
        return None


def _live_readiness(context: ApiContext, now: datetime) -> dict[str, Any]:
    probe = context.readiness_probe
    if probe is not None:
        result = probe(context.event_log, now)
    elif not callable(getattr(context.event_log, "process_status_events", None)):
        # Compatibility for the tiny, immutable handler fixtures; production EventLog
        # always takes the live-facts path above stored readiness records.
        result = _readiness_summary(_scoped(context.event_log, ("readiness",)))
    else:
        result = live_readiness(context.event_log, now)
    return dict(result)


def _readiness_summary(events: Iterable[Event]) -> dict[str, Any]:
    for event in reversed(list(events)):
        payload = _inner(event)
        if not isinstance(payload, Mapping):
            continue
        if event.kind != "readiness" and payload.get("record_type") != "readiness" and "states" not in payload:
            continue
        state = str(payload.get("state", payload.get("status", "pending"))).casefold()
        colour = "green" if state in {"ready", "green"} else "red" if state in {"red", "failed", "error"} else "amber"
        return {"status": colour, "state": state, "message": payload.get("message", "Readiness pending"),
                "needs_owner": bool(payload.get("needs_owner", False)), "updated_at": payload.get("updated_at")}
    return {"status": "amber", "state": "unknown", "message": "No readiness result recorded",
            "needs_owner": False, "updated_at": None}


def _decision_rows(context: ApiContext, events: Iterable[Event]) -> list[dict[str, Any]]:
    rows = [{"kind": "confirmation", "title": item["action"], "detail": item.get("args", {}),
             "expires": item.get("expires")} for item in pending_confirmations(context)]
    for event in events:
        payload = _inner(event)
        if not isinstance(payload, Mapping):
            continue
        record_type = str(payload.get("record_type", ""))
        if record_type in {"drift_pause", "drift_alert", "drift_recovery_proposed"} or (
            event.kind == "drift" and payload.get("needs_owner")
        ):
            rows.append({"kind": "drift", "title": str(payload.get("strategy_id", "Drift pause")),
                         "detail": str(payload.get("message", payload.get("reason", "Owner decision required")))})
    try:
        for item in _current_recommendations(context):
            recommendation = item.as_dict()
            if recommendation.get("target_state") is not None:
                rows.append({"kind": "recommendation", "title": recommendation["strategy_id"],
                             "detail": f"{recommendation['badge']}: {'; '.join(recommendation['reasons'])}"})
    except (AttributeError, OSError, TypeError, ValueError):
        pass
    return rows


def _event_day(payload: Mapping[str, Any], fallback: str) -> str:
    for field in ("bar_time", "minute_start", "t", "exit_time", "entry_time", "updated_at", "date"):
        value = payload.get(field)
        if value:
            return str(value)[:10]
    return str(fallback)[:10]


def _csv_values(value: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in str(value).split(",") if item.strip())


def _side_name(value: Any) -> str:
    return "Short" if str(value).casefold() in {"short", "sell", "bearish", "down"} else "Long"


def _headers(request: Mapping[str, Any]) -> dict[str, str]:
    return {str(key).casefold(): str(value) for key, value in dict(request.get("headers") or {}).items()}


def _device_identity(
    headers: Mapping[str, str],
    store: TokenStore,
    *,
    trusted_tailscale_logins: Iterable[str] = (),
    request: Mapping[str, Any] | None = None,
) -> str | None:
    scheme, _, token = headers.get("authorization", "").partition(" ")
    identity: str | None = None
    if scheme.casefold() == "bearer":
        verifier = getattr(store, "verify_identity", None)
        if callable(verifier):
            identity = verifier(token.strip())
        elif store.verify(token.strip()):
            identity = "authenticated-device"
    if identity is not None:
        return identity

    login = headers.get("tailscale-user-login", "").strip()
    trusted = {str(item).strip().casefold() for item in trusted_tailscale_logins if str(item).strip()}
    if not login or login.casefold() not in trusted:
        return None
    if request is not None and not _request_peer_is_loopback(request):
        return None
    return f"tailscale:{login}"


def _device_role(store: TokenStore, device_id: str | None) -> str:
    """Treat legacy tokens and non-token identities as owners."""

    if device_id is None or str(device_id).startswith(("tailscale:", "ntfy-")):
        return "owner"
    resolver = getattr(store, "role_for_identity", None)
    return str(resolver(device_id)) if callable(resolver) else "owner"


def _viewer_request_allowed(method: str, path: str) -> bool:
    """Central viewer allowlist: API reads and login only; writes default deny."""

    return (method == "GET" and path.startswith("/api/v1/")) or (
        method == "POST" and path == "/api/v1/login"
    )


def _request_peer_is_loopback(request: Mapping[str, Any]) -> bool:
    """Trust proxy identity only from loopback; missing peer data relies on loopback API binding."""

    for field_name in ("remote_addr", "client"):
        if field_name not in request:
            continue
        value = request.get(field_name)
        if isinstance(value, (tuple, list)):
            value = value[0] if value else ""
        try:
            return ipaddress.ip_address(str(value).strip()).is_loopback
        except ValueError:
            return False
    return True


def _origin_allowed(headers: Mapping[str, str], context: ApiContext) -> bool:
    origin = headers.get("origin", "").rstrip("/")
    host = headers.get("host", "")
    allowed = {item.rstrip("/") for item in context.allowed_origins}
    if host:
        allowed.update({f"http://{host}", f"https://{host}"})
    return origin in allowed


def _body(request: Mapping[str, Any]) -> dict[str, Any]:
    value = request.get("body", b"")
    if value in (None, b"", ""):
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    parsed = json.loads(str(value))
    if not isinstance(parsed, dict):
        raise ValueError("JSON body must be an object")
    return parsed


def _now(context: ApiContext) -> datetime:
    value = context.clock()
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse_time(value: Any) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    # Bar times from Oracle ("t": "2026-11-30T11:07") are naive NSE wall-clock times, i.e. IST.
    # Reading them as UTC shifted every chart candle by +5:30 (seen 30 Nov).
    return parsed.replace(tzinfo=IST).astimezone(timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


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


def _rule_words(expression: str) -> str:
    if not expression.strip():
        return "Condition recorded without a rule expression."
    try:
        from ..text_screener import rule_to_words
        return rule_to_words(expression)
    except (TypeError, ValueError):
        return "This configured condition was evaluated for the signal."


def _strategy_scope(definition: Mapping[str, Any]) -> dict[str, Any]:
    applicability = definition.get("applicability") or {}
    if not isinstance(applicability, Mapping):
        applicability = {}
    return {"symbols": applicability.get("symbols", "*"), "groups": applicability.get("groups", [])}


def _definition_words(definition: Mapping[str, Any]) -> dict[str, str]:
    try:
        from ..text_screener import rule_to_words

        entry = rule_to_words(str(definition.get("entry", "")))
        exit_rule = str((definition.get("exit") or {}).get("when", ""))
        exit_words = rule_to_words(exit_rule) if exit_rule else "Exit uses the configured stop, target and time rules."
        return {"entry": str(entry), "exit": str(exit_words)}
    except (ImportError, TypeError, ValueError):
        return {"entry": str(definition.get("entry", "")),
                "exit": str((definition.get("exit") or {}).get("when", "Configured exit rules"))}


def _campaign_ledger(context: ApiContext) -> CampaignLedger:
    """The campaign ledger lives in the app home beside the writable strategy store."""
    writable = getattr(context.strategy_library, "writable", None)
    # No store (test doubles): a ledger path that does not exist reads as an empty family.
    return CampaignLedger(Path(writable).parent if writable is not None else Path(".no-campaign-ledger"))


def _alert_push_enabled(context: ApiContext, strategy_id: str, state: str) -> bool:
    if state != "Active":
        return False
    enabled = True
    for event in _scoped(context.event_log, ("note",)):
        payload = _inner(event)
        if (event.kind == "note" and isinstance(payload, Mapping)
                and payload.get("record_type") == "strategy_alert_setting"
                and str(payload.get("strategy_id", "")) == strategy_id):
            enabled = bool(payload.get("enabled", False))
    return enabled


def _event(event: Event) -> dict[str, Any]:
    return {"seq": event.seq, "kind": event.kind, "created_at": event.created_at, "payload": event.payload}


def _json(status: int, body: Any, extra: Mapping[str, str] | None = None) -> Response:
    headers = JSON_HEADERS.copy()
    headers.update(extra or {})
    return status, headers, json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _openapi_path() -> Path:
    return Path(__file__).with_name("openapi.json")


def _static_page(name: str) -> Response:
    if name not in {"strategies.html", "today.html", "stock.html", "health.html"}:
        return _json(404, {"error": "not_found"})
    path = Path(__file__).parent.parent / "static" / name
    try:
        body = path.read_bytes()
    except FileNotFoundError:
        return _json(404, {"error": "not_found"})
    return 200, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store",
                 "X-Content-Type-Options": "nosniff"}, body


def _docs_html() -> bytes:
    return b"""<!doctype html><html><head><meta charset=\"utf-8\"><title>Stock GPLM API</title>
<style>body{font:15px system-ui;margin:2rem;max-width:72rem}pre{white-space:pre-wrap;background:#f4f4f4;padding:1rem}</style>
</head><body><h1>Stock GPLM API</h1><p>OpenAPI 3.1 contract: <a href=\"/openapi.json\">openapi.json</a></p>
<pre id=\"spec\">Loading...</pre><script>fetch('/openapi.json').then(r=>r.json()).then(x=>spec.textContent=JSON.stringify(x,null,2)).catch(e=>spec.textContent=e)</script></body></html>"""


__all__ = ["ApiContext", "Response", "events", "filter_today_signals", "handle", "stock_bars",
           "stock_fires", "today"]

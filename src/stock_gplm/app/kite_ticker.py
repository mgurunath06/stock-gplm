"""Kite WebSocket ticks converted into completed one-minute candles."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, time, timedelta
from pathlib import Path
import threading
from typing import Any
from zoneinfo import ZoneInfo

from kiteconnect import KiteTicker

from .eventlog import canonical_minute
from .kite_download import DEFAULTS, Kite, KiteError, TokenExpired, credentials, load_token, token_map
from .kite_live import ALIASES, read_watchlist


IST = ZoneInfo("Asia/Kolkata")
SESSION_START = time(9, 15)
SESSION_END = time(15, 30)


class KiteCandleFeed:
    """Own a reconnecting ``KiteTicker`` and emit only finalised candles."""

    def __init__(
        self,
        watchlist_path: Path,
        on_candle: Callable[[Mapping[str, Any]], None],
        *,
        cfg: Mapping[str, Any] | None = None,
        clock: Callable[[], datetime] | None = None,
        ticker_factory: Callable[[str, str], Any] | None = None,
        kite_factory: Callable[[str, str], Any] | None = None,
        timer_factory: Callable[[float, Callable[[], None]], Any] | None = threading.Timer,
    ) -> None:
        self.watchlist_path = watchlist_path
        self.on_candle = on_candle
        self.cfg = {**DEFAULTS, **dict(cfg or {})}
        self.clock = clock or (lambda: datetime.now(IST))
        self.ticker_factory = ticker_factory or (lambda key, token: KiteTicker(key, token))
        self.kite_factory = kite_factory or (lambda key, token: Kite(key, token))
        self.timer_factory = timer_factory
        self.ws_status = "off"
        self.connected = False
        self.last_tick_at: datetime | None = None
        self._ticker: Any | None = None
        self._next_login_check: datetime | None = None
        self._tokens: dict[int, str] = {}
        self._buckets: dict[int, dict[str, Any]] = {}
        self._last_finalized: dict[int, datetime] = {}
        self._last_volume: dict[int, float] = {}
        self._partial_tokens: set[int] = set()
        self._timers: dict[int, Any] = {}
        self._lock = threading.RLock()
        self._stopping = False
        self._connect_called = False
        self.restart_required = False

    def start(self) -> None:
        """Start now if credentials are valid; otherwise retry from ``poll``."""

        self._stopping = False
        self._try_start(self._now())

    def stop(self) -> None:
        self._stopping = True
        with self._lock:
            self.connected = False
            self.ws_status = "off"
            timers = list(self._timers.values())
            self._timers.clear()
            ticker, self._ticker = self._ticker, None
        for timer in timers:
            timer.cancel()
        if ticker is not None:
            close = getattr(ticker, "close", None) or getattr(ticker, "stop", None)
            if callable(close):
                close()

    def poll(self) -> None:
        """Drive credential rechecks and timer finalisation for deterministic callers."""

        now = self._now()
        if self._ticker is None and not self._stopping:
            self._try_start(now)
        self._finalize_due(now)

    def healthy(self, now: datetime | None = None) -> bool:
        local = self._local(now or self._now())
        return bool(
            self.connected
            and SESSION_START <= local.time() <= SESSION_END
            and self.last_tick_at is not None
            and timedelta(0) <= local - self.last_tick_at <= timedelta(seconds=30)
        )

    @property
    def last_tick_iso(self) -> str | None:
        return self.last_tick_at.isoformat() if self.last_tick_at else None

    def _try_start(self, now: datetime) -> None:
        if self.restart_required:
            return
        if self._next_login_check is not None and now < self._next_login_check:
            return
        if self._connect_called:
            self._require_restart()
            return
        try:
            api_key, _ = credentials(Path(self.cfg["env_file"]))
            access_token = load_token(Path(self.cfg["token_file"]), api_key, now)
            kite = self.kite_factory(api_key, access_token)
            available = token_map(kite.instruments("NSE"))
            wanted = {
                int(available[target]): symbol
                for symbol in read_watchlist(self.watchlist_path)
                if (target := ALIASES.get(symbol, symbol)) in available
            }
            ticker = self.ticker_factory(api_key, access_token)
            ticker.on_connect = self._on_connect
            ticker.on_ticks = self._on_ticks
            ticker.on_error = self._on_error
            ticker.on_close = self._on_close
            if hasattr(ticker, "on_noreconnect"):
                ticker.on_noreconnect = self._on_noreconnect
            with self._lock:
                self._tokens = wanted
                self._ticker = ticker
                self.ws_status = "off"
                self._next_login_check = None
                self._connect_called = True
            ticker.connect(threaded=True)
        except (TokenExpired, SystemExit):
            self._disable_for_login(now)
        except (KiteError, OSError, ValueError, KeyError) as exc:
            self._start_failed(now, exc)
        except Exception as exc:  # kiteconnect raises its own transport exceptions
            if "403" in str(exc) or "token" in str(exc).casefold():
                self._disable_for_login(now)
            else:
                self._start_failed(now, exc)

    def _on_connect(self, ws: Any, _response: Any) -> None:
        tokens = sorted(self._tokens)
        with self._lock:
            timers = list(self._timers.values())
            self._timers.clear()
            self._buckets.clear()
            self._last_volume.clear()
            self._partial_tokens = set(tokens)
            self.connected = True
            self.ws_status = "connected"
        for timer in timers:
            timer.cancel()
        if tokens:
            ws.subscribe(tokens)
            ws.set_mode(getattr(ws, "MODE_FULL", KiteTicker.MODE_FULL), tokens)

    def _on_ticks(self, _ws: Any, ticks: list[Mapping[str, Any]]) -> None:
        received_at = self._now()
        emissions: list[dict[str, Any]] = []
        with self._lock:
            self.last_tick_at = received_at
            for tick in ticks:
                token = int(tick.get("instrument_token", 0))
                symbol = self._tokens.get(token)
                stamp = tick.get("exchange_timestamp")
                price = tick.get("last_price")
                if symbol is None or stamp is None or price is None:
                    continue
                exchange_at = self._parse_time(stamp)
                minute = exchange_at.replace(second=0, microsecond=0)
                cumulative = self._cumulative_volume(tick)
                if minute <= self._last_finalized.get(token, datetime.min.replace(tzinfo=IST)):
                    previous = self._last_volume.get(token)
                    if cumulative is not None and (previous is None or cumulative >= previous):
                        self._last_volume[token] = cumulative
                    continue
                current = self._buckets.get(token)
                if current is not None and minute > current["minute"]:
                    row = self._finish_locked(token, received_at)
                    if row is not None:
                        emissions.append(row)
                    current = None
                if current is not None and minute < current["minute"]:
                    continue
                previous = self._last_volume.get(token)
                increase = 0.0 if cumulative is None or previous is None else max(0.0, cumulative - previous)
                if cumulative is not None:
                    self._last_volume[token] = cumulative
                value = float(price)
                if current is None:
                    current = {
                        "symbol": symbol, "minute": minute, "open": value, "high": value,
                        "low": value, "close": value, "volume": increase,
                        "partial": token in self._partial_tokens,
                    }
                    self._partial_tokens.discard(token)
                    self._buckets[token] = current
                    self._schedule_locked(token, minute)
                else:
                    current["high"] = max(float(current["high"]), value)
                    current["low"] = min(float(current["low"]), value)
                    current["close"] = value
                    current["volume"] = float(current["volume"]) + increase
        self._emit(emissions)

    def _on_error(self, _ws: Any, code: Any, reason: Any) -> None:
        now = self._now()
        if str(code) == "403" or "token" in str(reason).casefold():
            self._disable_for_login(now)
        else:
            with self._lock:
                self.connected = False
                self.ws_status = "error"

    def _on_close(self, _ws: Any, code: Any, reason: Any) -> None:
        with self._lock:
            self.connected = False
            if not self._stopping and self.ws_status not in {"needs_login", "error"}:
                self.ws_status = "error"

    def _on_noreconnect(self, _ws: Any) -> None:
        self._require_restart()

    def _finalize_due(self, now: datetime) -> None:
        emissions: list[dict[str, Any]] = []
        with self._lock:
            due = [token for token, row in self._buckets.items()
                   if row["minute"] + timedelta(minutes=1, seconds=3) <= now]
            for token in due:
                row = self._finish_locked(token, now)
                if row is not None:
                    emissions.append(row)
        self._emit(emissions)

    def _finish_locked(self, token: int, retrieved_at: datetime) -> dict[str, Any] | None:
        row = self._buckets.pop(token)
        self._last_finalized[token] = row["minute"]
        timer = self._timers.pop(token, None)
        if timer is not None:
            timer.cancel()
        if row["partial"]:
            return None
        if not (SESSION_START <= row["minute"].time() < SESSION_END):
            return None  # ticks outside 09:15-15:29 (pre-market, pre-open, post-close) never become candles
        return {
            "s": row["symbol"], "t": canonical_minute(row["minute"]), "o": row["open"],
            "h": row["high"], "l": row["low"], "c": row["close"], "v": row["volume"],
            "source": "kite", "retrieved_at": retrieved_at.isoformat(),
        }

    def _schedule_locked(self, token: int, minute: datetime) -> None:
        if self.timer_factory is None:
            return
        delay = max(0.0, (minute + timedelta(minutes=1, seconds=3) - self._now()).total_seconds())
        timer = self.timer_factory(delay, lambda: self._finalize_due(self._now()))
        if hasattr(timer, "daemon"):
            timer.daemon = True
        self._timers[token] = timer
        timer.start()

    def _emit(self, rows: list[dict[str, Any]]) -> None:
        for row in rows:
            self.on_candle(row)

    def _disable_for_login(self, now: datetime) -> None:
        with self._lock:
            ticker, self._ticker = self._ticker, None
            self.connected = False
            self.ws_status = "needs_login"
            self._next_login_check = now + timedelta(minutes=5)
            if self._connect_called:
                self.restart_required = True
        if ticker is not None:
            close = getattr(ticker, "close", None) or getattr(ticker, "stop", None)
            if callable(close):
                close()

    def _start_failed(self, now: datetime, _exc: Exception) -> None:
        with self._lock:
            self._ticker = None
            self.connected = False
            self.ws_status = "error"
            self._next_login_check = now + timedelta(minutes=5)
            if self._connect_called:
                self.restart_required = True

    def _require_restart(self) -> None:
        with self._lock:
            self.connected = False
            self.ws_status = "error"
            self.restart_required = True

    @staticmethod
    def _cumulative_volume(tick: Mapping[str, Any]) -> float | None:
        value = tick.get("volume_traded")
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @classmethod
    def _parse_time(cls, value: Any) -> datetime:
        if isinstance(value, datetime):
            return cls._local(value)
        return cls._local(datetime.fromisoformat(str(value).replace("Z", "+00:00")))

    def _now(self) -> datetime:
        return self._local(self.clock())

    @staticmethod
    def _local(value: datetime) -> datetime:
        return value.replace(tzinfo=IST) if value.tzinfo is None else value.astimezone(IST)


__all__ = ["KiteCandleFeed"]

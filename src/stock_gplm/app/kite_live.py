"""Bounded Kite fallback and reconciliation for the supervised receiver process."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .eventlog import EventLog
from .kite_download import DEFAULTS, Kite, KiteError, TokenExpired, credentials, load_token, token_map
from .research_process import is_trading_day


IST = ZoneInfo("Asia/Kolkata")
ALIASES = {"NIFTY": "NIFTY 50", "BANKNIFTY": "NIFTY BANK", "INDIAVIX": "INDIA VIX"}
SESSION_START = time(9, 15)
SESSION_LAST_MINUTE = time(15, 29)


def read_watchlist(path: Path) -> list[str]:
    symbols: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        symbols.extend(part.upper().removesuffix("-EQ") for part in line.split("#", 1)[0].split())
    return list(dict.fromkeys(symbol for symbol in symbols if symbol))


def expected_completed_minutes(now: datetime) -> list[datetime]:
    local = now.replace(tzinfo=IST) if now.tzinfo is None else now.astimezone(IST)
    cursor = datetime.combine(local.date(), SESSION_START, IST)
    final = datetime.combine(local.date(), SESSION_LAST_MINUTE, IST)
    answer: list[datetime] = []
    while cursor <= final and cursor + timedelta(minutes=1, seconds=90) <= local:
        answer.append(cursor)
        cursor += timedelta(minutes=1)
    return answer


class KiteLiveFeed:
    """Fill only proven gaps and reconcile each completed session once."""

    def __init__(
        self,
        log: EventLog,
        watchlist_path: Path,
        *,
        cfg: Mapping[str, Any] | None = None,
        clock: Callable[[], datetime] | None = None,
        kite_factory: Callable[[str, str], Kite] | None = None,
    ) -> None:
        self.log = log
        self.watchlist_path = watchlist_path
        self.cfg = {**DEFAULTS, **dict(cfg or {})}
        self.clock = clock or (lambda: datetime.now(IST))
        self.kite_factory = kite_factory or (lambda key, token: Kite(key, token))
        self.kite: Kite | None = None
        self.tokens: dict[str, int] = {}
        self.kite_status = "needs_login"
        self._next_login_check: datetime | None = None
        self._next_reconcile_at: dict[str, datetime] = {}

    def tick(self, cloud_last_line_at: datetime | None = None) -> dict[str, Any]:
        now = self._now()
        self.log.refresh_gaps(now)
        cloud_healthy = bool(cloud_last_line_at and now - self._local(cloud_last_line_at) <= timedelta(seconds=90))
        if is_trading_day(now) and time(9, 15) <= now.time() <= time(15, 40):
            self._fill_intraday(now)
        if now.time() >= time(15, 45):
            self._reconcile_day(now.date(), now)
        previous = self._previous_trading_day(now.date())
        if not self.log.reconciliation_done(previous.isoformat()):
            self._reconcile_day(previous, now)
        open_gaps = len(self.log.gap_rows(status="open"))
        return {
            "source_active": "cloud" if cloud_healthy else ("kite" if self.kite_status == "ok" else "none"),
            "cloud_last_line_at": cloud_last_line_at.isoformat() if cloud_last_line_at else None,
            "kite": self.kite_status,
            "gaps_open": open_gaps,
        }

    def _ensure_kite(self, now: datetime) -> bool:
        if self.kite is not None:
            return True
        if self._next_login_check is not None and now < self._next_login_check:
            return False
        try:
            key, _ = credentials(Path(self.cfg["env_file"]))
            token = load_token(Path(self.cfg["token_file"]), key, now)
            self.kite = self.kite_factory(key, token)
            raw_tokens = token_map(self.kite.instruments("NSE"))
            self.tokens = {symbol: raw_tokens[target] for symbol in self._symbols()
                           if (target := ALIASES.get(symbol, symbol)) in raw_tokens}
            self.kite_status = "ok"
            self._next_login_check = None
            return True
        except (TokenExpired, SystemExit):
            self.kite_status = "needs_login"
        except (KiteError, OSError, ValueError, KeyError):
            self.kite_status = "error"
        self.kite = None
        self._next_login_check = now + timedelta(minutes=5)
        return False

    def _fill_intraday(self, now: datetime) -> None:
        if not self._ensure_kite(now):
            return
        expected = expected_completed_minutes(now)
        for symbol in self._symbols():
            present = self.log.present_minutes(symbol, now.date())
            missing = [minute for minute in expected if minute.strftime("%H:%M") not in present]
            due: list[datetime] = []
            existing = {str(row["minute_start"]): row for row in self.log.gap_rows(status="open")
                        if row["symbol"] == symbol}
            for minute in missing:
                key = minute.isoformat()
                row = existing.get(key) or existing.get(minute.strftime("%Y-%m-%dT%H:%M"))
                if row is None:
                    self.log.record_gap(symbol, key, now=now)
                    due.append(minute)
                elif self._gap_due(row, now):
                    due.append(minute)
            if due:
                self._request_range(symbol, due[0], due[-1], {minute.isoformat() for minute in due}, now)
        self.log.refresh_gaps(now)

    def _gap_due(self, row: Mapping[str, Any], now: datetime) -> bool:
        first = self._parse(str(row["first_seen"]))
        last = self._parse(str(row["last_attempt"])) if row.get("last_attempt") else None
        attempts = int(row.get("attempts", 0))
        if attempts == 0:
            return now - first >= timedelta(seconds=90)
        if attempts == 1:
            return bool(last and now - last >= timedelta(minutes=5))
        if attempts == 2:
            return bool(last and now - last >= timedelta(minutes=30))
        if last is None:
            return True
        return (now.date() > last.date() and now.time() >= time(8, 0)) or (
            now.date() == last.date() and now.time() >= time(15, 45) > last.time()
        )

    def _request_range(
        self, symbol: str, start: datetime, end: datetime, wanted: set[str], now: datetime,
    ) -> None:
        if self.kite is None or symbol not in self.tokens:
            return
        for minute in sorted(wanted):
            self.log.record_gap(symbol, minute, now=now, attempted=True)
        try:
            candles = self.kite.minute_range(self.tokens[symbol], start, end + timedelta(seconds=59))
            self._append_missing(symbol, candles, wanted, now)
        except TokenExpired:
            self.kite = None
            self.kite_status = "needs_login"
            self._next_login_check = now + timedelta(minutes=5)
        except KiteError:
            self.kite_status = "error"

    def _append_missing(
        self, symbol: str, candles: Sequence[Sequence[Any]], wanted: set[str], now: datetime,
    ) -> None:
        for candle in candles:
            minute = self._parse(str(candle[0])).replace(second=0, microsecond=0).isoformat()
            if minute not in wanted and minute[:16] not in {item[:16] for item in wanted}:
                continue
            if self.log.has_bar(symbol, "1m", minute):
                continue
            self._append(symbol, candle, minute, now, None)

    def _reconcile_day(self, day: date, now: datetime) -> None:
        key = day.isoformat()
        if self.log.reconciliation_done(key) or not is_trading_day(datetime.combine(day, time(12), IST)):
            return
        if now < self._next_reconcile_at.get(key, now):
            return
        if not self._ensure_kite(now):
            return
        current = {
            (str(row["symbol"]), str(row["minute_start"])[:16]): row
            for row in self.log.current_bars(minute_start_min=key, minute_start_max=f"{key}T23:59")
        }
        for symbol in self._symbols():
            if self.log.symbol_reconciliation_done(symbol, key):
                continue
            if self.kite is None or symbol not in self.tokens:
                continue
            try:
                candles = self.kite.minute_range(
                    self.tokens[symbol], datetime.combine(day, SESSION_START, IST),
                    datetime.combine(day, SESSION_LAST_MINUTE, IST) + timedelta(seconds=59),
                )
            except TokenExpired:
                self.kite = None
                self.kite_status = "needs_login"
                self._next_login_check = now + timedelta(minutes=5)
                return
            except KiteError:
                self.kite_status = "error"
                self._next_reconcile_at[key] = now + timedelta(minutes=5)
                return
            for candle in candles:
                minute = self._parse(str(candle[0])).replace(second=0, microsecond=0).isoformat()
                existing = current.get((symbol, minute[:16]))
                values = tuple(float(candle[index]) for index in range(1, 6))
                if existing is None:
                    self._append(symbol, candle, minute, now, None)
                elif values != tuple(float(existing[name]) for name in ("open", "high", "low", "close", "volume")):
                    self._append(symbol, candle, minute, now, "kite_eod")
            self.log.mark_symbol_reconciliation_done(symbol, key, now)
        self.log.refresh_gaps(now)
        symbols = self._symbols()
        if all(self.log.symbol_reconciliation_done(symbol, key) for symbol in symbols):
            self.log.mark_reconciliation_done(key, now)

    def _append(
        self, symbol: str, candle: Sequence[Any], minute: str, now: datetime, patch_reason: str | None,
    ) -> None:
        self.log.append_bar(
            symbol=symbol, minute_start=minute, timeframe="1m", open=float(candle[1]),
            high=float(candle[2]), low=float(candle[3]), close=float(candle[4]), volume=float(candle[5]),
            source="rest", retrieved_at=now.isoformat(), patch_reason=patch_reason,
        )

    def _symbols(self) -> list[str]:
        try:
            return read_watchlist(self.watchlist_path)
        except OSError:
            return []

    def _previous_trading_day(self, current: date) -> date:
        candidate = current - timedelta(days=1)
        while not is_trading_day(datetime.combine(candidate, time(12), IST)):
            candidate -= timedelta(days=1)
        return candidate

    def _now(self) -> datetime:
        return self._local(self.clock())

    @staticmethod
    def _local(value: datetime) -> datetime:
        return value.replace(tzinfo=IST) if value.tzinfo is None else value.astimezone(IST)

    @classmethod
    def _parse(cls, value: str) -> datetime:
        return cls._local(datetime.fromisoformat(value.replace("Z", "+00:00")))


__all__ = ["ALIASES", "KiteLiveFeed", "expected_completed_minutes", "read_watchlist"]

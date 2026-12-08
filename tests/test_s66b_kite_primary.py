from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from stock_gplm.app.engine import Engine
from stock_gplm.app.eventlog import EventLog
from stock_gplm.app.kite_download import save_token
from stock_gplm.app.kite_live import KiteLiveFeed
from stock_gplm.app.kite_ticker import KiteCandleFeed
from stock_gplm.app.receiver import ReceiverFeedManager, append_reconciled_line
from stock_gplm.app.research_process import ResearchProcess


IST = ZoneInfo("Asia/Kolkata")


class FakeRestManager:
    def __init__(self) -> None:
        self.calls = 0

    def tick(self, _cloud_last_line_at: datetime | None = None) -> dict[str, Any]:
        self.calls += 1
        return {"kite": "ok", "gaps_open": 0}


class FakeWsFeed:
    def __init__(self, healthy: bool) -> None:
        self.is_healthy = healthy
        self.ws_status = "connected" if healthy else "needs_login"
        self.last_tick_iso: str | None = None
        self.on_candle: Any = None

    def healthy(self, _now: datetime | None = None) -> bool:
        return self.is_healthy

    def poll(self) -> None:
        pass


def _line(minute: str, *, close: float = 101.0, source: str = "stream") -> str:
    return json.dumps({
        "s": "ABC", "t": minute, "o": 100, "h": 102, "l": 99, "c": close, "v": 10,
        "source": source,
    })


def test_s66b_kite_wins_and_cloud_falls_back_only_after_45_seconds(tmp_path: Path) -> None:
    now = [datetime(2026, 12, 8, 9, 16, 20, tzinfo=IST)]
    minute = "2026-12-08T09:15:00+05:30"
    cloud_minute = "2026-12-08T09:15:00"
    with EventLog(tmp_path / "events.sqlite3") as log:
        ws = FakeWsFeed(True)
        manager = ReceiverFeedManager(
            log, tmp_path / "watchlist", clock=lambda: now[0], kite_feed=ws,
            rest_feed=FakeRestManager(),
        )
        assert manager.on_cloud_line(_line(cloud_minute)) is None
        assert not log.has_bar("ABC", "1m", minute)
        manager.on_kite_candle(json.loads(_line(minute, close=100.5, source="kite")))
        now[0] = datetime(2026, 12, 8, 9, 16, 46, tzinfo=IST)
        status = manager.tick()
        rows = log.current_bars(symbol="ABC")
        assert len(rows) == 1 and rows[0]["source"] == "kite"
        assert status["source_active"] == "kite"

    now[0] = datetime(2026, 12, 8, 9, 16, 20, tzinfo=IST)
    with EventLog(tmp_path / "fallback.sqlite3") as log:
        manager = ReceiverFeedManager(
            log, tmp_path / "watchlist", clock=lambda: now[0], kite_feed=FakeWsFeed(True),
            rest_feed=FakeRestManager(),
        )
        manager.on_cloud_line(_line(cloud_minute))
        now[0] = datetime(2026, 12, 8, 9, 16, 44, tzinfo=IST)
        manager.tick()
        assert not log.has_bar("ABC", "1m", minute)
        now[0] = datetime(2026, 12, 8, 9, 16, 45, tzinfo=IST)
        manager.tick()
        assert log.current_bars(symbol="ABC")[0]["source"] == "stream"


def test_s66b_missing_token_uses_cloud_immediately(tmp_path: Path) -> None:
    now = datetime(2026, 12, 8, 9, 16, 5, tzinfo=IST)
    with EventLog(tmp_path / "events.sqlite3") as log:
        manager = ReceiverFeedManager(
            log, tmp_path / "watchlist", clock=lambda: now, kite_feed=FakeWsFeed(False),
            rest_feed=FakeRestManager(),
        )
        assert manager.on_cloud_line(_line("2026-12-08T09:15:00+05:30")) is not None
        assert log.current_bars(symbol="ABC")[0]["source"] == "stream"


def test_s66b_both_live_feeds_miss_then_rest_fills_at_90_seconds(tmp_path: Path) -> None:
    watchlist = tmp_path / "watchlist.txt"
    watchlist.write_text("ABC\n", encoding="utf-8")
    now = [datetime(2026, 12, 8, 9, 17, 29, tzinfo=IST)]

    class FakeKite:
        def minute_range(self, _token: int, _start: datetime, _end: datetime):
            return [["2026-12-08T09:15:00+05:30", 100, 102, 99, 101, 15]]

    with EventLog(tmp_path / "events.sqlite3") as log:
        rest = KiteLiveFeed(log, watchlist, clock=lambda: now[0])
        rest.kite, rest.tokens, rest.kite_status = FakeKite(), {"ABC": 1}, "ok"
        log.mark_reconciliation_done("2026-12-07", now[0])
        manager = ReceiverFeedManager(
            log, watchlist, clock=lambda: now[0], kite_feed=FakeWsFeed(False), rest_feed=rest,
        )
        manager.tick()
        assert not log.has_bar("ABC", "1m", "2026-12-08T09:15:00+05:30")
        now[0] += timedelta(seconds=1)
        manager.tick()
        assert log.current_bars(symbol="ABC")[0]["source"] == "rest"


def test_s66b_tick_candles_volume_rollover_and_timer(tmp_path: Path) -> None:
    now = [datetime(2026, 12, 8, 9, 15, 10, tzinfo=IST)]
    emitted: list[Mapping[str, Any]] = []
    feed = KiteCandleFeed(
        tmp_path / "watchlist", emitted.append, clock=lambda: now[0], timer_factory=None,
    )
    feed._tokens = {7: "ABC", 9: "NIFTY"}
    feed.connected, feed.ws_status = True, "connected"
    feed._on_ticks(None, [
        {"instrument_token": 7, "exchange_timestamp": now[0], "last_price": 100, "volume_traded": 100},
        {"instrument_token": 9, "exchange_timestamp": now[0], "last_price": 200},
    ])
    now[0] = datetime(2026, 12, 8, 9, 15, 40, tzinfo=IST)
    feed._on_ticks(None, [{
        "instrument_token": 7, "exchange_timestamp": now[0], "last_price": 102,
        "volume_traded": 112,
    }])
    now[0] = datetime(2026, 12, 8, 9, 16, 1, tzinfo=IST)
    feed._on_ticks(None, [{
        "instrument_token": 7, "exchange_timestamp": now[0], "last_price": 101,
        "volume_traded": 115,
    }])
    assert emitted[0] | {"retrieved_at": "ignored"} == {
        "s": "ABC", "t": "2026-12-08T09:15:00+05:30", "o": 100.0, "h": 102.0,
        "l": 100.0, "c": 102.0, "v": 12.0, "source": "kite", "retrieved_at": "ignored",
    }
    now[0] = datetime(2026, 12, 8, 9, 17, 3, tzinfo=IST)
    feed.poll()
    second = next(row for row in emitted if row["s"] == "ABC" and row["t"].endswith("09:16:00+05:30"))
    assert second["v"] == 3.0
    assert all(row["v"] == 0 for row in emitted if row["s"] == "NIFTY")


def test_s66b_token_appearing_mid_session_starts_ticker(tmp_path: Path) -> None:
    env_file, token_file = tmp_path / "kite.env", tmp_path / "access_token.json"
    env_file.write_text("KITE_API_KEY=key\nKITE_API_SECRET=secret\n", encoding="utf-8")
    watchlist = tmp_path / "watchlist.txt"
    watchlist.write_text("ABC\n", encoding="utf-8")
    now = [datetime(2026, 12, 8, 10, 0, tzinfo=IST)]

    class FakeKite:
        def instruments(self, _exchange: str):
            return [{"tradingsymbol": "ABC", "instrument_token": "7"}]

    class FakeTicker:
        MODE_FULL = "full"

        def connect(self, *, threaded: bool) -> None:
            assert threaded is True
            self.on_connect(self, None)

        def subscribe(self, tokens: list[int]) -> None:
            assert tokens == [7]

        def set_mode(self, mode: str, tokens: list[int]) -> None:
            assert (mode, tokens) == ("full", [7])

    feed = KiteCandleFeed(
        watchlist, lambda _row: None,
        cfg={"env_file": str(env_file), "token_file": str(token_file)}, clock=lambda: now[0],
        kite_factory=lambda _key, _token: FakeKite(),
        ticker_factory=lambda _key, _token: FakeTicker(), timer_factory=None,
    )
    feed.start()
    assert feed.ws_status == "needs_login"
    save_token(token_file, "key", "token", now[0])
    now[0] += timedelta(minutes=5)
    feed.poll()
    assert feed.ws_status == "connected"


def test_s66b_engine_snapshot_does_not_skip_bar_inserted_during_read(tmp_path: Path) -> None:
    with EventLog(tmp_path / "events.sqlite3") as log:
        engine = Engine(log, tmp_path / "cursor.json", [], day="2026-12-08")
        original = log.by_kind
        inserted = False

        def racing(*args: Any, **kwargs: Any):
            nonlocal inserted
            if not inserted:
                inserted = True
                append_reconciled_line(log, _line("2026-12-08T09:15:00"))
            return original(*args, **kwargs)

        log.by_kind = racing  # type: ignore[method-assign]
        assert engine.process_once() == 0
        assert engine.cursor == 0
        assert engine.process_once() == 1
        assert engine.cursor == 1


def test_s66b_compaction_trims_old_bar_corrections(tmp_path: Path) -> None:
    with EventLog(tmp_path / "events.sqlite3") as log:
        start = date(2026, 10, 1)
        for offset in range(31):
            minute = f"{start + timedelta(days=offset)}T09:15:00+05:30"
            log.append_bar(symbol="ABC", timeframe="1m", minute_start=minute, open=1, high=1,
                           low=1, close=1, volume=1, source="rest", retrieved_at=minute)
            log.append_bar(symbol="ABC", timeframe="1m", minute_start=minute, open=1, high=2,
                           low=1, close=2, volume=1, source="rest", retrieved_at=minute,
                           patch_reason="kite_eod")
        assert len(log.by_kind(("bar_correction",))) == 31
        log.compact(datetime(2026, 12, 8, 15, 36, tzinfo=IST))
        assert len(log.by_kind(("bar_correction",))) == 30


def test_s66b_incremental_network_error_is_nonfatal(monkeypatch: Any) -> None:
    import stock_gplm.app.kite_download as download

    monkeypatch.setattr(download, "credentials", lambda _path: (_ for _ in ()).throw(OSError("offline")))
    assert ResearchProcess._run_incremental(date(2026, 12, 8)) == "error"


def test_s66b_receiver_accepts_kite_source(tmp_path: Path) -> None:
    with EventLog(tmp_path / "events.sqlite3") as log:
        assert append_reconciled_line(
            log, _line("2026-12-08T09:15:00+05:30", source="kite"),
        ) is not None
        assert log.current_bars(symbol="ABC")[0]["source"] == "kite"

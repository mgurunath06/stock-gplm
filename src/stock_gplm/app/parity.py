"""Post-close comparison of Live Lab alerts with a batch replay of the same candles."""
from __future__ import annotations

import argparse
import json
import math
import os
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
import pandas as pd

from .live_lab import IST, TFS, evaluate_strategy_frame, intraday_frame, load_strats, load_watchlists

REPO = Path(__file__).resolve().parents[3]
REPORT_CONTRACT = "stock-gplm.parity.v1"
PRICE_FIELDS = ("entry", "stop", "target", "exit_price")
COMPARE_FIELDS = ("side", *PRICE_FIELDS, "exit_state")
PARITY_TIME = time(15, 35)


def _value(row: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in row:
            return row[name]
    return None


def _side(row: Mapping[str, Any]) -> str:
    raw = _value(row, "side", "direction")
    if raw is not None:
        side = str(raw).upper()
        return "SELL" if side in {"SELL", "SHORT"} else "BUY"
    return "SELL" if bool(row.get("short")) else "BUY"


def _exit_state(row: Mapping[str, Any]) -> str:
    state = _value(row, "exit_state", "state")
    if state is not None:
        return str(state)
    reason = str(_value(row, "exit_reason") or "OPEN_END")
    if reason == "PENDING_ENTRY":
        return "PENDING_ENTRY"
    if reason == "OPEN_END":
        return "OPEN"
    if reason.startswith("STOP"):
        return "STOP_HIT"
    if reason.startswith("TARGET"):
        return "TARGET_HIT"
    if reason == "TIME":
        return "TIME_EXIT"
    if reason == "SESSION_CLOSE":
        return "EOD_EXIT"
    return reason


def _normalise(row: Mapping[str, Any]) -> dict[str, Any]:
    signal_bar = _value(row, "signal_bar", "bar")
    timeframe = _value(row, "tf", "timeframe")
    if signal_bar is None or timeframe is None:
        raise ValueError("parity rows need a signal bar and timeframe")
    return {
        "symbol": str(row["symbol"]).upper().removesuffix("-EQ"),
        "tf": str(timeframe),
        "strategy": str(row["strategy"]),
        "signal_bar": str(signal_bar),
        "side": _side(row),
        "entry": _value(row, "entry", "entry_price"),
        "stop": _value(row, "stop"),
        "target": _value(row, "target"),
        "exit_state": _exit_state(row),
        "exit_price": _value(row, "exit_price", "exit"),
    }


def _key(row: Mapping[str, Any]) -> tuple[str, str, str, str]:
    return (str(row["symbol"]), str(row["tf"]), str(row["strategy"]), str(row["signal_bar"]))


def _same_price(left: Any, right: Any, tolerance: float) -> bool:
    if left is None or right is None:
        return left is None and right is None
    try:
        a, b = float(left), float(right)
    except (TypeError, ValueError):
        return left == right
    return math.isfinite(a) and math.isfinite(b) and math.isclose(a, b, rel_tol=0.0, abs_tol=tolerance)


def compare_parity(live_alert_rows: Sequence[Mapping[str, Any]],
                   replayed_trades: Sequence[Mapping[str, Any]], *,
                   price_tolerance: float = 0.01) -> dict[str, Any]:
    """Pure parity comparison, keyed by symbol/timeframe/strategy/signal bar."""
    live = {_key(row): row for row in map(_normalise, live_alert_rows)}
    replay = {_key(row): row for row in map(_normalise, replayed_trades)}
    if len(live) != len(live_alert_rows) or len(replay) != len(replayed_trades):
        raise ValueError("duplicate parity key")

    counts = {"matched": 0, "live_only": 0, "replay_only": 0, "field_mismatch": 0}
    mismatches: list[dict[str, Any]] = []
    for key in sorted(set(live) | set(replay)):
        left, right = live.get(key), replay.get(key)
        key_row = dict(zip(("symbol", "tf", "strategy", "signal_bar"), key))
        if right is None:
            counts["live_only"] += 1
            mismatches.append({"type": "live_only", "key": key_row, "live": left, "replay": None})
            continue
        if left is None:
            counts["replay_only"] += 1
            mismatches.append({"type": "replay_only", "key": key_row, "live": None, "replay": right})
            continue
        differences = []
        for field in COMPARE_FIELDS:
            same = _same_price(left[field], right[field], price_tolerance) if field in PRICE_FIELDS \
                else left[field] == right[field]
            if not same:
                differences.append({"field": field, "live": left[field], "replay": right[field]})
        if differences:
            counts["field_mismatch"] += 1
            mismatches.append({"type": "field_mismatch", "key": key_row, "differences": differences,
                               "live": left, "replay": right})
        else:
            counts["matched"] += 1

    mismatch_count = counts["live_only"] + counts["replay_only"] + counts["field_mismatch"]
    banner = ({"status": "ok", "message": f"Parity OK: {counts['matched']} alert(s) matched replay."}
              if not mismatch_count else
              {"status": "mismatch", "message": f"Parity mismatch: {mismatch_count} row(s) need review."})
    return {"contract": REPORT_CONTRACT, "price_tolerance": price_tolerance,
            "counts": counts, "mismatches": mismatches, "banner": banner}


def report_path(day: str, root: Path = REPO) -> Path:
    date.fromisoformat(day)
    return Path(root) / "var" / "reports" / "parity" / f"{day}.json"


def write_report(day: str, report: Mapping[str, Any], root: Path = REPO) -> Path:
    """Write one UTF-8 report atomically beneath ``var/reports/parity``."""
    target = report_path(day, root)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"date": day, **dict(report)}
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, target)
    return target


def replay_allowed(day: str, now: datetime | None = None,
                   is_session: Callable[[date], bool | None] | None = None) -> bool:
    """Return whether a dated replay may run; today's NSE session waits until 15:35 IST."""
    requested = date.fromisoformat(day)
    clock = now or datetime.now(IST)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=IST)
    clock = clock.astimezone(IST)
    session = is_session(requested) if is_session is not None else requested.weekday() < 5
    return not (requested == clock.date() and session is not False and clock.time() < PARITY_TIME)


def require_replay_allowed(day: str, now: datetime | None = None,
                           is_session: Callable[[date], bool | None] | None = None) -> None:
    if not replay_allowed(day, now, is_session):
        raise RuntimeError(f"refusing parity replay for {day} before 15:35 IST")


def load_live_alerts(day: str, root: Path = REPO) -> list[dict[str, Any]]:
    """Rebuild final alert rows from the append-only Live Lab event logs."""
    folder = Path(root) / "var" / "live-lab" / day
    rows: list[dict[str, Any]] = []
    for path in folder.glob("events*.jsonl"):
        with path.open("r", encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                row = json.loads(line)
                if row.get("kind") in {"ALERT", "ENTRY", "EXIT"} and row.get("id"):
                    rows.append(row)
    final: dict[str, dict[str, Any]] = {}
    for row in sorted(rows, key=lambda value: str(value.get("ts", ""))):
        final[str(row["id"])] = row
    return [row for row in final.values() if str(row.get("bar", "")).startswith(day)]


def _trade_row(symbol: str, timeframe: str, strategy: Mapping[str, Any], frame: pd.DataFrame,
               trade: Mapping[str, Any]) -> dict[str, Any]:
    signal_i = int(trade["signal_t"])
    return {
        "symbol": symbol, "tf": timeframe, "strategy": strategy["id"],
        "signal_bar": str(frame["label"].iloc[signal_i]),
        "side": "SELL" if strategy.get("dir") == "short" else "BUY",
        "entry": trade.get("entry_price"), "stop": trade.get("stop"), "target": trade.get("target"),
        "exit_state": _exit_state(trade), "exit_price": trade.get("exit_price"),
    }


def replay_frames(day: str, frames: Mapping[tuple[str, str], pd.DataFrame],
                  strategies: Iterable[Mapping[str, Any]],
                  live: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """Replay supplied completed frames through the exact Live Lab evaluator, longs and shorts alike.

    Shorts get the same settings-driven entry cut-off and square-off as live (a strategy's own exit values
    win), and short signals whose candle closes after the cut-off are skipped, exactly as live skips them.
    """
    from . import notify as NT
    from . import strategy_dsl as dsl
    from .settings import live_settings

    cfg = live_settings(live)
    strategies = list(strategies)

    out: list[dict[str, Any]] = []
    for (symbol, timeframe), frame in sorted(frames.items()):
        if frame.empty:
            continue
        context = dsl.Context.from_frame(frame, timeframe, timeframe in TFS)
        for strategy in strategies:
            if timeframe not in strategy["tfs"] or not strategy["apply"](symbol, timeframe):
                continue
            short = strategy.get("dir") == "short"
            defaults = ({"entry_cutoff": cfg["short_entry_cutoff"], "square_off": cfg["square_off"]}
                        if short else None)
            cutoff = str((strategy.get("exit") or {}).get("entry_cutoff", cfg["short_entry_cutoff"]))
            evaluated = evaluate_strategy_frame(dict(strategy), frame, context, symbol, timeframe, defaults)
            for trade in evaluated.trades:
                signal_i = int(trade["signal_t"])
                signals = evaluated.signals
                if signal_i < 1 or not (signals[signal_i] and not signals[signal_i - 1]):
                    continue
                label = str(frame["label"].iloc[signal_i])
                if short and timeframe in TFS and NT.bar_close(label, TFS[timeframe]).strftime("%H:%M") > cutoff:
                    continue
                if label.startswith(day):
                    out.append(_trade_row(symbol, timeframe, strategy, frame, trade))
    return out


def replay_stored_day(day: str, root: Path = REPO) -> list[dict[str, Any]]:
    """Load the bounded Live Lab universe from stored candles and replay the requested day."""
    from .context import App
    from .ingest import Ingestor

    config = Path(root) / "config" / "app" / "gplm.windows.json"
    app = App(config, quiet=True)
    try:
        research = app.s.section("research")
        strategy_home = Path(research.get("strategy_library_home") or (app.s.home / "strategy-library"))
        roots = [Path(root) / "config" / "strategies" / "library"]
        strategies, _ = load_strats(roots, strategy_home)
        watchlist_file = Path(root) / "deploy" / "oracle" / "live" / "watchlist.txt"
        defaults = [part for line in watchlist_file.read_text(encoding="utf-8").splitlines()
                    for part in line.split("#", 1)[0].split()]
        symbols = sorted({symbol for values in load_watchlists(defaults).values() for symbol in values})
        ingestor = Ingestor(app.s, app.db)
        frames: dict[tuple[str, str], pd.DataFrame] = {}
        for symbol in symbols:
            data = ingestor.ingest_recent_minute(symbol, 25)
            minute = data.minute
            if minute.empty:
                continue
            minute = minute[minute["session"].astype(str) <= day].copy()
            minute["ts"] = pd.to_datetime(minute["start_ns"], utc=True).dt.tz_convert(IST)
            for timeframe, minutes in TFS.items():
                frame = intraday_frame(minute, minutes)
                if not frame.empty:
                    frames[(symbol, timeframe)] = frame
        return replay_frames(day, frames, strategies, app.s.section("live"))
    finally:
        app.close()


def _calendar_checker(root: Path) -> Callable[[date], bool | None] | None:
    from .session_calendar import load_registered_calendar
    from .settings import load

    settings = load(root / "config" / "app" / "gplm.windows.json")
    if settings.db_path.exists():
        from .context import App

        app = App(settings.path, readonly=True, quiet=True)
        try:
            calendar = load_registered_calendar(app.s, app.db)
        finally:
            app.close()
    else:
        calendar = load_registered_calendar(settings)
    return calendar.is_session if calendar is not None else None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="trading date, YYYY-MM-DD")
    args = parser.parse_args(argv)
    require_replay_allowed(args.date, is_session=_calendar_checker(REPO))
    live = load_live_alerts(args.date)
    replay = replay_stored_day(args.date)
    path = write_report(args.date, compare_parity(live, replay))
    print(json.dumps({"report": str(path), "banner": json.loads(path.read_text(encoding="utf-8"))["banner"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

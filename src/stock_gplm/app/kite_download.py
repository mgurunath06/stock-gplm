"""Zerodha Kite Connect historical minute-candle downloader (owner request, 2026-11-30).

Fetches NSE cash-equity 1-minute candles for a stock universe (default Nifty 200) plus
NIFTY 50, from a start date (default 2015-01-01) to yesterday, into a new raw folder that
is never edited afterwards:

    <data_root>/kite-minute/NSE/<SYMBOL>/<from>_<to>.csv.gz      one file per request window
    <data_root>/kite-minute/NSE/<SYMBOL>/<from>_<to>.csv.gz.json  manifest (rows, sha256, retrieved_at)

Commands (run from the app folder with PYTHONPATH=src):
    python -m stock_gplm.app.kite_download login      # opens the Zerodha login page; once a day
    python -m stock_gplm.app.kite_download download   # resumable; skips finished windows
    python -m stock_gplm.app.kite_download status

Credentials: KITE_API_KEY / KITE_API_SECRET in %APPDATA%/stock-gplm/kite.env (or the
environment).  The daily access token is stored under the state folder, outside git.
Only data endpoints are used; nothing places orders.  Values are never printed.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

API = "https://api.kite.trade"
LOGIN_URL = "https://kite.zerodha.com/connect/login?v=3&api_key={key}"
CALLBACK_HOST, CALLBACK_PORT, CALLBACK_PATH = "127.0.0.1", 8770, "/kite/callback"
IST = timezone(timedelta(hours=5, minutes=30))
APP_ROOT = Path(__file__).resolve().parents[3]          # .../StockGLPM/app
PROJECT_ROOT = APP_ROOT.parent                          # .../StockGLPM
DEFAULTS = {
    "env_file": str(Path(os.environ.get("APPDATA", str(Path.home()))) / "stock-gplm" / "kite.env"),
    "token_file": str(PROJECT_ROOT / "state" / "kite" / "access_token.json"),
    "data_root": str(PROJECT_ROOT / "data" / "raw" / "kite-minute" / "NSE"),
    "universe_file": str(PROJECT_ROOT / "data" / "reference" / "nifty-constituents" / "ind_nifty200list.csv"),
    "extra_symbols": ["NIFTY 50"],
    "start": "2015-01-01",
    "window_days": 60,          # Kite limit for the minute interval per request
    "min_interval_s": 0.36,     # stays under 3 requests per second
}


class KiteError(RuntimeError):
    pass


class TokenExpired(KiteError):
    pass


# ---------------------------------------------------------------- credentials
def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    for key in ("KITE_API_KEY", "KITE_API_SECRET"):
        if os.environ.get(key):
            values[key] = os.environ[key]
    return values


def credentials(env_file: Path) -> tuple[str, str]:
    env = read_env(env_file)
    key, secret = env.get("KITE_API_KEY", ""), env.get("KITE_API_SECRET", "")
    if not key or not secret:
        raise SystemExit(f"KITE_API_KEY and KITE_API_SECRET must be set in {env_file}")
    return key, secret


def checksum(api_key: str, request_token: str, api_secret: str) -> str:
    return hashlib.sha256((api_key + request_token + api_secret).encode("utf-8")).hexdigest()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    with open(tmp, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def save_token(path: Path, api_key: str, access_token: str, now: datetime | None = None) -> None:
    now = now or datetime.now(IST)
    # Kite access tokens expire at about 06:00 IST the next morning.
    expiry = (now + timedelta(days=1)).replace(hour=6, minute=0, second=0, microsecond=0)
    if now.hour < 6:
        expiry -= timedelta(days=1)
    payload = {"api_key": api_key, "access_token": access_token,
               "created_at": now.isoformat(), "expires_at": expiry.isoformat()}
    _atomic_write(path, json.dumps(payload, indent=1).encode("utf-8"))


def load_token(path: Path, api_key: str, now: datetime | None = None) -> str:
    if not path.exists():
        raise TokenExpired("no access token yet: run the login command")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("api_key") != api_key:
        raise TokenExpired("token belongs to a different API key: run the login command")
    if datetime.fromisoformat(payload["expires_at"]) <= (now or datetime.now(IST)):
        raise TokenExpired("access token expired (they last until ~06:00 IST): run the login command")
    return str(payload["access_token"])


# ---------------------------------------------------------------- HTTP
Transport = Callable[[str, str, Mapping[str, str], bytes | None], tuple[int, bytes]]


def urllib_transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


class Kite:
    def __init__(self, api_key: str, access_token: str = "", transport: Transport = urllib_transport,
                 min_interval_s: float = DEFAULTS["min_interval_s"], sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.api_key, self.access_token = api_key, access_token
        self.transport, self.min_interval_s, self.sleep, self.clock = transport, min_interval_s, sleep, clock
        self._last = -1e9
        self.requests = 0

    def _headers(self) -> dict[str, str]:
        h = {"X-Kite-Version": "3", "User-Agent": "stock-gplm-kite-download"}
        if self.access_token:
            h["Authorization"] = f"token {self.api_key}:{self.access_token}"
        return h

    def call(self, method: str, path: str, params: Mapping[str, str] | None = None,
             form: Mapping[str, str] | None = None, raw: bool = False) -> Any:
        url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
        body = urllib.parse.urlencode(form).encode("utf-8") if form else None
        headers = self._headers()
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        for attempt in range(6):
            wait = self.min_interval_s - (self.clock() - self._last)
            if wait > 0:
                self.sleep(wait)
            self._last = self.clock()
            self.requests += 1
            try:
                status, data = self.transport(method, url, headers, body)
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                if attempt == 5:
                    raise KiteError(f"network error: {exc}") from exc
                self.sleep(2 ** attempt)
                continue
            if status == 429 or status >= 500:
                if attempt == 5:
                    raise KiteError(f"HTTP {status} after retries for {path}")
                self.sleep(2 ** attempt)
                continue
            if raw and status == 200:
                return data
            try:
                payload = json.loads(data.decode("utf-8"))
            except ValueError as exc:
                raise KiteError(f"HTTP {status}: unreadable response for {path}") from exc
            if status == 403 or payload.get("error_type") == "TokenException":
                raise TokenExpired("Kite rejected the access token: run the login command")
            if status != 200 or payload.get("status") != "success":
                raise KiteError(f"HTTP {status} {payload.get('error_type', '')}: {payload.get('message', '')}")
            return payload.get("data")
        raise KiteError("unreachable")

    def session(self, request_token: str, api_secret: str) -> str:
        data = self.call("POST", "/session/token", form={
            "api_key": self.api_key, "request_token": request_token,
            "checksum": checksum(self.api_key, request_token, api_secret)})
        return str(data["access_token"])

    def instruments(self, exchange: str = "NSE") -> list[dict[str, str]]:
        data = self.call("GET", f"/instruments/{exchange}", raw=True)
        return list(csv.DictReader(io.StringIO(data.decode("utf-8"))))

    def minute_candles(self, token: int, start: date, end: date) -> list[list[Any]]:
        data = self.call("GET", f"/instruments/historical/{token}/minute", params={
            "from": f"{start.isoformat()} 09:00:00", "to": f"{end.isoformat()} 16:00:00", "oi": "0"})
        return list(data.get("candles") or [])

    def minute_range(self, token: int, from_dt: datetime, to_dt: datetime) -> list[list[Any]]:
        """Fetch exactly one missing minute range, retaining Kite's 3 req/s throttle."""

        data = self.call("GET", f"/instruments/historical/{token}/minute", params={
            "from": from_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "to": to_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "oi": "0",
        })
        return list(data.get("candles") or [])


# ---------------------------------------------------------------- login
def login(cfg: Mapping[str, Any], open_browser: bool = True, timeout_s: int = 600) -> None:
    env_file, token_file = Path(cfg["env_file"]), Path(cfg["token_file"])
    api_key, api_secret = credentials(env_file)
    got: dict[str, str] = {}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            query = dict(urllib.parse.parse_qsl(parsed.query))
            ok = parsed.path == CALLBACK_PATH and query.get("status") == "success" and query.get("request_token")
            if ok:
                got["request_token"] = query["request_token"]
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            text = "Kite login received. You can close this tab." if ok else "Kite login failed or was cancelled."
            self.wfile.write(f"<html><body><h3>{text}</h3></body></html>".encode("utf-8"))
            if ok:
                done.set()

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer((CALLBACK_HOST, CALLBACK_PORT), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = LOGIN_URL.format(key=urllib.parse.quote(api_key))
    print(f"Opening the Zerodha login page. If it does not open, visit:\n{url}", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        if not done.wait(timeout_s):
            raise SystemExit("no login within the time limit; run login again")
    finally:
        server.shutdown()
    access = Kite(api_key).session(got["request_token"], api_secret)
    save_token(token_file, api_key, access)
    print(f"Logged in. Access token saved (valid until about 06:00 IST): {token_file}")


# ---------------------------------------------------------------- download
def universe(cfg: Mapping[str, Any], symbols: Sequence[str] | None = None) -> list[str]:
    if symbols:
        return list(symbols)
    out: list[str] = []
    with open(cfg["universe_file"], newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            if row.get("Symbol") and row.get("Series", "EQ").strip() == "EQ":
                out.append(row["Symbol"].strip())
    out.extend(cfg.get("extra_symbols") or [])
    return list(dict.fromkeys(out))


def windows(start: date, end: date, days: int) -> list[tuple[date, date]]:
    out, cur = [], start
    while cur <= end:
        stop = min(end, cur + timedelta(days=days - 1))
        out.append((cur, stop))
        cur = stop + timedelta(days=1)
    return out


def safe_name(symbol: str) -> str:
    return "".join(c if c.isalnum() or c in "-_&" else "_" for c in symbol)


def window_path(root: Path, symbol: str, start: date, end: date) -> Path:
    return root / safe_name(symbol) / f"{start.isoformat()}_{end.isoformat()}.csv.gz"


def write_window(path: Path, symbol: str, token: int, start: date, end: date, candles: Iterable[Sequence[Any]]) -> dict[str, Any]:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
    rows = 0
    for candle in candles:
        writer.writerow(list(candle[:6]))
        rows += 1
    raw = gzip.compress(buf.getvalue().encode("utf-8"), mtime=0)
    _atomic_write(path, raw)
    manifest = {"source": "kite-connect historical minute", "symbol": symbol, "instrument_token": token,
                "from": start.isoformat(), "to": end.isoformat(), "rows": rows,
                "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw),
                "retrieved_at": datetime.now(IST).isoformat()}
    _atomic_write(path.with_name(path.name + ".json"), json.dumps(manifest, indent=1).encode("utf-8"))
    return manifest


def window_done(path: Path) -> bool:
    meta = path.with_name(path.name + ".json")
    if not (path.exists() and meta.exists()):
        return False
    try:
        info = json.loads(meta.read_text(encoding="utf-8"))
        return hashlib.sha256(path.read_bytes()).hexdigest() == info["sha256"]
    except (ValueError, KeyError, OSError):
        return False


def token_map(rows: Iterable[Mapping[str, str]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for row in rows:
        if row.get("exchange") != "NSE":
            continue
        if row.get("segment") == "INDICES" or row.get("instrument_type") == "EQ":
            out[row["tradingsymbol"]] = int(row["instrument_token"])
    return out


def all_eq_symbols(rows: Iterable[Mapping[str, str]]) -> list[str]:
    """Every plain NSE cash-equity symbol (EQ series: no '-BE', '-SM' etc. suffix)."""
    out = [r["tradingsymbol"] for r in rows
           if r.get("exchange") == "NSE" and r.get("segment") == "NSE" and r.get("instrument_type") == "EQ"
           and "-" not in r.get("tradingsymbol", "")]
    return sorted(set(out))


def download(cfg: Mapping[str, Any], kite: Kite, symbols: Sequence[str] | None = None,
             end: date | None = None, log: Callable[[str], None] = print, all_eq: bool = False) -> dict[str, Any]:
    root = Path(cfg["data_root"])
    start = date.fromisoformat(str(cfg["start"]))
    end = end or (datetime.now(IST).date() - timedelta(days=1))
    rows = kite.instruments("NSE")
    tokens = token_map(rows)
    names = all_eq_symbols(rows) if all_eq else universe(cfg, symbols)
    missing = [s for s in names if s not in tokens]
    if missing:
        log(f"not found on Kite NSE (skipped): {', '.join(missing)}")
    plan = windows(start, end, int(cfg["window_days"]))
    totals = {"symbols": 0, "windows_fetched": 0, "windows_skipped": 0, "rows": 0, "missing": missing}
    for n, symbol in enumerate([s for s in names if s in tokens], start=1):
        fetched = rows = 0
        for a, b in plan:
            path = window_path(root, symbol, a, b)
            if window_done(path):
                totals["windows_skipped"] += 1
                continue
            candles = kite.minute_candles(tokens[symbol], a, b)
            info = write_window(path, symbol, tokens[symbol], a, b, candles)
            fetched += 1
            rows += info["rows"]
        totals["symbols"] += 1
        totals["windows_fetched"] += fetched
        totals["rows"] += rows
        log(f"[{n}/{len(names) - len(missing)}] {symbol}: {fetched} windows fetched, {rows} candles")
    return totals


def last_stored_date(root: Path, symbol: str) -> date | None:
    """Newest verified window end already stored for a symbol."""

    latest: date | None = None
    folder = root / safe_name(symbol)
    for meta in folder.glob("*.csv.gz.json") if folder.exists() else ():
        data = meta.with_name(meta.name[:-5])
        if not window_done(data):
            continue
        try:
            end = date.fromisoformat(str(json.loads(meta.read_text(encoding="utf-8"))["to"]))
        except (OSError, ValueError, KeyError, TypeError):
            continue
        latest = end if latest is None or end > latest else latest
    return latest


def incremental_download(
    cfg: Mapping[str, Any], kite: Kite, symbols: Sequence[str] | None = None,
    *, end: date, log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Append only post-history windows; verified existing files are never requested again."""

    root = Path(cfg["data_root"])
    configured_start = date.fromisoformat(str(cfg["start"]))
    instruments = kite.instruments("NSE")
    tokens = token_map(instruments)
    names = universe(cfg, symbols)
    missing = [symbol for symbol in names if symbol not in tokens]
    totals = {"symbols": 0, "windows_fetched": 0, "windows_skipped": 0, "rows": 0, "missing": missing}
    available = [symbol for symbol in names if symbol in tokens]
    for index, symbol in enumerate(available, start=1):
        previous = last_stored_date(root, symbol)
        start = configured_start if previous is None else previous + timedelta(days=1)
        fetched = row_count = 0
        if start <= end:
            for window_start, window_end in windows(start, end, int(cfg["window_days"])):
                path = window_path(root, symbol, window_start, window_end)
                if window_done(path):
                    totals["windows_skipped"] += 1
                    continue
                info = write_window(
                    path, symbol, tokens[symbol], window_start, window_end,
                    kite.minute_candles(tokens[symbol], window_start, window_end),
                )
                fetched += 1
                row_count += int(info["rows"])
        totals["symbols"] += 1
        totals["windows_fetched"] += fetched
        totals["rows"] += row_count
        log(f"[{index}/{len(available)}] {symbol}: {fetched} incremental windows, {row_count} candles")
    return totals


def last_completed_trading_day(now: datetime | None = None) -> date:
    local = (now or datetime.now(IST)).astimezone(IST)
    candidate = local.date() if local.time() >= datetime.strptime("15:45", "%H:%M").time() else local.date() - timedelta(days=1)
    try:
        from ..trading_calendar import load
        trading = {date.fromisoformat(item) for item in load()}
    except (ImportError, OSError, ValueError):
        trading = set()
    while candidate.weekday() >= 5 or (trading and candidate not in trading):
        candidate -= timedelta(days=1)
    return candidate


def status(cfg: Mapping[str, Any]) -> dict[str, Any]:
    root = Path(cfg["data_root"])
    files = list(root.glob("*/*.csv.gz.json")) if root.exists() else []
    rows = 0
    first: str | None = None
    for meta in files:
        info = json.loads(meta.read_text(encoding="utf-8"))
        rows += int(info["rows"])
        if info["rows"] and (first is None or info["from"] < first):
            first = info["from"]
    return {"data_root": str(root), "symbols": len({m.parent.name for m in files}),
            "windows": len(files), "candles": rows, "earliest_window_with_data": first}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="kite_download", description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=["login", "download", "status"])
    ap.add_argument("--symbols", help="comma list instead of the universe file")
    ap.add_argument("--start", help="first date YYYY-MM-DD (default 2015-01-01)")
    ap.add_argument("--end", help="last date YYYY-MM-DD (default yesterday)")
    ap.add_argument("--data-root")
    ap.add_argument("--universe-file", help="NSE index list CSV (Symbol column) instead of Nifty 200")
    ap.add_argument("--all-eq", action="store_true", help="every plain NSE EQ symbol on Kite")
    ap.add_argument("--incremental", action="store_true", help="download only dates after each symbol's last stored date")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args(argv)
    cfg = dict(DEFAULTS)
    if args.start:
        cfg["start"] = args.start
    if args.data_root:
        cfg["data_root"] = args.data_root
    if args.universe_file:
        cfg["universe_file"] = args.universe_file
    if args.command == "login":
        login(cfg, open_browser=not args.no_browser)
        return 0
    if args.command == "status":
        print(json.dumps(status(cfg), indent=1))
        return 0
    api_key, _ = credentials(Path(cfg["env_file"]))
    try:
        kite = Kite(api_key, load_token(Path(cfg["token_file"]), api_key))
        symbols = [s.strip() for s in args.symbols.split(",")] if args.symbols else None
        end = date.fromisoformat(args.end) if args.end else None
        totals = (incremental_download(
            cfg, kite, symbols, end=end or last_completed_trading_day(),
            log=lambda m: print(m, flush=True),
        ) if args.incremental else download(
            cfg, kite, symbols, end, log=lambda m: print(m, flush=True), all_eq=args.all_eq,
        ))
    except TokenExpired as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(totals, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

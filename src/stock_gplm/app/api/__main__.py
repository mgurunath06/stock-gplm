"""Run the Stock GPLM read API with Python's standard-library HTTP server."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, time as clock_time, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
from threading import Event as ThreadEvent, Thread
import time
from typing import Any

from ..eventlog import EventLog, ThreadLocalEventLog
from ..live_lab import REPO
from ..notify_ntfy import NtfyNotifier
from ..receiver import control_home, event_log_path
from ..settings import load
from ..strategy_library import StrategyLibrary
from ..universe import LiveUniverse
from .auth import TokenStore, ensure_users_file
from .handlers import ApiContext, handle, strategies, today
from .worker import ApiWorker
from .reliability import HourlyStorageProbe, IST, append_uptime, live_readiness


LOGGER = logging.getLogger(__name__)


def _trusted_tailscale_logins(api: Mapping[str, Any]) -> list[str]:
    configured: Any
    if "GPLM_TRUSTED_TAILSCALE_LOGINS" in os.environ:
        configured = os.environ["GPLM_TRUSTED_TAILSCALE_LOGINS"].split(",")
    else:
        configured = api.get("trusted_tailscale_logins", ["m.gurunath@gmail.com"])
        if configured is None:
            configured = ["m.gurunath@gmail.com"]
        if isinstance(configured, str):
            configured = configured.split(",")
    return [str(item).strip() for item in configured if str(item).strip()]


class ApiServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], context: ApiContext) -> None:
        self.context = context
        super().__init__(address, ApiRequestHandler)


class ApiRequestHandler(BaseHTTPRequestHandler):
    server: ApiServer

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler contract
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler contract
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        body = b""
        if method == "POST":
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                size = -1
            if size < 0 or size > 64 * 1024:
                payload = json.dumps({"error": "invalid request size", "where": self.path}).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            body = self.rfile.read(size)
        request = {
            "method": method,
            "path": self.path,
            "headers": dict(self.headers.items()),
            "body": body,
            "remote_addr": self.client_address[0],
        }
        status, headers, body = handle(request, self.server.context)
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        if isinstance(body, bytes):
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if isinstance(body, bytes):
            self.wfile.write(body)
        else:
            for chunk in body:
                self.wfile.write(chunk)
                self.wfile.flush()
        self.wfile.flush()
        while self.server.context.after_response:
            callback = self.server.context.after_response.pop(0)
            try:
                callback()
            except Exception:
                LOGGER.exception("post-response API action failed")

    def log_message(self, message: str, *args: Any) -> None:
        LOGGER.info("API %s - %s", self.address_string(), message % args)


def build_context(
    event_log: Any = None,
    *,
    notifier: Any = None,
    supervisor_client: Any = None,
) -> ApiContext:
    settings = load(REPO / "config" / "app" / "gplm.windows.json")
    research = settings.section("research")
    writable = Path(research.get("strategy_library_home") or (settings.home / "strategy-library"))
    library = StrategyLibrary([REPO / "config" / "strategies" / "library"], writable)
    home = control_home()
    api = settings.section("api")
    port = int(api.get("port", 8766))
    public_base_url = str(api.get("public_base_url") or f"http://127.0.0.1:{port}")
    raw_allowed = api.get("allowed_origins", ())
    if isinstance(raw_allowed, str):
        raw_allowed = (raw_allowed,)
    allowed = tuple(str(item) for item in raw_allowed if str(item).strip())
    users_path = home / "web-users.json"
    ensure_users_file(users_path)
    return ApiContext(
        event_log or EventLog(event_log_path()),
        library,
        TokenStore(home / "api-device-tokens.json"),
        notifier=notifier,
        supervisor_client=supervisor_client,
        public_base_url=public_base_url,
        allowed_origins=allowed,
        trusted_tailscale_logins=_trusted_tailscale_logins(api),
        universe=LiveUniverse(settings.home),
        users_path=users_path,
        uptime_dir=REPO / "state" / "uptime",
        storage_probe=HourlyStorageProbe(REPO, event_log_path()),
    )


def warm_response_cache(context: ApiContext) -> None:
    """Populate the two cold-phone endpoints through their normal single-flight cache."""

    context.response_cache.get(
        "today?watchlist=nifty200&view=focus", time.monotonic,
        lambda: today(context, {"watchlist": "nifty200", "view": "focus"}),
    )
    context.response_cache.get("strategies?", time.monotonic, lambda: strategies(context))


def run_cache_warmer(context: ApiContext, stop: ThreadEvent, *, interval: float = 5.0) -> None:
    while not stop.is_set():
        local = datetime.now(IST)
        if local.weekday() < 5 and clock_time(9, 0) <= local.time() <= clock_time(15, 45):
            try:
                warm_response_cache(context)
            except Exception:
                LOGGER.exception("API response-cache warm failed")
        stop.wait(interval)


def run_worker_loop(
    worker: ApiWorker,
    status_log: EventLog,
    stop: ThreadEvent,
    *,
    uptime_dir: Path,
    interval: float = 60.0,
) -> None:
    """Run worker cycles without allowing any exception to leave this thread."""

    while not stop.is_set():
        now = datetime.now(timezone.utc)
        try:
            previous: dict[str, Any] = {}
            for event in status_log.process_status_events():
                if event.payload.get("process") == "api" and isinstance(event.payload.get("payload"), Mapping):
                    previous = dict(event.payload["payload"])
            try:
                worker.process_once()
                status_log.set_process_status("api", {**previous,
                    "state": "running", "worker_last_ok_at": now.isoformat(), "worker_last_error": None, "paper_errors": dict(sorted(__import__("stock_gplm.app.api.worker", fromlist=["PAPER_ERRORS"]).PAPER_ERRORS.items(), key=lambda kv: -kv[1])[:5]),
                })
            except Exception as exc:  # noqa: BLE001 - one failed cycle is status, not process death
                LOGGER.exception("API background worker cycle failed")
                try:
                    status_log.set_process_status("api", {**previous,
                        "state": "running", "worker_last_error": str(exc) or type(exc).__name__,
                    })
                except Exception:
                    LOGGER.exception("API worker failure status could not be recorded")
            try:
                readiness = live_readiness(status_log, now)
                append_uptime(uptime_dir, now, "ok" if readiness["status"] == "green" else "degraded")
            except Exception:  # uptime evidence must not affect serving or the next worker cycle
                LOGGER.exception("API uptime sample failed")
        except Exception:  # even status-read failures must not end the daemon loop
            LOGGER.exception("API background cycle setup failed")
        stop.wait(interval)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = load(REPO / "config" / "app" / "gplm.windows.json")
    api = settings.section("api")
    host = str(api.get("host", "127.0.0.1"))
    if host in {"0.0.0.0", "::"}:
        raise ValueError("the API default interface must not be a wildcard address")
    port = int(api.get("port", 8766))
    log_path = event_log_path()
    log = EventLog(log_path)
    worker_log = EventLog(log_path)
    notifier = NtfyNotifier()
    from ..cli import SupervisorClient

    context = build_context(ThreadLocalEventLog(log), notifier=notifier, supervisor_client=SupervisorClient())
    try:
        warm_response_cache(context)
    except Exception:
        LOGGER.exception("Initial API response-cache warm failed")
    worker = ApiWorker(worker_log, control_home() / "api-notifier-cursor.json", notifier)
    servers = [ApiServer((host, port), context)]
    tailscale = str(api.get("tailscale_host", "")).strip()
    if tailscale:
        if tailscale in {"0.0.0.0", "::"}:
            raise ValueError("tailscale_host must name a private interface, not a wildcard")
        servers.append(ApiServer((tailscale, port), context))
    threads = [Thread(target=server.serve_forever, name=f"api-{server.server_address[0]}", daemon=True)
               for server in servers]
    for thread in threads:
        thread.start()
    log.set_process_status("api", {"state": "running", "interfaces": [server.server_address[0] for server in servers],
                                   "port": port})
    worker_stop = ThreadEvent()
    worker_thread = Thread(
        target=run_worker_loop,
        args=(worker, worker_log, worker_stop),
        kwargs={"uptime_dir": REPO / "state" / "uptime"},
        name="api-worker", daemon=True,
    )
    worker_thread.start()
    cache_stop = ThreadEvent()
    cache_thread = Thread(target=run_cache_warmer, args=(context, cache_stop), name="api-cache-warmer", daemon=True)
    cache_thread.start()
    try:
        while True:
            time.sleep(3600.0)
    except KeyboardInterrupt:
        return 0
    finally:
        worker_stop.set()
        cache_stop.set()
        worker_thread.join(timeout=2.0)
        cache_thread.join(timeout=2.0)
        for server in servers:
            server.shutdown()
            server.server_close()
        notifier.close()
        worker_log.close()
        log.close()


if __name__ == "__main__":
    raise SystemExit(main())

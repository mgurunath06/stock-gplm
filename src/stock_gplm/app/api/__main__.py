"""Run the Stock GPLM read API with Python's standard-library HTTP server."""
from __future__ import annotations

from collections.abc import Iterable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
from threading import Thread
import time
from typing import Any

from ..eventlog import EventLog
from ..live_lab import REPO
from ..notify_ntfy import NtfyNotifier
from ..receiver import control_home, event_log_path
from ..settings import load
from ..strategy_library import StrategyLibrary
from .auth import TokenStore
from .handlers import ApiContext, handle
from .worker import ApiWorker


LOGGER = logging.getLogger(__name__)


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
        request = {"method": method, "path": self.path, "headers": dict(self.headers.items())}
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

    def log_message(self, message: str, *args: Any) -> None:
        LOGGER.info("API %s - %s", self.address_string(), message % args)


def build_context(event_log: EventLog | None = None) -> ApiContext:
    settings = load(REPO / "config" / "app" / "gplm.windows.json")
    research = settings.section("research")
    writable = Path(research.get("strategy_library_home") or (settings.home / "strategy-library"))
    library = StrategyLibrary([REPO / "config" / "strategies" / "library"], writable)
    home = control_home()
    return ApiContext(
        event_log or EventLog(event_log_path()),
        library,
        TokenStore(home / "api-device-tokens.json"),
    )


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = load(REPO / "config" / "app" / "gplm.windows.json")
    api = settings.section("api")
    host = str(api.get("host", "127.0.0.1"))
    if host in {"0.0.0.0", "::"}:
        raise ValueError("the API default interface must not be a wildcard address")
    port = int(api.get("port", 8766))
    log = EventLog(event_log_path())
    context = build_context(log)
    notifier = NtfyNotifier()
    worker = ApiWorker(log, control_home() / "api-notifier-cursor.json", notifier)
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
    try:
        while True:
            worker.process_once()
            time.sleep(60.0)
    except KeyboardInterrupt:
        return 0
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
        notifier.close()
        log.close()


if __name__ == "__main__":
    raise SystemExit(main())

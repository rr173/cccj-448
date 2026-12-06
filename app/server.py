"""HTTP server: routing, JSON framing, error mapping, persistence hook."""
from __future__ import annotations

import json
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from .http import ROUTER, json_body
from .util import DomainError
from .store import Store


class WorkshopServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, store_path):
        self.store_path = store_path
        self.store = Store.load(store_path)
        self.store.path = store_path
        super().__init__(addr, Handler)

    def persist(self):
        self.store.save(self.store_path)


class Handler(BaseHTTPRequestHandler):
    server_version = "Workshop/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep the console quiet
        if self.server.store_path and sys.stderr.isatty():
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # ------------------------------------------------------------- verbs
    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _dispatch(self, method):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        try:
            handler, params = ROUTER.match(method, path)
            if method in ("POST", "PUT"):
                body = json_body(self)
            else:
                body = {}
            # Serialize the whole check-then-mutate-and-persist critical
            # section so concurrent refund applications cannot both pass the
            # quota checks and over-refund.
            with self.server.store.lock:
                result = handler(self.server.store, body, params)
                if isinstance(result, tuple):
                    status, payload = result
                else:
                    status, payload = 200, result
                self.server.persist()
            self._send(status, payload)
        except DomainError as exc:
            self._send(exc.status, {"error": exc.message,
                                    "details": exc.details})
        except Exception as exc:  # noqa: BLE001 - report, never leak a stack
            traceback.print_exc(file=sys.stderr)
            self._send(500, {"error": "internal error", "detail": str(exc)})

    def _send(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False, sort_keys=False,
                          separators=(",", ":")).encode("utf-8") + b"\n"
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


def serve(host, port, store_path):
    srv = WorkshopServer((host, port), store_path)
    print(f"workshop service listening on http://{host}:{port} (state: {store_path})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()

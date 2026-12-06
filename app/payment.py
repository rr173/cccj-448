"""Standalone local mock payment service for deposit refunds.

This is *not* a real payment channel: it is a separately startable / stoppable
HTTP service that plays the role of the original payment source (WeChat Pay,
Alipay, ...).  The reception desk (``app.deposits``) posts a refund with a
stable application id and later re-queries it by the same id.

Safety properties simulated here

* A refund application id is an idempotency key.  Re-posting the same id with
  the same payload returns the original record and never moves money twice;
  reusing the id for a different amount/credential is a 409.
* Every refund's final result is persisted to the state file, so restarting
  this service (and the desk) does not lose or duplicate a refund.
* Simulation scripts let a test/demo force the awkward real-world case
  "the money was already refunded but the desk never got the reply":

  - ``success``      terminal ``succeeded`` in the create response (default);
  - ``fail``         terminal ``failed`` in the create response;
  - ``late_success`` the refund is recorded ``succeeded`` and persisted, but
                     the HTTP reply is dropped after the desk's timeout;
  - ``silent``       the refund stays ``pending`` and the reply is dropped;
                     an admin ``resolve`` then decides the final outcome.

Run:  python3 -m app.payment --payment-id pay-mock --port 9201 \
          --state data/payment.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from .http import Router, json_body
from .store import _encode_default, _fsync_write
from .util import DomainError, fmt_dt, now

# The desk waits PAY_TIMEOUT (see app.deposits) before declaring a result
# unknown; dropped replies outlive that timeout but not the demo/test run.
DROP_DELAY = 1.6

BEHAVIORS = ("success", "fail", "late_success", "silent")
TERMINAL_STATES = ("succeeded", "failed")

# Returned by a handler when the simulated reply must be dropped entirely
# (the connection is closed without an HTTP response).
DROP_REPLY = object()


# --------------------------------------------------------------------- store
class PaymentStore:
    def __init__(self, payment_id):
        self.payment_id = payment_id
        self.refunds = {}          # application_id -> refund record
        self.behaviors = {}        # application_id -> behavior script
        self.default_behavior = "success"
        self.audit = []
        self.lock = threading.RLock()
        self.path = None

    def log(self, kind, **payload):
        self.audit.append({"at": fmt_dt(now()), "kind": kind, **payload})

    def to_dict(self):
        return {"payment_id": self.payment_id,
                "refunds": self.refunds,
                "behaviors": self.behaviors,
                "default_behavior": self.default_behavior,
                "audit": self.audit}

    def save(self, path=None):
        path = path or self.path
        if not path:
            return
        with self.lock:
            text = json.dumps(self.to_dict(), ensure_ascii=False, indent=2,
                              sort_keys=True, default=_encode_default) + "\n"
            _fsync_write(path, text)

    @classmethod
    def load(cls, path, payment_id=None):
        if not os.path.exists(path):
            store = cls(payment_id or "payment-1")
            store.path = path
            return store
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        file_id = raw.get("payment_id")
        if payment_id and file_id and payment_id != file_id:
            raise SystemExit(
                f"state file {path} belongs to payment service {file_id!r}, "
                f"not {payment_id!r}")
        store = cls(file_id or payment_id or "payment-1")
        store.path = path
        store.refunds = raw.get("refunds") or {}
        store.behaviors = raw.get("behaviors") or {}
        store.default_behavior = raw.get("default_behavior") or "success"
        store.audit = raw.get("audit") or []
        return store


# ------------------------------------------------------------------ helpers
def _need(body, field):
    value = body.get(field)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise DomainError(400, f"missing required field {field!r}")
    return value


def _cents(value, field):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise DomainError(400, f"{field} must be a positive integer amount in cents")
    return value


def refund_view(rec):
    return {"id": rec["application_id"], "application_id": rec["application_id"],
            "loan_id": rec.get("loan_id"), "credential": rec["credential"],
            "source": rec.get("source"), "amount": rec["amount"],
            "status": rec["status"], "reason": rec.get("reason"),
            "created_at": rec["created_at"], "updated_at": rec.get("updated_at"),
            "finished_at": rec.get("finished_at"),
            "history": rec.get("history") or []}


def _finish(rec, status, reason=None):
    ts = fmt_dt(now())
    rec["status"] = status
    rec["reason"] = reason
    rec["finished_at"] = ts
    rec["updated_at"] = ts
    rec.setdefault("history", []).append(
        {"at": ts, "event": "result", "status": status, "reason": reason})


def _same_request(rec, body, amount, credential, loan_id):
    return (rec["amount"] == amount
            and rec["credential"] == credential
            and (rec.get("loan_id") or None) == (loan_id or None))


# ------------------------------------------------------------------ handlers
def health(store, body, params):
    return 200, {"ok": True, "payment_id": store.payment_id}


def create_refund(store, body, params):
    app_id = _need(body, "application_id")
    if not isinstance(app_id, str):
        raise DomainError(400, "application_id must be a string")
    amount = _cents(body.get("amount"), "amount")
    credential = _need(body, "credential")
    loan_id = body.get("loan_id")
    source = body.get("source")
    behavior = store.behaviors.get(app_id) or store.default_behavior
    if behavior not in BEHAVIORS:
        raise DomainError(400, f"unknown simulation behavior {behavior!r}")

    drop_reply = False
    with store.lock:
        existing = store.refunds.get(app_id)
        if existing is not None:
            if not _same_request(existing, body, amount, credential, loan_id):
                raise DomainError(409, "application_id is already used for a "
                                       "different refund; the original refund stands",
                                  details=[{"existing": refund_view(existing)}])
            return 200, refund_view(existing)  # retry: original result only
        ts = fmt_dt(now())
        rec = {"application_id": app_id, "loan_id": loan_id,
               "credential": credential, "source": source, "amount": amount,
               "status": "pending", "reason": None,
               "created_at": ts, "updated_at": ts, "finished_at": None,
               "behavior": behavior,
               "history": [{"at": ts, "event": "refund_accepted",
                             "credential": credential, "amount": amount}]}
        store.refunds[app_id] = rec
        store.log("refund_received", application_id=app_id, credential=credential,
                  amount=amount, behavior=behavior)
        if behavior == "success":
            _finish(rec, "succeeded")
            store.log("refund_succeeded", application_id=app_id, amount=amount)
        elif behavior == "fail":
            _finish(rec, "failed", reason="simulated_channel_failure")
            store.log("refund_failed", application_id=app_id)
        elif behavior == "late_success":
            # Money really moved and the final result is durably recorded...
            _finish(rec, "succeeded", reason="simulated_reply_lost")
            store.log("refund_succeeded_reply_dropped", application_id=app_id)
            drop_reply = True
        elif behavior == "silent":
            # Accepted, no terminal result and no reply.
            store.log("refund_pending_reply_dropped", application_id=app_id)
            drop_reply = True
        store.save()
        view = refund_view(rec)

    if drop_reply:
        # Hold past the desk's read timeout, then close without responding.
        time.sleep(DROP_DELAY)
        return DROP_REPLY
    return 201, view


def list_refunds(store, body, params):
    with store.lock:
        return 200, [refund_view(r) for r in
                     sorted(store.refunds.values(), key=lambda r: r["created_at"])]


def get_refund(store, body, params):
    rec = store.refunds.get(params["aid"])
    if rec is None:
        raise DomainError(404, f"unknown refund application {params['aid']!r}")
    return 200, refund_view(rec)


def set_behavior(store, body, params):
    behavior = _need(body, "behavior")
    if behavior not in BEHAVIORS:
        raise DomainError(400, f"behavior must be one of {list(BEHAVIORS)}")
    app_id = body.get("application_id")
    with store.lock:
        if app_id is None or app_id == "*":
            store.default_behavior = behavior
            target = "default"
        else:
            if not isinstance(app_id, str) or not app_id.strip():
                raise DomainError(400, "application_id must be a non-empty string")
            store.behaviors[app_id] = behavior
            target = app_id
        store.log("payment_behavior_set", target=target, behavior=behavior)
        store.save()
        return 200, {"default_behavior": store.default_behavior,
                     "behaviors": dict(store.behaviors)}


def get_behavior(store, body, params):
    return 200, {"default_behavior": store.default_behavior,
                 "behaviors": dict(store.behaviors)}


def resolve_refund(store, body, params):
    """Admin simulation: force the final outcome of a still-pending refund."""
    aid = params["aid"]
    status = _need(body, "status")
    if status not in TERMINAL_STATES:
        raise DomainError(400, "status must be 'succeeded' or 'failed'")
    with store.lock:
        rec = store.refunds.get(aid)
        if rec is None:
            raise DomainError(404, f"unknown refund application {aid!r}")
        if rec["status"] in TERMINAL_STATES:
            # A final result is immutable; the simulation only confirms it.
            return 200, refund_view(rec)
        reason = body.get("reason") or "admin_simulated_resolution"
        _finish(rec, status, reason=reason)
        store.log("refund_resolved", application_id=aid, status=status, reason=reason)
        store.save()
        return 200, refund_view(rec)


def reset(store, body, params):
    with store.lock:
        store.refunds.clear()
        store.behaviors.clear()
        store.default_behavior = "success"
        store.audit.clear()
        store.save()
    return 200, {"reset": True}


def audit(store, body, params):
    return 200, list(store.audit)


# --------------------------------------------------------------------- server
def build_router():
    r = Router()
    r.add("GET", "/health", health)
    r.add("POST", "/refunds", create_refund)
    r.add("GET", "/refunds", list_refunds)
    r.add("GET", "/refunds/:aid", get_refund)
    r.add("POST", "/admin/behavior", set_behavior)
    r.add("GET", "/admin/behavior", get_behavior)
    r.add("POST", "/admin/refunds/:aid/resolve", resolve_refund)
    r.add("POST", "/admin/reset", reset)
    r.add("GET", "/audit", audit)
    return r


ROUTER = build_router()


class PaymentServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, store_path, payment_id=None):
        self.store_path = store_path
        self.store = PaymentStore.load(store_path, payment_id)
        super().__init__(addr, PaymentHandler)

    def persist(self):
        self.store.save(self.store_path)


class PaymentHandler(BaseHTTPRequestHandler):
    server_version = "MockPayment/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method):
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            handler, params = ROUTER.match(method, path)
            body = json_body(self) if method == "POST" else {}
            result = handler(self.server.store, body, params)
            if result is DROP_REPLY:
                # Simulated lost reply: no response bytes, just close.
                self.close_connection = True
                return
            status, payload = result if isinstance(result, tuple) else (200, result)
            self.server.persist()
            self._send(status, payload)
        except DomainError as exc:
            self._send(exc.status, {"error": exc.message,
                                    "details": exc.details})
        except Exception as exc:  # noqa: BLE001 - report, never leak a stack
            traceback.print_exc(file=sys.stderr)
            try:
                self._send(500, {"error": "internal error", "detail": str(exc)})
            except OSError:
                pass

    def _send(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8") + b"\n"
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Local mock payment refund service")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9201)
    parser.add_argument("--state", default=os.path.join("data", "payment.json"))
    parser.add_argument("--payment-id", default=None,
                        help="required on first start; afterwards read from the state file")
    args = parser.parse_args(argv)
    srv = PaymentServer((args.host, args.port), os.path.abspath(args.state),
                        args.payment_id)
    print(f"mock payment {srv.store.payment_id} listening on "
          f"http://{args.host}:{args.port} (state: {os.path.abspath(args.state)})",
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

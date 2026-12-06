"""Standalone lending-counter service.

A lending counter keeps its own persisted view — roster snapshots received
from the desk, the authorizations it received, and the handover receipts it
issued — and can hand over a kit while disconnected from the desk.  Messages
from the desk may arrive duplicated, delayed or out of order:

* receiving an authorization is idempotent and never reopens a closed one;
* a cancellation for an unknown authorization leaves a tombstone, so a late
  authorization can never come alive again;
* a pickup hands out the whole kit atomically (all serials in one receipt,
  or nothing at all) and is idempotent — retrying returns the original
  receipt instead of issuing equipment twice;
* a first pickup is allowed only strictly before the deadline; a completed
  handover stays queryable afterwards.

Run:  python3 -m app.counter --counter-id counter-A --port 9101 \
          --state data/counter-A.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from .http import Router, json_body
from .store import _encode_default, _fsync_write, _walk_times
from .util import DomainError, fmt_dt, now, parse_dt


# --------------------------------------------------------------------- store
class CounterStore:
    def __init__(self, counter_id):
        self.counter_id = counter_id
        self.inventory_version = 0
        self.roster = {}             # serial -> {"type_id", "status"}
        self.authorizations = {}     # auth id -> record (may be a cancel tombstone)
        # Per-piece return intake: stable id -> record.  Kept locally so the
        # counter can register returns and inspection verdicts while offline;
        # the desk adjudicates them when a sync can reach it.
        self.intakes = {}
        self.intake_seq = 0
        self.audit = []

    def log(self, kind, **payload):
        self.audit.append({"at": fmt_dt(now()), "kind": kind, **payload})

    def next_intake_id(self):
        self.intake_seq += 1
        return f"intake-{self.counter_id}-{self.intake_seq:04d}"

    def to_dict(self):
        return {"counter_id": self.counter_id,
                "inventory_version": self.inventory_version,
                "roster": self.roster,
                "authorizations": self.authorizations,
                "intakes": self.intakes,
                "intake_seq": self.intake_seq,
                "audit": self.audit}

    def save(self, path):
        text = json.dumps(self.to_dict(), ensure_ascii=False, indent=2,
                          sort_keys=True, default=_encode_default) + "\n"
        _fsync_write(path, text)

    @classmethod
    def load(cls, path, counter_id=None):
        if not os.path.exists(path):
            return cls(counter_id or "counter-1")
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        file_id = raw.get("counter_id")
        if counter_id and file_id and counter_id != file_id:
            raise SystemExit(
                f"state file {path} belongs to counter {file_id!r}, not {counter_id!r}")
        store = cls(file_id or counter_id or "counter-1")
        store.inventory_version = int(raw.get("inventory_version") or 0)
        store.roster = raw.get("roster") or {}
        store.authorizations = raw.get("authorizations") or {}
        store.intakes = raw.get("intakes") or {}
        store.intake_seq = int(raw.get("intake_seq") or 0)
        store.audit = raw.get("audit") or []
        for auth in store.authorizations.values():
            _walk_times(auth, {"deadline"})
        return store


# ------------------------------------------------------------------ helpers
def _need(body, field):
    value = body.get(field)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise DomainError(400, f"missing required field {field!r}")
    return value


def _items_shape(raw):
    if not isinstance(raw, dict) or not raw:
        raise DomainError(400, "items must be a non-empty object of {type_id: count}")
    for tid, count in raw.items():
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            raise DomainError(400, f"items[{tid!r}] must be a positive integer")
    return dict(raw)


def _expire_if_due(store, auth):
    """Close an open authorization whose deadline is in the past (local clock)."""
    if auth["state"] == "open" and auth.get("deadline") and now() >= auth["deadline"]:
        auth["state"] = "closed"
        auth["close_reason"] = "expired"
        auth["closed_at"] = fmt_dt(now())
        store.log("authorization_expired", auth_id=auth["id"])


def _handed_out(store):
    """Map of serial -> receipt id still physically out on loan from here.

    The handover receipts are the baseline, but a returned intake only closes
    the handover it belongs to: once the same serial has been handed out again
    on a newer receipt, the older intake can no longer count it as returned.
    """
    handed = {}
    for auth in store.authorizations.values():
        if auth["state"] == "handed_over" and auth.get("receipt"):
            receipt_id = auth["receipt"].get("id")
            for serial in auth["receipt"].get("serials") or []:
                handed[serial] = receipt_id
    for intake in store.intakes.values():
        if intake.get("desk_status") in ("confirmed", "shelved") \
                and handed.get(intake["serial"]) == intake.get("receipt_id"):
            handed.pop(intake["serial"], None)
    return handed


def _piece_states(store):
    """Authoritative per-serial state at this counter.

    Combines the latest roster snapshot with locally registered return
    intakes and the desk's adjudication of them, so stock views and kit
    assembly agree before and after every sync.  Generation-safe: a piece
    handed out on a newer loan stays ``on_loan`` regardless of intakes left
    over from an older generation, and rejected (conflict) duplicate claims
    never drag a shelved piece back into quarantine.
    """
    handed = _handed_out(store)
    states = {}
    for serial, meta in store.roster.items():
        if serial in handed or meta.get("status") == "on_loan":
            states[serial] = "on_loan"
        else:
            states[serial] = "available"
    # Group the return claims per serial.  The newest non-conflicting record
    # describes the piece's current physical handling; conflicts are ignored
    # unless every claim for the serial was rejected (then it is quarantined).
    claims = {}
    for intake in store.intakes.values():
        claims.setdefault(intake["serial"], []).append(intake)
    for serial, intakes in claims.items():
        if serial in handed:
            states[serial] = "on_loan"  # out on a newer loan; old intakes moot
            continue
        viable = [r for r in intakes if r.get("desk_status") != "conflict"] or intakes
        winner = max(viable, key=lambda r: r.get("received_at") or "")
        desk = winner.get("desk_status")
        if winner.get("shelved_at") or desk == "shelved":
            states[serial] = "available"
        elif desk == "confirmed":
            verdict = (winner.get("inspections") or [{}])[-1].get("verdict")
            states[serial] = "available" if verdict == "pass" else "quarantine"
        elif desk == "conflict":
            states[serial] = "quarantine"
        else:
            # Pending desk adjudication: physically held but the piece still
            # belongs to its loan, so it is never counted as lendable stock.
            states[serial] = "held_pending"
    return states


def auth_view(auth):
    return {"id": auth["id"], "order_id": auth.get("order_id"),
            "member_id": auth.get("member_id"), "items": auth.get("items"),
            "deadline": fmt_dt(auth.get("deadline")),
            "state": auth["state"], "close_reason": auth.get("close_reason"),
            "closed_at": auth.get("closed_at"), "received_at": auth.get("received_at"),
            "cancel_requested_at": auth.get("cancel_requested_at"),
            "receipt": auth.get("receipt")}


# ------------------------------------------------------------------ handlers
def receive_authorization(store, body, params):
    aid = _need(body, "id")
    if body.get("counter_id") != store.counter_id:
        raise DomainError(409, f"authorization is addressed to counter "
                               f"{body.get('counter_id')!r}, this is {store.counter_id!r}")
    order_id = _need(body, "order_id")
    member_id = _need(body, "member_id")
    items = _items_shape(body.get("items"))
    deadline = parse_dt(_need(body, "deadline"), "deadline")
    version = body.get("inventory_version") or 0
    if not isinstance(version, int) or isinstance(version, bool) or version < 0:
        raise DomainError(400, "inventory_version must be a non-negative integer")
    roster = body.get("roster") or []
    if not isinstance(roster, list):
        raise DomainError(400, "roster must be a list")
    for entry in roster:
        if not isinstance(entry, dict) or not entry.get("serial") or not entry.get("type_id"):
            raise DomainError(400, "roster entries must name serial and type_id")
    existing = store.authorizations.get(aid)
    if existing is not None and existing.get("order_id") is not None:
        same = (existing["order_id"] == order_id and existing["member_id"] == member_id
                and existing["items"] == items
                and fmt_dt(existing["deadline"]) == fmt_dt(deadline))
        if not same:
            raise DomainError(409, "conflicting payload for an existing authorization")
        _expire_if_due(store, existing)
        return 200, auth_view(existing)  # duplicate delivery: no state change
    if version > store.inventory_version:
        store.roster = {str(e["serial"]): {"type_id": e["type_id"],
                                           "status": e.get("status") or "available"}
                        for e in roster}
        store.inventory_version = version
        store.log("inventory_updated", inventory_version=version)
    if existing is None:
        store.authorizations[aid] = {
            "id": aid, "order_id": order_id, "member_id": member_id, "items": items,
            "deadline": deadline, "received_at": fmt_dt(now()),
            "state": "open", "close_reason": None, "closed_at": None,
            "cancel_requested_at": None, "receipt": None,
        }
        store.log("authorization_received", auth_id=aid, order_id=order_id)
        return 201, auth_view(store.authorizations[aid])
    # A cancellation arrived before the authorization itself: record the
    # details for the audit trail but keep the authorization closed.
    existing.update({"order_id": order_id, "member_id": member_id, "items": items,
                     "deadline": deadline, "received_at": fmt_dt(now())})
    store.log("late_authorization_recorded", auth_id=aid, order_id=order_id)
    return 200, auth_view(existing)


def cancel_authorization(store, body, params):
    aid = params["aid"]
    if body.get("counter_id") is not None and body["counter_id"] != store.counter_id:
        raise DomainError(409, "cancel is addressed to a different counter")
    auth = store.authorizations.get(aid)
    if auth is None:
        # Cancel arrived before the authorization itself: leave a tombstone
        # so the late authorization can never come alive.
        auth = {"id": aid, "order_id": None, "member_id": None, "items": None,
                "deadline": None, "received_at": None,
                "state": "closed", "close_reason": "cancelled",
                "closed_at": fmt_dt(now()),
                "cancel_requested_at": body.get("requested_at"), "receipt": None}
        store.authorizations[aid] = auth
        store.log("authorization_cancelled_before_delivery", auth_id=aid)
        return 200, auth_view(auth)
    _expire_if_due(store, auth)
    if auth["state"] == "open":
        auth["state"] = "closed"
        auth["close_reason"] = "cancelled"
        auth["closed_at"] = fmt_dt(now())
        auth["cancel_requested_at"] = body.get("requested_at")
        store.log("authorization_cancelled", auth_id=aid)
    # Already handed over or already closed: the first confirmation stands.
    return 200, auth_view(auth)


def pickup(store, body, params):
    aid = params["aid"]
    auth = store.authorizations.get(aid)
    if auth is None:
        raise DomainError(404, f"unknown authorization {aid!r}")
    member_id = _need(body, "member_id")
    at = parse_dt(body.get("at") or fmt_dt(now()), "at")
    if auth.get("member_id") is not None and auth["member_id"] != member_id:
        raise DomainError(409, "the collector does not match this authorization")
    if auth["state"] == "handed_over":
        return 200, auth["receipt"]  # retry: the original result, nothing re-issued
    if auth["state"] == "closed":
        raise DomainError(409, f"authorization is closed ({auth['close_reason']})")
    if at >= auth["deadline"]:
        _expire_if_due(store, auth)
        raise DomainError(409, "the pickup deadline has passed; a first pickup must "
                               "happen strictly before the deadline")
    # Assemble the whole kit or nothing at all.  A piece is only lendable
    # when the authoritative state says it is shelf stock here.
    states = _piece_states(store)
    allocation = {}
    for tid, count in auth["items"].items():
        pool = sorted(s for s, meta in store.roster.items()
                      if meta.get("type_id") == tid and states.get(s) == "available")
        if len(pool) < count:
            raise DomainError(409, "the counter cannot assemble the whole kit; "
                                   "nothing was handed out",
                              details=[{"type_id": tid, "requested": count,
                                        "available": len(pool)}])
        allocation[tid] = pool[:count]
    flat = sorted(serial for group in allocation.values() for serial in group)
    receipt = {"id": f"rcpt-{aid}", "authorization_id": aid,
               "order_id": auth["order_id"], "counter_id": store.counter_id,
               "member_id": member_id, "serials": flat,
               "serials_by_type": allocation, "handed_over_at": fmt_dt(at)}
    auth["state"] = "handed_over"
    auth["receipt"] = receipt
    store.log("kit_handed_over", auth_id=aid, order_id=auth["order_id"], serials=flat)
    return 201, receipt


def list_authorizations(store, body, params):
    for auth in store.authorizations.values():
        _expire_if_due(store, auth)
    return 200, [auth_view(a) for a in
                 sorted(store.authorizations.values(), key=lambda a: a["id"])]


def get_authorization(store, body, params):
    auth = store.authorizations.get(params["aid"])
    if auth is None:
        raise DomainError(404, "unknown authorization")
    _expire_if_due(store, auth)
    return 200, auth_view(auth)


def stock(store, body, params):
    """Lendability view used for kit assembly.

    ``shelf`` only contains pieces the desk currently considers lendable at
    this counter; pieces held for returns (quarantine, awaiting inspection or
    shelving) are excluded and detailed under ``/return-stock``.
    """
    states = _piece_states(store)
    by_type = {}
    for serial, meta in store.roster.items():
        slot = by_type.setdefault(meta.get("type_id"),
                                  {"registered": [], "handed_out": [],
                                   "shelf": [], "quarantine": [],
                                   "held_pending": []})
        slot["registered"].append(serial)
        state = states.get(serial)
        if state == "available":
            slot["shelf"].append(serial)
        elif state == "quarantine":
            slot["quarantine"].append(serial)
        elif state == "held_pending":
            slot["held_pending"].append(serial)
        else:
            slot["handed_out"].append(serial)
    for slot in by_type.values():
        for key in slot:
            slot[key] = sorted(slot[key])
    return 200, {"counter_id": store.counter_id,
                 "inventory_version": store.inventory_version,
                 "types": by_type}


# --------------------------------------------------------------- item returns
def intake_view(intake):
    """Counter-local view of one piece's return intake."""
    inspections = intake.get("inspections") or []
    latest = inspections[-1] if inspections else None
    verdict = latest["verdict"] if latest else None
    # Physical location at this counter.  Before the desk confirms the claim
    # the piece is held in the intake area (not the lendable shelf); a failed
    # piece waits in quarantine; a passed but not-yet-shelved piece is on the
    # re-shelving cart until the roster marks it shelf stock again.
    if intake.get("desk_status") in (None, "pending"):
        physical = "held_pending"
    elif verdict != "pass":
        physical = "quarantine"
    else:
        physical = "awaiting_shelving"
    return {"id": intake["id"], "counter_id": intake["counter_id"],
            "receipt_id": intake["receipt_id"], "serial": intake["serial"],
            "member_id": intake.get("member_id"),
            "received_at": intake.get("received_at"),
            "inspections": list(inspections),
            "latest_verdict": verdict, "physical_state": physical,
            "desk_status": intake.get("desk_status"),
            "desk_reason": intake.get("desk_reason"),
            "confirmed_at": intake.get("confirmed_at"),
            "shelved_at": intake.get("shelved_at")}


def _same_intake_payload(intake, body, serial):
    return (intake["receipt_id"] == body.get("receipt_id")
            and intake["serial"] == serial
            and intake.get("member_id") == body.get("member_id"))


def register_intake(store, body, params):
    """Register one returned piece against the original loan receipt id.

    Works fully offline; the desk verifies the claim at the next sync.  The
    intake has a stable id: a redelivery of the same id keeps the original
    record (and its inspection results), while reusing an id for a different
    piece is a conflict and is refused.
    """
    receipt_id = _need(body, "receipt_id")
    serial = _need(body, "serial")
    member_id = body.get("member_id")
    iid = body.get("id")
    if iid is not None and not isinstance(iid, str):
        raise DomainError(400, "id must be a string when provided")
    if iid and iid in store.intakes:
        existing = store.intakes[iid]
        if not _same_intake_payload(existing, body, serial):
            raise DomainError(409, "intake id is already used by a different "
                                   "return record; the original record stands")
        return 200, intake_view(existing)  # duplicate delivery: original result
    # A different stable id for the same (receipt, serial) is a second claim
    # on the same piece: keep both, but mark the local duplicate so the desk's
    # adjudication cannot release stock twice.
    duplicate_of = next((other["id"] for other in store.intakes.values()
                         if other["receipt_id"] == receipt_id
                         and other["serial"] == serial), None)
    if iid is None:
        iid = store.next_intake_id()
        while iid in store.intakes:
            iid = store.next_intake_id()
    intake = {"id": iid, "counter_id": store.counter_id,
              "receipt_id": receipt_id, "serial": serial,
              "member_id": member_id, "received_at": fmt_dt(now()),
              "inspections": [], "duplicate_of": duplicate_of,
              "desk_status": "pending", "desk_reason": None,
              "confirmed_at": None, "shelved_at": None}
    store.intakes[iid] = intake
    store.log("return_intake_registered", intake_id=iid, receipt_id=receipt_id,
              serial=serial, duplicate_of=duplicate_of)
    return 201, intake_view(intake)


def list_intakes(store, body, params):
    return 200, [intake_view(r) for r in
                 sorted(store.intakes.values(), key=lambda r: r["received_at"] or "")]


def get_intake(store, body, params):
    intake = store.intakes.get(params["iid"])
    if intake is None:
        raise DomainError(404, "unknown intake record")
    return 200, intake_view(intake)


def inspect_intake(store, body, params):
    """Record an inspection verdict.  A failed piece stays in quarantine and
    can be re-inspected any number of times until it passes.

    Inspection events have stable ids too, so a redelivered verdict keeps the
    original event list instead of appending a duplicate.
    """
    intake = store.intakes.get(params["iid"])
    if intake is None:
        raise DomainError(404, "unknown intake record")
    if intake.get("desk_status") == "conflict":
        raise DomainError(409, "this intake is in conflict at the reception; "
                               "inspection cannot release it")
    if intake.get("shelved_at"):
        raise DomainError(409, "the return has already been shelved and closed; "
                               "re-inspection is not accepted")
    verdict = _need(body, "verdict")
    if verdict not in ("pass", "fail"):
        raise DomainError(400, "verdict must be 'pass' or 'fail'")
    note = body.get("note")
    at = body.get("at") or fmt_dt(now())
    parse_dt(at, "at")  # validate the shape before persisting
    eid = body.get("id")
    if eid is not None and not isinstance(eid, str):
        raise DomainError(400, "id must be a string when provided")
    for event in intake["inspections"]:
        if eid is not None and event.get("id") == eid:
            if event["verdict"] != verdict:
                raise DomainError(409, "inspection id is already used with a "
                                       "different verdict; the original result stands")
            return 200, intake_view(intake)  # redelivery: original result
    if eid is None:
        eid = f"insp-{intake['id']}-{len(intake['inspections']) + 1:02d}"
        while any(e.get("id") == eid for e in intake["inspections"]):
            eid = f"insp-{intake['id']}-{len(intake['inspections']) + 2:02d}"
    intake["inspections"].append({"id": eid, "verdict": verdict, "note": note,
                                  "at": at})
    store.log("return_inspected", intake_id=intake["id"], verdict=verdict,
              serial=intake["serial"])
    return 201, intake_view(intake)


def apply_desk_status(store, body, params):
    """Reception pushes its adjudication of an intake back to the counter."""
    iid = _need(body, "intake_id")
    intake = store.intakes.get(iid)
    if intake is None:
        raise DomainError(404, "unknown intake record")
    status = _need(body, "status")
    if status not in ("pending", "confirmed", "conflict", "shelved"):
        raise DomainError(400, "unknown desk status")
    # Monotonic: a later redelivery never reopens a finished return.
    if intake.get("shelved_at") and status != "shelved":
        return 200, intake_view(intake)
    intake["desk_status"] = status
    intake["desk_reason"] = body.get("reason")
    if status in ("confirmed", "shelved"):
        intake["confirmed_at"] = body.get("confirmed_at") or intake.get("confirmed_at")
    if status == "shelved":
        intake["shelved_at"] = body.get("shelved_at") or intake.get("shelved_at") or fmt_dt(now())
    store.log("return_desk_status", intake_id=iid, status=status,
              reason=body.get("reason"))
    return 200, intake_view(intake)


def push_inventory(store, body, params):
    """Reception pushes the authoritative roster snapshot for this counter.

    Applied monotonically by ``inventory_version`` (same rules as the roster
    embedded in an authorization); older or equal snapshots never overwrite
    newer state.
    """
    version = body.get("inventory_version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 0:
        raise DomainError(400, "inventory_version must be a non-negative integer")
    roster = body.get("roster")
    if not isinstance(roster, list):
        raise DomainError(400, "roster must be a list")
    for entry in roster:
        if not isinstance(entry, dict) or not entry.get("serial") or not entry.get("type_id"):
            raise DomainError(400, "roster entries must name serial and type_id")
    if version <= store.inventory_version:
        return 200, {"counter_id": store.counter_id,
                     "inventory_version": store.inventory_version, "applied": False}
    store.roster = {str(e["serial"]): {"type_id": e["type_id"],
                                       "status": e.get("status") or "available"}
                    for e in roster}
    store.inventory_version = version
    store.log("inventory_updated", inventory_version=version)
    return 200, {"counter_id": store.counter_id,
                 "inventory_version": version, "applied": True}


def return_stock(store, body, params):
    """Physical return-side view at this counter.

    ``shelf`` stays the lendable view used by kit assembly; the extra buckets
    describe pieces physically held here through the return flow, including
    while the desk has not adjudicated them yet.
    """
    states = _piece_states(store)
    by_type = {}

    def slot(tid):
        return by_type.setdefault(tid, {"registered": [], "shelf": [], "handed_out": [],
                                        "quarantine": [], "held_pending": [],
                                        "awaiting_inspection": [],
                                        "awaiting_shelving": [], "confirmed_returns": []})

    for serial, meta in store.roster.items():
        s = slot(meta.get("type_id"))
        s["registered"].append(serial)
        if states.get(serial) == "available":
            s["shelf"].append(serial)
        elif states.get(serial) == "quarantine":
            s["quarantine"].append(serial)
        elif states.get(serial) == "held_pending":
            s["held_pending"].append(serial)
        else:
            s["handed_out"].append(serial)
    for intake in store.intakes.values():
        if intake.get("shelved_at") or intake.get("desk_status") == "shelved":
            continue  # back on the shelf; already represented in the roster
        meta = store.roster.get(intake["serial"])
        tid = (meta or {}).get("type_id") or "unknown"
        s = slot(tid)
        if intake.get("desk_status") == "conflict":
            s["quarantine"].append(intake["serial"])
            continue
        s["confirmed_returns"].append(intake["serial"])
        verdict = (intake.get("inspections") or [{}])[-1].get("verdict")
        if verdict is None:
            s["awaiting_inspection"].append(intake["serial"])
        elif verdict == "fail":
            s["quarantine"].append(intake["serial"])
        else:
            s["awaiting_shelving"].append(intake["serial"])
    for s in by_type.values():
        for key in s:
            s[key] = sorted(set(s[key]))
    return 200, {"counter_id": store.counter_id,
                 "inventory_version": store.inventory_version,
                 "types": by_type}


# --------------------------------------------------------------------- server
def build_router():
    r = Router()
    r.add("GET", "/health", lambda s, b, q: {"ok": True, "counter_id": s.counter_id})
    r.add("POST", "/authorizations", receive_authorization)
    r.add("GET", "/authorizations", list_authorizations)
    r.add("GET", "/authorizations/:aid", get_authorization)
    r.add("POST", "/authorizations/:aid/cancel", cancel_authorization)
    r.add("POST", "/authorizations/:aid/pickup", pickup)
    r.add("GET", "/stock", stock)
    # Per-piece return turnover
    r.add("POST", "/returns", register_intake)
    r.add("GET", "/returns", list_intakes)
    r.add("GET", "/returns/:iid", get_intake)
    r.add("POST", "/returns/:iid/inspection", inspect_intake)
    r.add("POST", "/returns/:iid/desk-status", apply_desk_status)
    r.add("POST", "/inventory", push_inventory)
    r.add("GET", "/return-stock", return_stock)
    r.add("GET", "/audit", lambda s, b, q: s.audit)
    return r


ROUTER = build_router()


class CounterServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, store_path, counter_id=None):
        self.store_path = store_path
        self.store = CounterStore.load(store_path, counter_id)
        super().__init__(addr, CounterHandler)

    def persist(self):
        self.store.save(self.store_path)


class CounterHandler(BaseHTTPRequestHandler):
    server_version = "LendingCounter/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep the console quiet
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
            status, payload = result if isinstance(result, tuple) else (200, result)
            self.server.persist()
            self._send(status, payload)
        except DomainError as exc:
            self._send(exc.status, {"error": exc.message, "details": exc.details})
        except Exception as exc:  # noqa: BLE001 - report, never leak a stack
            traceback.print_exc(file=sys.stderr)
            self._send(500, {"error": "internal error", "detail": str(exc)})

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
    parser = argparse.ArgumentParser(description="Lending-counter service")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9101)
    parser.add_argument("--state", default=os.path.join("data", "counter.json"))
    parser.add_argument("--counter-id", default=None,
                        help="required on first start; afterwards read from the state file")
    args = parser.parse_args(argv)
    srv = CounterServer((args.host, args.port), os.path.abspath(args.state),
                        args.counter_id)
    print(f"lending counter {srv.store.counter_id} listening on "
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

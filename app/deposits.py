"""Deposit settlement for equipment loan orders — reception-desk side.

A deposit is recorded **once**, before the loan's first authorization, by a
clerk: per equipment type on the loan the clerk fixes the maximum deduction
per piece (in integer cents), and confirms a group of actual payment records
(each with a payment credential, the original payment source and the amount
received).  The sum of received amounts must equal the sum of
``cap_per_item * count`` over the loan's types, and a payment credential can
be booked only once system-wide.  After confirmation the caps and the payment
sources/amounts are fixed.

Money model
-----------
The deposit total is exactly the aggregate of the per-piece maximum caps.

* Before pickup (or after a terminated never-issued loan) the whole amount is
  held: pre-pickup no refund is possible; termination opens the full balance.
* After handover the deposit is split into one line per serial on the actual
  handover receipt.  Only the desk-confirmed winning intake for that
  (receipt, serial) may move a line:

  - no confirmed return / no inspection yet        -> keep the full cap;
  - the *first* inspection passed                    -> release the whole cap;
  - the *first* inspection failed                    -> ``awaiting_ruling``;
    the clerk then makes exactly one final ruling
    ``0 <= deduction <= cap``; the rest is refundable.  A later re-inspection
    pass and shelving never overturns the ruling.

Refunds
-------
A refund names the original payment credential, an amount and a stable
application id.  Two ceilings are enforced at creation (atomically, under the
server's write lock):

1. per credential: paid minus succeeded refunds minus not-yet-final refunds;
2. per order: total minus unreleased piece retention minus final deductions
   minus all refunds whose outcome is not confirmed failed.

A refund application is an idempotency key: the same id with the same payload
returns the original record; the same id with a different refund is a 409.
The desk calls the standalone mock payment service; transport timeout or a
``pending`` answer leaves the desk refund in ``unknown`` and **keeps occupying
quota**.  Only a confirmed ``failed`` result releases the occupied quota;
``succeeded`` stays consumed.  ``POST /refunds/:app_id/query`` and
``POST /deposits/refunds/sync`` re-query the payment service so late replies
and both-side restarts converge without double refunds.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from . import returns
from .util import DomainError, fmt_dt, now

# The mock payment service may simulate a lost reply by outlasting this wait.
PAY_TIMEOUT = 1.2


# ------------------------------------------------------------------ helpers
def _loan(store, lid):
    loan = store.loans.get(lid)
    if loan is None:
        raise DomainError(404, f"unknown loan order {lid!r}")
    return loan


def _deposit_for_loan(store, loan):
    did = loan.get("deposit_id")
    deposit = store.deposits.get(did) if did else None
    if deposit is None:
        deposit = next((d for d in store.deposits.values()
                        if d["loan_id"] == loan["id"]), None)
    return deposit


def _deposit_or_404(store, lid):
    loan = _loan(store, lid)
    deposit = _deposit_for_loan(store, loan)
    if deposit is None:
        raise DomainError(404, f"loan order {lid!r} has no confirmed deposit")
    return loan, deposit


def _text(value, field, where="body"):
    if not isinstance(value, str) or not value.strip():
        raise DomainError(400, f"missing or invalid string field {field!r} in {where}")
    return value


def _cents(value, field, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, int):
        raise DomainError(400, f"{field} must be an integer amount in cents")
    if positive and value <= 0:
        raise DomainError(400, f"{field} must be a positive integer of cents")
    if value < 0:
        raise DomainError(400, f"{field} must not be negative")
    return value


def _save_now(store):
    path = getattr(store, "path", None)
    if path:
        store.save(path)


def _payment_request(service, method, path, payload=None):
    url = service["base_url"] + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=PAY_TIMEOUT) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8"))
        except Exception:
            detail = {}
        raise DomainError(502, "the payment service responded with an error",
                          details=[{"status": exc.code, "body": detail}])
    except (urllib.error.URLError, OSError) as exc:
        raise DomainError(503, f"the payment service is unreachable or timed out "
                               f"({exc})")


# ------------------------------------------------------- payment service registry
def payment_service_view(svc):
    return {"id": svc["id"], "name": svc["name"], "base_url": svc["base_url"],
            "enabled": svc["enabled"], "created_at": svc["created_at"]}


def register_payment_service(store, body, params):
    name = _text(body.get("name") or "本地模拟支付", "name")
    base_url = _text(body.get("base_url"), "base_url").rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        raise DomainError(400, "base_url must be an http(s) URL")
    pid = body.get("id") or store.next_id("pay")
    if pid in store.payment_services:
        raise DomainError(409, f"payment service {pid!r} already registered")
    svc = {"id": pid, "name": name, "base_url": base_url,
           "enabled": False, "created_at": fmt_dt(now())}
    store.payment_services[pid] = svc
    store.log("payment_service_registered", payment_id=pid, base_url=base_url)
    return 201, payment_service_view(svc)


def list_payment_services(store, body, params):
    return 200, [payment_service_view(s) for s in
                 sorted(store.payment_services.values(), key=lambda s: s["created_at"])]


def enable_payment_service(store, body, params):
    svc = store.payment_services.get(params["pid"])
    if svc is None:
        raise DomainError(404, f"unknown payment service {params['pid']!r}")
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise DomainError(400, "enabled must be a boolean")
    if enabled:
        # One active payment channel at a time; refunds always go to it.
        for other in store.payment_services.values():
            other["enabled"] = False
    svc["enabled"] = enabled
    store.log("payment_service_enabled", payment_id=svc["id"], enabled=enabled)
    return 200, payment_service_view(svc)


def _active_payment_service(store, *, required=True):
    active = [s for s in store.payment_services.values() if s.get("enabled")]
    if not active:
        if required:
            raise DomainError(409, "no enabled payment service; register and enable "
                                   "the local mock payment service first")
        return None
    return sorted(active, key=lambda s: s["created_at"])[-1]


# ------------------------------------------------------------- deposit confirmation
def create_deposit(store, body, params):
    """Confirm the one and only deposit for a loan, before its first auth."""
    loan = _loan(store, params["lid"])
    if _deposit_for_loan(store, loan) is not None:
        raise DomainError(409, "this loan already has a confirmed deposit; the "
                               "confirmed caps and payment sources are fixed and "
                               "cannot be changed")
    if loan.get("rounds"):
        raise DomainError(409, "a deposit can only be entered before the loan's "
                               "first authorization round")

    raw_caps = body.get("caps")
    if not isinstance(raw_caps, dict) or not raw_caps:
        raise DomainError(400, "caps must be a non-empty object of {type_id: cap_cents}")
    caps = {}
    for tid, cap in raw_caps.items():
        if tid not in loan["items"]:
            raise DomainError(400, f"cap type {tid!r} is not among the loan's "
                                   f"equipment types")
        caps[tid] = _cents(cap, f"caps[{tid}]")
    missing = sorted(set(loan["items"]) - set(caps))
    if missing:
        raise DomainError(400, "caps must give a per-piece maximum for every type "
                               "on the loan", details=[{"missing_types": missing}])

    raw_payments = body.get("payments")
    if not isinstance(raw_payments, list) or not raw_payments:
        raise DomainError(400, "payments must be a non-empty list of payment records")
    already_booked = {p["credential"]
                      for d in store.deposits.values() for p in d["payments"]}
    payments, seen = [], set()
    received_total = 0
    for index, raw in enumerate(raw_payments):
        if not isinstance(raw, dict):
            raise DomainError(400, f"payments[{index}] must be an object")
        credential = _text(raw.get("credential"), "credential",
                           where=f"payments[{index}]")
        source = _text(raw.get("source"), "source", where=f"payments[{index}]")
        amount = _cents(raw.get("amount"), f"payments[{index}].amount", positive=True)
        if credential in seen:
            raise DomainError(409, f"payment credential {credential!r} appears "
                                   "more than once in this confirmation")
        if credential in already_booked:
            raise DomainError(409, f"payment credential {credential!r} has already "
                                   "been booked on another deposit")
        seen.add(credential)
        already_booked.add(credential)
        payments.append({"credential": credential, "source": source,
                         "amount": amount, "booked_at": fmt_dt(now())})
        received_total += amount

    cap_total = sum(caps[tid] * count for tid, count in loan["items"].items())
    if received_total != cap_total:
        raise DomainError(409, "the sum of received payments must equal the sum "
                                "of per-item caps (cap * count)",
                          details=[{"received_total": received_total,
                                    "cap_total": cap_total,
                                    "difference": received_total - cap_total}])

    did = body.get("id") or store.next_id("dep")
    if not isinstance(did, str) or not did:
        raise DomainError(400, "deposit id must be a non-empty string")
    if did in store.deposits:
        raise DomainError(409, f"deposit {did!r} already exists")
    ts = fmt_dt(now())
    deposit = {"id": did, "loan_id": loan["id"], "status": "confirmed",
               "caps": caps, "payments": payments, "total": received_total,
               "receipt_id": None, "pieces": {}, "refund_apps": [],
               "terminated": None, "created_at": ts, "confirmed_at": ts}
    store.deposits[did] = deposit
    loan["deposit_id"] = did
    store.log("deposit_confirmed", order_id=loan["id"], deposit_id=did,
              total=received_total, payment_count=len(payments),
              caps=dict(caps))
    return 201, deposit_view(store, deposit)


# ---------------------------------------------------------------- termination
def terminate_deposit(store, body, params):
    """Terminate a never-issued deposit loan and open its full refund balance."""
    loan, deposit = _deposit_or_404(store, params["lid"])
    if deposit["status"] == "terminated":
        return 200, deposit_view(store, deposit)
    if returns.handover_receipt(loan) is not None:
        raise DomainError(409, "the loan has already been handed over; settle its "
                               "deposit piece by piece instead of terminating it")
    unsettled = [r["id"] for r in loan["rounds"] if r.get("settled") is None]
    if unsettled:
        raise DomainError(409, "an authorization is still pending verification; "
                               "cancel it and run sync until the counter confirms "
                               "it never handed anything over",
                          details=[{"unsettled_rounds": unsettled}])
    reason = body.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise DomainError(400, "reason must be a string")
    ts = fmt_dt(now())
    deposit["status"] = "terminated"
    deposit["terminated"] = {"at": ts, "reason": reason}
    loan["terminated"] = {"at": ts, "reason": reason}
    store.log("deposit_loan_terminated", order_id=loan["id"],
              deposit_id=deposit["id"], reason=reason)
    return 200, deposit_view(store, deposit)


# ------------------------------------------------------- per-piece settlement
def _winner_intake(store, loan, receipt, serial):
    """The desk-confirmed intake that owns this (receipt, serial) winner slot."""
    candidates = [r for r in store.intakes.values()
                  if r.get("receipt_id") == receipt["id"]
                  and r.get("serial") == serial
                  and r.get("loan_id") == loan["id"]
                  and r["status"] in ("confirmed", "shelved")]
    if not candidates:
        return None
    return sorted(candidates, key=lambda r: (r.get("confirmed_at") or "", r["id"]))[-1]


def _bind_pieces(store, deposit, loan):
    """Materialize one settlement line per serial on the handover receipt."""
    receipt = returns.handover_receipt(loan)
    if receipt is None:
        return None
    if deposit.get("receipt_id") == receipt["id"] and deposit["pieces"]:
        return receipt
    pieces = {}
    for serial in receipt.get("serials") or []:
        item = store.equipment_items.get(serial)
        tid = item["type_id"] if item is not None else None
        cap = deposit["caps"].get(tid, 0) if tid is not None else 0
        pieces[serial] = {"serial": serial, "type_id": tid, "cap": cap,
                           "state": "outstanding", "deduction": None,
                           "intake_id": None, "first_verdict": None,
                           "ruling": None, "bound_at": fmt_dt(now())}
    deposit["receipt_id"] = receipt["id"]
    deposit["pieces"] = pieces
    store.log("deposit_pieces_bound", order_id=loan["id"],
              deposit_id=deposit["id"], receipt_id=receipt["id"],
              serials=sorted(pieces))
    return receipt


def refresh_deposit(store, deposit):
    """Apply deterministic, non-reversible piece transitions.

    The clerk's final ruling is never overwritten; first-pass release happens
    once from the *first* inspection event.  Safe to run after every sync and
    before every deposit operation.
    """
    loan = store.loans.get(deposit["loan_id"])
    if loan is None:
        return deposit
    receipt = _bind_pieces(store, deposit, loan)
    if receipt is None:
        return deposit
    for piece in deposit["pieces"].values():
        intake = _winner_intake(store, loan, receipt, piece["serial"])
        if intake is None:
            if piece["state"] not in ("ruled", "released", "awaiting_ruling",
                                      "awaiting_result"):
                piece["state"] = "outstanding"
            continue
        piece["intake_id"] = intake["id"]
        inspections = intake.get("inspections") or []
        first_verdict = inspections[0]["verdict"] if inspections else None
        piece["first_verdict"] = first_verdict
        if piece["state"] == "ruled":
            continue  # the one final adjudication stands forever
        if first_verdict == "pass":
            piece["state"] = "released"
            piece["deduction"] = 0
        elif first_verdict == "fail":
            piece["state"] = "awaiting_ruling"
        else:
            piece["state"] = "awaiting_result"
    return deposit


def refresh_all(store):
    for deposit in store.deposits.values():
        refresh_deposit(store, deposit)


def rule_piece(store, body, params):
    """The clerk's one and only final deduction ruling for a failed first check."""
    loan, deposit = _deposit_or_404(store, params["lid"])
    refresh_deposit(store, deposit)
    serial = params["serial"]
    piece = deposit["pieces"].get(serial)
    if piece is None:
        raise DomainError(404, f"serial {serial!r} is not on this loan's handover "
                               f"receipt; pieces are settled only after pickup")
    if piece["state"] == "ruled":
        raise DomainError(409, "a final ruling has already been recorded for this "
                               "piece; the determined amount can no longer change")
    if piece["state"] == "released":
        raise DomainError(409, "the first inspection passed; the whole piece "
                               "retention was released automatically and no "
                               "ruling applies")
    if piece["state"] != "awaiting_ruling":
        raise DomainError(409, "a final ruling is only allowed after the first "
                               f"inspection verdict is fail (current state: "
                               f"{piece['state']!r})")
    deduction = _cents(body.get("deduction"), "deduction")
    if deduction > piece["cap"]:
        raise DomainError(400, "deduction must not exceed the per-piece cap",
                          details=[{"deduction": deduction, "cap": piece["cap"],
                                    "refundable_after_ruling": piece["cap"] - deduction}])
    reason = body.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise DomainError(400, "reason must be a string")
    ruling = {"deduction": deduction, "reason": reason,
              "at": fmt_dt(now()), "by": body.get("by") or "reception"}
    piece["state"] = "ruled"
    piece["deduction"] = deduction
    piece["ruling"] = ruling
    store.log("deposit_piece_ruled", order_id=loan["id"], deposit_id=deposit["id"],
              serial=serial, deduction=deduction, reason=reason)
    return 200, deposit_view(store, deposit)


# ---------------------------------------------------------------- accounting
def _piece_retention(piece):
    if piece["state"] == "ruled":
        return piece["ruling"]["deduction"]
    if piece["state"] == "released":
        return 0
    return piece["cap"]  # outstanding / awaiting_result / awaiting_ruling


def accounting(store, deposit):
    """All money buckets in integer cents.

    ``unreleased_retention`` holds full caps of pieces not yet finally settled
    (including a first-fail piece waiting for the clerk's ruling).
    ``final_deductions`` holds the clerk's fixed compensation on ruled pieces.
    Refunds with status ``unknown``/``requested`` keep occupying quota exactly
    like succeeded ones; only ``failed`` is released.
    """
    refunds = [store.refunds[app] for app in deposit.get("refund_apps", [])
               if app in store.refunds]
    cred_rows = {p["credential"]: {"credential": p["credential"],
                                  "source": p["source"], "paid": p["amount"],
                                  "refunded": 0, "occupied": 0, "failed": 0,
                                  "available": p["amount"]}
                 for p in deposit["payments"]}
    refunded_total = pending_total = failed_total = 0
    for r in refunds:
        row = cred_rows.get(r["credential"])
        if r["status"] == "succeeded":
            refunded_total += r["amount"]
            if row:
                row["refunded"] += r["amount"]
        elif r["status"] == "failed":
            failed_total += r["amount"]
            if row:
                row["failed"] += r["amount"]
        else:  # requested / unknown: outcome not finally known
            pending_total += r["amount"]
            if row:
                row["occupied"] += r["amount"]
    for row in cred_rows.values():
        row["available"] = row["paid"] - row["refunded"] - row["occupied"]

    if deposit["status"] == "terminated":
        unreleased = deductions = 0
    elif not deposit.get("receipt_id"):
        # Never picked up and not terminated: the full deposit stays held.
        unreleased, deductions = deposit["total"], 0
    else:
        unreleased = deductions = 0
        for piece in deposit["pieces"].values():
            if piece["state"] == "ruled":
                deductions += piece["ruling"]["deduction"]
            elif piece["state"] != "released":
                unreleased += piece["cap"]

    refund_used = refunded_total + pending_total
    available_total = deposit["total"] - unreleased - deductions - refund_used
    return {"unit": "cent", "total": deposit["total"],
            "unreleased_retention": unreleased,
            "final_deductions": deductions,
            "refunded_total": refunded_total,
            "pending_occupied": pending_total,
            "failed_total": failed_total,
            "refund_used": refund_used,
            "available_total": available_total,
            "payments": [cred_rows[c] for c in
                         [p["credential"] for p in deposit["payments"]]]}


# --------------------------------------------------------------------- views
def refund_view(r):
    return {"application_id": r["application_id"], "loan_id": r["loan_id"],
            "deposit_id": r["deposit_id"], "credential": r["credential"],
            "source": r.get("source"), "amount": r["amount"],
            "status": r["status"], "payment_status": r.get("payment_status"),
            "note": r.get("note"), "last_error": r.get("last_error"),
            "history": r.get("history") or [],
            "created_at": r["created_at"], "updated_at": r["updated_at"]}


def piece_view(store, piece):
    intake = store.intakes.get(piece.get("intake_id")) if piece.get("intake_id") else None
    basis = None
    if intake is not None:
        # Inspection event times may have been revived to datetimes by a state
        # reload; always present them as ISO strings in the JSON document.
        inspections = [{"id": ev.get("id"), "verdict": ev.get("verdict"),
                        "note": ev.get("note"), "at": fmt_dt(ev.get("at"))}
                       for ev in (intake.get("inspections") or [])]
        basis = {"intake_id": intake["id"], "counter_id": intake["counter_id"],
                 "desk_status": intake["status"], "conflict_reason": intake.get("reason"),
                 "inspections": inspections,
                 "confirmed_at": fmt_dt(intake.get("confirmed_at")),
                 "shelved_at": fmt_dt(intake.get("shelved_at"))}
    if piece["state"] == "ruled":
        refundable = piece["cap"] - piece["ruling"]["deduction"]
    elif piece["state"] == "released":
        refundable = piece["cap"]
    else:
        refundable = 0  # still fully retained pending result/ruling
    return {"serial": piece["serial"], "type_id": piece["type_id"],
            "cap": piece["cap"], "state": piece["state"],
            "retention": _piece_retention(piece),
            "deduction": piece.get("deduction"),
            "refundable_from_piece": refundable,
            "intake_id": piece.get("intake_id"),
            "first_verdict": piece.get("first_verdict"),
            "ruling": piece.get("ruling"),
            "basis": basis}


def deposit_view(store, deposit):
    loan = store.loans.get(deposit["loan_id"]) or {}
    acct = accounting(store, deposit)
    type_names = {t["id"]: t["name"] for t in store.equipment_types.values()}
    caps_view = []
    for tid, cap in deposit["caps"].items():
        count = loan.get("items", {}).get(tid, 0)
        caps_view.append({"type_id": tid, "name": type_names.get(tid, tid),
                          "count": count, "cap_per_item": cap,
                          "cap_total": cap * count})
    cred_by_id = {row["credential"]: row for row in acct["payments"]}
    payments_view = []
    for p in deposit["payments"]:
        row = cred_by_id[p["credential"]]
        payments_view.append({"credential": p["credential"], "source": p["source"],
                              "amount": p["amount"], "booked_at": p["booked_at"],
                              "refunded": row["refunded"],
                              "pending_or_unknown": row["occupied"],
                              "failed": row["failed"],
                              "available": row["available"]})
    pieces = [piece_view(store, p)
              for p in sorted(deposit["pieces"].values(), key=lambda x: x["serial"])]
    refunds = [refund_view(store.refunds[a])
               for a in deposit.get("refund_apps", []) if a in store.refunds]
    return {"deposit_id": deposit["id"], "loan_id": deposit["loan_id"],
            "status": deposit["status"], "currency": "CNY", "unit": "cent",
            "total_amount": deposit["total"], "caps": caps_view,
            "payments": payments_view, "pieces": pieces,
            "accounting": {k: v for k, v in acct.items() if k != "payments"},
            "refunds": refunds, "terminated": deposit.get("terminated"),
            "created_at": deposit["created_at"], "confirmed_at": deposit["confirmed_at"]}


def get_deposit(store, body, params):
    _, deposit = _deposit_or_404(store, params["lid"])
    refresh_deposit(store, deposit)
    return 200, deposit_view(store, deposit)


def list_deposits(store, body, params):
    refresh_all(store)
    return 200, [deposit_view(store, d)
                 for d in sorted(store.deposits.values(), key=lambda d: d["created_at"])]


def get_deposit_by_id(store, body, params):
    deposit = store.deposits.get(params["did"])
    if deposit is None:
        raise DomainError(404, f"unknown deposit {params['did']!r}")
    refresh_deposit(store, deposit)
    return 200, deposit_view(store, deposit)


def create_deposit_root(store, body, params):
    """Root-style alias: POST /deposits with {"loan_id": ..., ...}."""
    lid = _text(body.get("loan_id"), "loan_id")
    return create_deposit(store, body, {"lid": lid})


def list_loan_refunds(store, body, params):
    _, deposit = _deposit_or_404(store, params["lid"])
    return 200, [refund_view(store.refunds[a])
                 for a in deposit.get("refund_apps", []) if a in store.refunds]


def get_refund(store, body, params):
    r = store.refunds.get(params["app_id"])
    if r is None:
        raise DomainError(404, f"unknown refund application {params['app_id']!r}")
    return 200, refund_view(r)


# -------------------------------------------------------------------- refunds
def _apply_payment_result(r, view, event):
    pstatus = view.get("status")
    r["payment_status"] = pstatus
    ts = fmt_dt(now())
    if pstatus == "succeeded":
        r["status"] = "succeeded"
        r["last_error"] = None
        r["history"].append({"at": ts, "event": event, "payment_status": "succeeded",
                             "payment_ref": view.get("id") or r["application_id"]})
    elif pstatus == "failed":
        r["status"] = "failed"
        r["last_error"] = view.get("reason")
        r["history"].append({"at": ts, "event": event, "payment_status": "failed",
                             "reason": view.get("reason")})
    else:
        # Accepted but not finally settled: keep occupying the quota.
        if r["status"] == "requested":
            r["status"] = "unknown"
        r["history"].append({"at": ts, "event": event,
                             "payment_status": pstatus or "pending"})


def create_refund(store, body, params):
    loan, deposit = _deposit_or_404(store, params["lid"])
    refresh_deposit(store, deposit)
    app_id = _text(body.get("application_id"), "application_id")
    amount = _cents(body.get("amount"), "amount", positive=True)
    credential = _text(body.get("credential"), "credential")
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        raise DomainError(400, "note must be a string")
    payment = next((p for p in deposit["payments"]
                    if p["credential"] == credential), None)
    if payment is None:
        raise DomainError(400, f"credential {credential!r} is not one of this "
                               f"deposit's booked payment credentials",
                          details=[{"credentials": [p["credential"]
                                                     for p in deposit["payments"]]}])

    existing = store.refunds.get(app_id)
    if existing is not None:
        if (existing["loan_id"] != loan["id"]
                or existing["deposit_id"] != deposit["id"]
                or existing["credential"] != credential
                or existing["amount"] != amount):
            raise DomainError(409, "application_id is already used for a different "
                                   "refund; the same application number cannot be "
                                   "changed into another refund",
                              details=[{"application_id": app_id,
                                        "existing": refund_view(existing)}])
        return 200, {"idempotent": True, "refund": refund_view(existing)}

    acct = accounting(store, deposit)
    cred_row = next(row for row in acct["payments"]
                    if row["credential"] == credential)
    if cred_row["available"] < amount:
        raise DomainError(409, "refund exceeds this payment credential's "
                                "refundable balance (paid minus refunds and "
                                "undecided refunds)",
                          details=[{"credential": credential, "paid": cred_row["paid"],
                                    "refunded": cred_row["refunded"],
                                    "pending_or_unknown": cred_row["occupied"],
                                    "failed_released": cred_row["failed"],
                                    "available": cred_row["available"],
                                    "requested": amount}])
    if acct["available_total"] < amount:
        raise DomainError(409, "refund exceeds the loan deposit's overall "
                                "refundable balance after unreleased retention, "
                                "final deductions and all refunds",
                          details=[{"total": acct["total"],
                                    "unreleased_retention": acct["unreleased_retention"],
                                    "final_deductions": acct["final_deductions"],
                                    "refunded_total": acct["refunded_total"],
                                    "pending_occupied": acct["pending_occupied"],
                                    "refund_used": acct["refund_used"],
                                    "available_total": acct["available_total"],
                                    "requested": amount}])

    service = _active_payment_service(store)
    ts = fmt_dt(now())
    r = {"application_id": app_id, "loan_id": loan["id"],
         "deposit_id": deposit["id"], "credential": credential,
         "source": payment["source"], "amount": amount,
         "status": "requested", "payment_status": None, "note": note,
         "last_error": None,
         "history": [{"at": ts, "event": "created"}],
         "created_at": ts, "updated_at": ts}
    # Write the intent before contacting the payment channel: a crash here can
    # at worst cause an idempotent re-submission with the same application id.
    store.refunds[app_id] = r
    deposit["refund_apps"].append(app_id)
    store.log("deposit_refund_requested", order_id=loan["id"],
              application_id=app_id, credential=credential, amount=amount)
    _save_now(store)

    try:
        _, view = _payment_request(service, "POST", "/refunds",
                                   {"application_id": app_id,
                                    "loan_id": loan["id"],
                                    "credential": credential,
                                    "source": payment["source"],
                                    "amount": amount})
        _apply_payment_result(r, view, "payment_create")
    except DomainError as exc:
        r["status"] = "unknown"
        r["last_error"] = exc.message
        r["history"].append({"at": fmt_dt(now()), "event": "payment_unreachable",
                             "error": exc.message})
    r["updated_at"] = fmt_dt(now())
    store.log("deposit_refund_outcome", order_id=loan["id"],
              application_id=app_id, status=r["status"])
    _save_now(store)
    return 201, {"refund": refund_view(r), "deposit": deposit_view(store, deposit)}


def query_refund(store, body, params):
    """Re-query the payment service by application id and converge the state."""
    r = store.refunds.get(params["app_id"])
    if r is None:
        raise DomainError(404, f"unknown refund application {params['app_id']!r}")
    service = _active_payment_service(store, required=False)
    if service is not None:
        try:
            _, view = _payment_request(
                service, "GET", f"/refunds/{r['application_id']}")
            _apply_payment_result(r, view, "payment_query")
        except DomainError as exc:
            r["last_error"] = exc.message
            r["history"].append({"at": fmt_dt(now()), "event": "query_unreachable",
                                 "error": exc.message})
            if r["status"] == "requested":
                r["status"] = "unknown"
    r["updated_at"] = fmt_dt(now())
    _save_now(store)
    return 200, {"refund": refund_view(r)}


def create_refund_root(store, body, params):
    """Root-style alias: POST /deposits/refunds with {"loan_id": ..., ...}."""
    lid = _text(body.get("loan_id"), "loan_id")
    return create_refund(store, body, {"lid": lid})


def sync_refunds(store, body, params):
    """Re-query every refund whose desk outcome is not finally decided."""
    report = {"queried": [], "succeeded": [], "failed": [],
              "still_unknown": [], "errors": []}
    service = _active_payment_service(store, required=False)
    for app_id, r in sorted(store.refunds.items()):
        if r["status"] in ("succeeded", "failed"):
            continue
        report["queried"].append(app_id)
        if service is None:
            report["errors"].append({"application_id": app_id,
                                      "error": "no enabled payment service"})
            report["still_unknown"].append(app_id)
            continue
        try:
            _, view = _payment_request(service, "GET", f"/refunds/{app_id}")
            _apply_payment_result(r, view, "payment_sync")
        except DomainError as exc:
            r["last_error"] = exc.message
            r["history"].append({"at": fmt_dt(now()), "event": "sync_unreachable",
                                 "error": exc.message})
            report["errors"].append({"application_id": app_id, "error": exc.message})
        if r["status"] == "succeeded":
            report["succeeded"].append(app_id)
        elif r["status"] == "failed":
            report["failed"].append(app_id)
        else:
            report["still_unknown"].append(app_id)
    _save_now(store)
    return 200, report

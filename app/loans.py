"""Equipment kit lending — reception-desk side.

The desk accepts kit loan orders, authorizes them for one lending counter at
a time, and reconciles with the counter services over an unreliable link.

Protocol invariants implemented here:

* An authorization round reserves its per-type counts at its counter from
  creation until the counter itself settles the round.  The desk's own clock
  reaching the pickup deadline never releases the reservation — only the
  counter's confirmation does.
* A round settles in exactly one of two ways: the counter reports the
  handover receipt, or the counter confirms it never handed anything out and
  the authorization is closed (cancelled or expired).  A loan order is
  actually handed over at most once; a new round (same or different counter)
  requires the previous round to be settled and re-checks the member's
  qualification and the counter's stock.
* While a round is unsettled its stock stays occupied and the order stays
  pending verification: the desk cannot re-promise the stock to anyone else
  and cannot move the order to another counter.
* Delivery is best-effort at request time and retried by ``sync``; every
  message is idempotent on the counter side, so duplicates, delays and
  reordering converge after reconnection.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from .api import need, usable_qualification
from . import returns
from . import deposits
from .util import DomainError, fmt_dt, now, parse_dt

LINK_TIMEOUT = 3.0  # seconds; the link to a counter is expected to be flaky


# ------------------------------------------------------------------ lookups
def _member(store, pid):
    person = store.students.get(pid) or store.guardians.get(pid)
    if not person:
        raise DomainError(404, f"unknown member {pid!r}")
    return person


def _counter(store, cid):
    counter = store.counters.get(cid)
    if not counter:
        raise DomainError(404, f"unknown counter {cid!r}")
    return counter


def _equipment_type(store, tid):
    etype = store.equipment_types.get(tid)
    if not etype:
        raise DomainError(404, f"unknown equipment type {tid!r}")
    return etype


def _loan(store, lid):
    loan = store.loans.get(lid)
    if not loan:
        raise DomainError(404, f"unknown loan order {lid!r}")
    return loan


def _find_round(store, auth_id):
    for loan in store.loans.values():
        for rnd in loan["rounds"]:
            if rnd["id"] == auth_id:
                return loan, rnd
    return None, None


def active_round(loan):
    """The latest round, while the counter has not settled it yet."""
    if loan["rounds"] and loan["rounds"][-1]["settled"] is None:
        return loan["rounds"][-1]
    return None


def order_state(loan):
    if loan.get("terminated"):
        return "terminated"
    for rnd in loan["rounds"]:
        if rnd["settled"] and rnd["settled"]["outcome"] == "handed_over":
            return "fulfilled"
    return "authorized" if active_round(loan) is not None else "open"


def _normalize_items(store, raw):
    if not isinstance(raw, dict) or not raw:
        raise DomainError(400, "items must be a non-empty object of {type_id: count}")
    items = {}
    for tid, count in raw.items():
        _equipment_type(store, tid)
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            raise DomainError(400, f"items[{tid!r}] must be a positive integer")
        items[tid] = count
    return items


# -------------------------------------------------------------------- stock
def stock_view(store, cid):
    """Per-type accounting at one counter: total / on loan / reserved / free.

    Reserved counts belong to unsettled authorization rounds; they are
    released only when the counter settles the round, never by the desk's
    own clock.
    """
    _counter(store, cid)
    per_type = {}

    def slot(tid):
        return per_type.setdefault(tid, {"total": 0, "on_loan": 0, "reserved": 0,
                                         "quarantine": 0,
                                         "available": 0, "reserved_by": []})

    for item in store.equipment_items.values():
        if item["counter_id"] != cid:
            continue
        s = slot(item["type_id"])
        s["total"] += 1
        if item["status"] == "on_loan":
            s["on_loan"] += 1
        elif item["status"] == "quarantine":
            # Held at the counter after a failed/unsolved return: not lendable.
            s["quarantine"] += 1
    for loan in store.loans.values():
        rnd = active_round(loan)
        if rnd is None or rnd["counter_id"] != cid:
            continue
        for tid, count in rnd["items"].items():
            s = slot(tid)
            s["reserved"] += count
            s["reserved_by"].append({"auth_id": rnd["id"], "order_id": loan["id"],
                                     "count": count})
    for s in per_type.values():
        s["available"] = s["total"] - s["on_loan"] - s["reserved"] - s["quarantine"]
    return per_type


# -------------------------------------------------------------------- views
def type_view(t):
    return {"id": t["id"], "name": t["name"],
            "required_category_id": t.get("required_category_id"),
            "created_at": t["created_at"]}


def item_view(i):
    return {"serial": i["serial"], "type_id": i["type_id"],
            "counter_id": i["counter_id"], "status": i["status"],
            "on_loan_by": i.get("on_loan_by"),
            "loan_receipt_id": i.get("loan_receipt_id"),
            "available_at": i.get("available_at"),
            "registered_at": i["registered_at"]}


def counter_view(c):
    return {"id": c["id"], "name": c["name"], "base_url": c["base_url"],
            "inventory_version": c["inventory_version"],
            "created_at": c["created_at"]}


def round_view(r):
    if r["settled"]:
        outcome = r["settled"]["outcome"]
        state = "settled_handed_over" if outcome == "handed_over" else "settled_not_handed_over"
    elif not r["delivered"]:
        state = "offered"        # created at the desk, not yet confirmed by the counter
    elif r["cancel_requested_at"]:
        state = "cancelling"     # cancel requested, waiting for the counter's word
    else:
        state = "open"
    return {"id": r["id"], "round": r["round"], "counter_id": r["counter_id"],
            "items": r["items"], "deadline": fmt_dt(r["deadline"]),
            "issued_at": r["issued_at"], "delivered": r["delivered"],
            "delivered_at": r.get("delivered_at"),
            "cancel_requested_at": r.get("cancel_requested_at"),
            "settled": r["settled"], "state": state,
            "roster": r.get("roster") or []}


def loan_view(store, loan):
    rnd = active_round(loan)
    last = loan["rounds"][-1] if loan["rounds"] else None
    receipt = None
    for r in loan["rounds"]:
        if r["settled"] and r["settled"]["outcome"] == "handed_over":
            receipt = r["settled"]["receipt"]
    # The desk cannot tell "counter handed over, report in flight" from
    # "nothing happened yet"; once it is waiting on the counter (cancel
    # requested or deadline reached) the order is pending verification.
    pending = bool(rnd and (rnd["cancel_requested_at"] or now() >= rnd["deadline"]))
    outstanding = returns.outstanding_serials(store, loan)
    returned = []
    if receipt is not None:
        confirmed = {r["serial"]: r for r in store.intakes.values()
                     if r.get("loan_id") == loan["id"]
                     and r["status"] in ("confirmed", "shelved")}
        for serial in receipt.get("serials") or []:
            if serial in confirmed:
                r = confirmed[serial]
                returned.append({"serial": serial, "intake_id": r["id"],
                                 "counter_id": r["counter_id"],
                                 "inspection": returns.latest_verdict(r),
                                 "state": r["status"]})
    return {"id": loan["id"], "member_id": loan["member_id"],
            "counter_id": last["counter_id"] if last else loan["counter_id"],
            "items": loan["items"], "deadline": fmt_dt(loan["deadline"]),
            "state": order_state(loan),
            "deposit_id": loan.get("deposit_id"),
            "terminated": loan.get("terminated"),
            "pending_verification": pending,
            "rounds": [round_view(r) for r in loan["rounds"]],
            "receipt": receipt,
            "outstanding_serials": outstanding,
            "returned_serials": returned,
            "created_at": loan["created_at"]}


# -------------------------------------------------------------- link client
def _request(method, url, payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=LINK_TIMEOUT) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8"))
        except Exception:
            detail = {}
        raise DomainError(502, "the counter responded with an error",
                          details=[{"status": exc.code, "body": detail}])
    except urllib.error.URLError as exc:
        raise DomainError(503, f"the counter is unreachable ({exc.reason})")
    except OSError as exc:
        raise DomainError(503, f"the counter is unreachable ({exc})")


def _auth_message(store, loan, rnd):
    member = store.students.get(loan["member_id"]) or store.guardians.get(loan["member_id"]) or {}
    return {"id": rnd["id"], "order_id": loan["id"], "counter_id": rnd["counter_id"],
            "member_id": rnd["member_id"], "member_name": member.get("name"),
            "items": rnd["items"], "deadline": fmt_dt(rnd["deadline"]),
            "issued_at": rnd["issued_at"],
            "inventory_version": rnd["inventory_version"],
            "roster": rnd["roster"]}


def _deliver_auth(store, counter, loan, rnd, report=None):
    _, view = _request("POST", counter["base_url"] + "/authorizations",
                       _auth_message(store, loan, rnd))
    rnd["delivered"] = True
    rnd["delivered_at"] = fmt_dt(now())
    store.log("loan_authorization_delivered", order_id=loan["id"],
              auth_id=rnd["id"], counter_id=rnd["counter_id"])
    _reconcile_auth(store, view, report)


def _deliver_cancel(store, counter, loan, rnd, report=None):
    _, view = _request("POST",
                       f"{counter['base_url']}/authorizations/{rnd['id']}/cancel",
                       {"counter_id": rnd["counter_id"],
                        "requested_at": rnd["cancel_requested_at"]})
    rnd["cancel_delivered"] = True
    store.log("loan_cancel_delivered", order_id=loan["id"], auth_id=rnd["id"],
              counter_id=rnd["counter_id"])
    _reconcile_auth(store, view, report)


# -------------------------------------------------------------- reconciler
def _mark_on_loan(store, loan, rnd, receipt):
    problems = []
    for serial in receipt.get("serials") or []:
        item = store.equipment_items.get(serial)
        if item is None:
            problems.append(f"receipt names unknown serial {serial!r}")
            continue
        if item["counter_id"] != rnd["counter_id"]:
            problems.append(f"serial {serial!r} is not registered at {rnd['counter_id']}")
            continue
        if item["status"] == "on_loan":
            if item.get("on_loan_by") != loan["id"]:
                problems.append(f"serial {serial!r} was already on loan")
            continue
        item["status"] = "on_loan"
        item["on_loan_by"] = loan["id"]
        # Stamp the loan generation: stale intakes from an older receipt can
        # never move this piece back once a newer loan has issued it.
        item["loan_receipt_id"] = receipt.get("id")
        item["available_at"] = None
    return problems


def _reconcile_auth(store, view, report=None):
    """Apply the counter's view of one authorization; settle terminal states."""
    loan, rnd = _find_round(store, view.get("id"))
    if rnd is None or rnd["settled"]:
        return None
    state = view.get("state")
    settlement = None
    if state == "handed_over":
        receipt = view.get("receipt") or {}
        rnd["settled"] = {"outcome": "handed_over", "at": receipt.get("handed_over_at"),
                          "reason": None, "receipt": receipt}
        problems = _mark_on_loan(store, loan, rnd, receipt)
        store.log("loan_settled", order_id=loan["id"], auth_id=rnd["id"],
                  outcome="handed_over")
        settlement = {"auth_id": rnd["id"], "order_id": loan["id"],
                      "outcome": "handed_over", "discrepancies": problems}
    elif state == "closed":
        rnd["settled"] = {"outcome": "not_handed_over", "at": view.get("closed_at"),
                          "reason": view.get("close_reason"), "receipt": None}
        store.log("loan_settled", order_id=loan["id"], auth_id=rnd["id"],
                  outcome="not_handed_over", reason=view.get("close_reason"))
        settlement = {"auth_id": rnd["id"], "order_id": loan["id"],
                      "outcome": "not_handed_over", "reason": view.get("close_reason")}
    if settlement is not None and report is not None:
        report["settled"].append(settlement)
    return settlement


# ------------------------------------------------------------- registration
def create_equipment_type(store, body, params):
    name = need(body, "name")
    required = body.get("required_category")
    if required is not None:
        store.category(required)  # must be one of the workshop's skill categories
    tid = body.get("id") or store.next_id("etype")
    if tid in store.equipment_types:
        raise DomainError(409, f"equipment type {tid!r} already exists")
    etype = {"id": tid, "name": name, "required_category_id": required,
             "created_at": fmt_dt(now())}
    store.equipment_types[tid] = etype
    store.log("equipment_type_created", type_id=tid)
    return 201, type_view(etype)


def list_equipment_types(store, body, params):
    return 200, [type_view(t) for t in store.equipment_types.values()]


def create_counter(store, body, params):
    name = need(body, "name")
    base_url = need(body, "base_url").rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        raise DomainError(400, "base_url must be an http(s) URL")
    cid = body.get("id") or store.next_id("counter")
    if cid in store.counters:
        raise DomainError(409, f"counter {cid!r} already exists")
    counter = {"id": cid, "name": name, "base_url": base_url,
               "inventory_version": 0, "created_at": fmt_dt(now())}
    store.counters[cid] = counter
    store.log("counter_registered", counter_id=cid)
    return 201, counter_view(counter)


def list_counters(store, body, params):
    return 200, [counter_view(c) for c in store.counters.values()]


def register_item(store, body, params):
    serial = need(body, "serial")
    etype = _equipment_type(store, need(body, "type_id"))
    counter = _counter(store, need(body, "counter_id"))
    if serial in store.equipment_items:
        raise DomainError(409, f"serial {serial!r} is already registered")
    item = {"serial": serial, "type_id": etype["id"], "counter_id": counter["id"],
            "status": "available", "on_loan_by": None,
            "loan_receipt_id": None, "available_at": counter["id"],
            "registered_at": fmt_dt(now())}
    store.equipment_items[serial] = item
    counter["inventory_version"] += 1
    store.log("equipment_registered", serial=serial, type_id=etype["id"],
              counter_id=counter["id"])
    return 201, item_view(item)


def list_items(store, body, params):
    return 200, [item_view(i) for i in store.equipment_items.values()]


def counter_stock(store, body, params):
    counter = _counter(store, params["cid"])
    return 200, {"counter_id": counter["id"],
                 "inventory_version": counter["inventory_version"],
                 "types": stock_view(store, counter["id"])}


# ---------------------------------------------------------------- loan orders
def create_loan(store, body, params):
    member = _member(store, need(body, "member_id"))
    counter = _counter(store, need(body, "counter_id"))
    items = _normalize_items(store, body.get("items"))
    deadline = parse_dt(need(body, "deadline"), "deadline")
    if deadline <= now():
        raise DomainError(400, "deadline must be in the future")
    lid = body.get("id") or store.next_id("loan")
    if lid in store.loans:
        raise DomainError(409, f"loan order {lid!r} already exists")
    loan = {"id": lid, "member_id": member["id"], "counter_id": counter["id"],
            "items": items, "deadline": deadline,
            "created_at": fmt_dt(now()), "rounds": []}
    store.loans[lid] = loan
    store.log("loan_created", order_id=lid, member_id=member["id"],
              counter_id=counter["id"])
    return 201, loan_view(store, loan)


def list_loans(store, body, params):
    return 200, [loan_view(store, loan) for loan in store.loans.values()]


def get_loan(store, body, params):
    return 200, loan_view(store, _loan(store, params["lid"]))


def authorize_loan(store, body, params):
    """Open a new authorization round and try to deliver it to the counter."""
    loan = _loan(store, params["lid"])
    if loan.get("terminated"):
        raise DomainError(409, "loan order was terminated after the member gave "
                               "up; it can no longer be authorized")
    if order_state(loan) == "fulfilled":
        raise DomainError(409, "loan order is already fulfilled")
    if active_round(loan) is not None:
        raise DomainError(409, "the current authorization round is still unsettled; "
                               "cancel it and wait for the counter to confirm before "
                               "authorizing again (same or different counter)")
    cid = body.get("counter_id") or loan["counter_id"]
    counter = _counter(store, cid)
    if loan["deadline"] <= now():
        raise DomainError(409, "the pickup deadline has passed")
    missing = []
    for tid in loan["items"]:
        required = _equipment_type(store, tid).get("required_category_id")
        if required and usable_qualification(store, loan["member_id"], required, now()) is None:
            missing.append({"type_id": tid, "required_category_id": required})
    if missing:
        raise DomainError(409, "member lacks a usable qualification for the kit",
                          details=missing)
    stock = stock_view(store, cid)
    short = []
    for tid, count in loan["items"].items():
        available = stock.get(tid, {}).get("available", 0)
        if available < count:
            short.append({"type_id": tid, "requested": count, "available": available})
    if short:
        raise DomainError(409, "insufficient stock at the counter", details=short)
    roster = [item_view(i) for i in
              sorted(store.equipment_items.values(), key=lambda x: x["serial"])
              if i["counter_id"] == cid]
    rnd = {"id": store.next_id("auth"), "order_id": loan["id"],
           "round": len(loan["rounds"]) + 1, "counter_id": cid,
           "member_id": loan["member_id"], "items": dict(loan["items"]),
           "deadline": loan["deadline"], "issued_at": fmt_dt(now()),
           "inventory_version": counter["inventory_version"],
           "roster": roster,
           "delivered": False, "delivered_at": None,
           "cancel_requested_at": None, "cancel_delivered": False,
           "settled": None}
    loan["rounds"].append(rnd)
    store.log("loan_authorized", order_id=loan["id"], auth_id=rnd["id"],
              counter_id=cid)
    try:
        _deliver_auth(store, counter, loan, rnd)
    except DomainError:
        pass  # stays undelivered; a later sync retries
    return 201, loan_view(store, loan)


def cancel_loan(store, body, params):
    """Ask the counter to cancel the active round; the counter's word is final."""
    loan = _loan(store, params["lid"])
    rnd = active_round(loan)
    if rnd is None:
        raise DomainError(409, "no unsettled authorization round to cancel")
    if rnd["cancel_requested_at"] is None:
        rnd["cancel_requested_at"] = fmt_dt(now())
        store.log("loan_cancel_requested", order_id=loan["id"], auth_id=rnd["id"],
                  reason=body.get("reason"))
    if not rnd["cancel_delivered"]:
        counter = _counter(store, rnd["counter_id"])
        try:
            _deliver_cancel(store, counter, loan, rnd)
        except DomainError:
            pass  # stays pending; a later sync retries
    return 200, loan_view(store, loan)


# -------------------------------------------------------------------- sync
def sync_counter(store, body, params):
    return _sync_counter(store, params["cid"])


def sync_loan(store, body, params):
    loan = _loan(store, params["lid"])
    cid = loan["rounds"][-1]["counter_id"] if loan["rounds"] else loan["counter_id"]
    return _sync_counter(store, cid)


def _roster_for(store, cid):
    return [item_view(i) for i in
            sorted(store.equipment_items.values(), key=lambda x: x["serial"])
            if i["counter_id"] == cid]


def _push_counter_returns(store, counter):
    """Push adjudication results and the fresh roster back to one counter."""
    pushed_status, pushed_inventory = [], False
    for intake in sorted(store.intakes.values(), key=lambda r: r["id"]):
        if intake["counter_id"] != counter["id"]:
            continue
        try:
            _request("POST",
                     f"{counter['base_url']}/returns/{intake['id']}/desk-status",
                     returns.desk_status_payload(intake))
            pushed_status.append(intake["id"])
        except DomainError:
            break  # link flaky: retry at the next sync
    try:
        _, ack = _request("POST", counter["base_url"] + "/inventory",
                          {"inventory_version": counter["inventory_version"],
                           "roster": _roster_for(store, counter["id"])})
        pushed_inventory = bool(ack.get("applied"))
    except DomainError:
        pass
    return pushed_status, pushed_inventory


def _sync_counter(store, cid):
    """Reconcile with one counter: push pending messages, pull its states.

    Safe to repeat at any time; every step is idempotent on both sides.
    Besides authorizations the sync now also pulls the counter's per-piece
    return intakes, adjudicates them at the desk, and pushes the verdicts and
    the refreshed roster back so both sides converge after reconnection.
    """
    counter = _counter(store, cid)
    base = counter["base_url"]
    report = {"counter_id": cid, "ok": True, "delivered": [],
              "cancels_delivered": [], "settled": [], "unknown_to_reception": [],
              "returns": {"ingested": 0, "confirmed": [], "conflicts": [],
                          "pending": 0, "shelved": [], "status_pushed": [],
                          "inventory_pushed": False},
              "error": None}
    # Push phase: undelivered authorizations first, then pending cancels.
    for loan in sorted(store.loans.values(), key=lambda l: l["created_at"]):
        for rnd in loan["rounds"]:
            if rnd["counter_id"] != cid or rnd["settled"]:
                continue
            if not rnd["delivered"]:
                try:
                    _deliver_auth(store, counter, loan, rnd, report)
                    report["delivered"].append(rnd["id"])
                except DomainError as exc:
                    report["ok"] = False
                    report["error"] = exc.message
                    report["stock"] = stock_view(store, cid)
                    return 200, report
            if rnd["settled"]:
                continue  # the delivery response itself settled the round
            if rnd["cancel_requested_at"] and not rnd["cancel_delivered"]:
                try:
                    _deliver_cancel(store, counter, loan, rnd, report)
                    report["cancels_delivered"].append(rnd["id"])
                except DomainError as exc:
                    report["ok"] = False
                    report["error"] = exc.message
                    report["stock"] = stock_view(store, cid)
                    return 200, report
    # Pull phase: the counter's own view of every authorization it knows.
    try:
        _, views = _request("GET", base + "/authorizations")
    except DomainError as exc:
        report["ok"] = False
        report["error"] = exc.message
        report["stock"] = stock_view(store, cid)
        return 200, report
    for view in views:
        _, rnd = _find_round(store, view.get("id"))
        if rnd is None:
            report["unknown_to_reception"].append(view.get("id"))
            continue
        _reconcile_auth(store, view, report)
    # Return phase: pull per-piece intakes, then let the desk adjudicate.
    try:
        _, intake_views = _request("GET", base + "/returns")
        before = set(store.intakes)
        returns.pull_counter_intakes(store, cid, intake_views)
        report["returns"]["ingested"] = len(set(store.intakes) - before)
    except DomainError as exc:
        report["ok"] = False
        report["error"] = exc.message
        report["stock"] = stock_view(store, cid)
        return 200, report
    returns.adjudicate_all(store)
    # The deposit's per-piece retention follows the same confirmed winners and
    # inspection history; rulings are applied inside the deposit module and are
    # never overwritten by reconciliation.
    deposits.refresh_all(store)
    for intake in sorted(store.intakes.values(), key=lambda r: r["id"]):
        if intake["counter_id"] != cid:
            continue
        bucket = {"confirmed": "confirmed", "conflict": "conflicts",
                  "shelved": "shelved"}.get(intake["status"])
        if bucket == "confirmed":
            report["returns"]["confirmed"].append(intake["id"])
        elif bucket == "conflicts":
            report["returns"]["conflicts"].append(
                {"intake_id": intake["id"], "reason": intake.get("reason")})
        elif bucket == "shelved":
            report["returns"]["shelved"].append(intake["id"])
        elif intake["status"] == "pending":
            report["returns"]["pending"] += 1
    # Push phase (returns): verdicts back to the counter, then the roster it
    # must assemble future kits from (monotonic by inventory_version).
    pushed, inv = _push_counter_returns(store, counter)
    report["returns"]["status_pushed"] = pushed
    report["returns"]["inventory_pushed"] = inv
    report["stock"] = stock_view(store, cid)
    return 200, report

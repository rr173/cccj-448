"""HTTP handler for the workshop service.  Standard library only."""
from __future__ import annotations

import json
import re



from .util import DomainError
from . import api
from . import loans
from . import returns
from . import deposits


class Router:
    def __init__(self):
        self.routes = []

    def add(self, method, path, handler):
        """Register a route.  Segments written as ``:name`` capture a value."""
        parts = []
        for seg in path.strip("/").split("/"):
            if seg.startswith(":"):
                parts.append(f"(?P<{seg[1:]}>[^/]+)")
            else:
                parts.append(seg)
        self.routes.append((method, re.compile("^/" + "/".join(parts) + "$"), handler))

    def match(self, method, path):
        allowed = False
        for m, rx, handler in self.routes:
            hit = rx.match(path)
            if hit:
                if m == method:
                    return handler, hit.groupdict()
                allowed = True
        if allowed:
            raise DomainError(405, "method not allowed for this path")
        raise DomainError(404, f"no route for {method} {path}")


def json_body(handler):
    length = int(handler.headers.get("Content-Length") or 0)
    raw = handler.rfile.read(length) if length else b""
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DomainError(400, f"request body is not valid JSON: {exc}")


def build_router():
    r = Router()
    r.add("GET", "/health", lambda s, b, q: {"ok": True})
    r.add("POST", "/categories", api.create_category)
    r.add("GET", "/categories", api.list_categories)
    r.add("GET", "/categories/:cid", api.get_category)
    r.add("POST", "/categories/:cid/curriculum", api.set_curriculum)
    r.add("POST", "/stations", api.create_station)
    r.add("GET", "/stations", api.list_stations)
    r.add("POST", "/people", api.create_person)
    r.add("GET", "/people", api.list_people)
    r.add("GET", "/people/:pid", api.get_person)
    r.add("POST", "/guardians", api.create_guardian)
    r.add("GET", "/guardians", api.list_guardians)
    r.add("POST", "/guardians/:gid/qualifications", api.issue_qualification)
    r.add("GET", "/guardians/:gid/qualifications", api.list_qualifications)
    r.add("POST", "/qualifications/:qid/suspend", api.suspend_qualification)
    r.add("POST", "/qualifications/:qid/reinstate", api.reinstate_qualification)
    r.add("POST", "/qualifications/:qid/invalidate", api.invalidate_qualification)
    r.add("POST", "/qualifications/:qid/restore", api.reinstate_invalid)
    r.add("GET", "/qualifications/:qid", api.get_qualification)
    r.add("POST", "/sessions", api.start_session)
    r.add("GET", "/sessions", api.list_sessions)
    r.add("GET", "/sessions/:sid", api.get_session)
    r.add("POST", "/sessions/:sid/switch", api.switch_guardian)
    r.add("POST", "/sessions/:sid/move", api.move_session)
    r.add("POST", "/sessions/:sid/finish", api.finish_session)
    r.add("POST", "/sessions/:sid/abort", api.abort_session)
    r.add("POST", "/records/:rid/evidence", api.add_evidence)
    r.add("GET", "/records/:rid/evidence", api.list_evidence)
    r.add("POST", "/evidence/:eid/confirm", api.confirm_evidence)
    r.add("POST", "/evidence/:eid/reject", api.reject_evidence)
    r.add("GET", "/trace/:qid", api.trace_qualification)
    r.add("POST", "/reverify", api.reverify)
    r.add("GET", "/audit", api.list_audit)
    # Equipment kit lending (reception desk)
    r.add("POST", "/equipment/types", loans.create_equipment_type)
    r.add("GET", "/equipment/types", loans.list_equipment_types)
    r.add("POST", "/equipment/items", loans.register_item)
    r.add("GET", "/equipment/items", loans.list_items)
    r.add("POST", "/counters", loans.create_counter)
    r.add("GET", "/counters", loans.list_counters)
    r.add("GET", "/counters/:cid/stock", loans.counter_stock)
    r.add("POST", "/counters/:cid/sync", loans.sync_counter)
    r.add("POST", "/loans", loans.create_loan)
    r.add("GET", "/loans", loans.list_loans)
    r.add("GET", "/loans/:lid", loans.get_loan)
    r.add("POST", "/loans/:lid/authorize", loans.authorize_loan)
    r.add("POST", "/loans/:lid/cancel", loans.cancel_loan)
    r.add("POST", "/loans/:lid/sync", loans.sync_loan)
    # Per-piece item returns (adjudicated from counter intakes during sync)
    r.add("GET", "/returns", returns.list_intakes)
    r.add("GET", "/returns/:iid", returns.get_intake)
    r.add("GET", "/loans/:lid/returns", returns.loan_returns)
    # Deposit settlement and original-route refunds (mock payment service)
    r.add("POST", "/payment/services", deposits.register_payment_service)
    r.add("GET", "/payment/services", deposits.list_payment_services)
    r.add("POST", "/payment/services/:pid/enable", deposits.enable_payment_service)
    r.add("POST", "/loans/:lid/deposit", deposits.create_deposit)
    r.add("GET", "/loans/:lid/deposit", deposits.get_deposit)
    r.add("POST", "/loans/:lid/deposit/terminate", deposits.terminate_deposit)
    r.add("POST", "/loans/:lid/deposit/pieces/:serial/ruling", deposits.rule_piece)
    r.add("POST", "/loans/:lid/deposit/refunds", deposits.create_refund)
    r.add("GET", "/loans/:lid/deposit/refunds", deposits.list_loan_refunds)
    r.add("GET", "/deposits", deposits.list_deposits)
    r.add("POST", "/deposits", deposits.create_deposit_root)
    r.add("GET", "/deposits/:did", deposits.get_deposit_by_id)
    r.add("POST", "/deposits/refunds", deposits.create_refund_root)
    r.add("GET", "/refunds/:app_id", deposits.get_refund)
    r.add("POST", "/refunds/:app_id/query", deposits.query_refund)
    r.add("POST", "/deposits/refunds/sync", deposits.sync_refunds)
    return r


ROUTER = build_router()

"""Mutable in-memory state for the workshop, with JSON load/save."""
from __future__ import annotations

import json
import os
import tempfile
import threading

from .util import fmt_dt, now, DomainError, parse_dt

QUALIFICATION_STATUSES = {"valid", "suspended", "challenged", "voided"}
STATUS_RANK = {"valid": 4, "suspended": 3, "challenged": 2, "voided": 1}


def _encode_default(obj):
    from datetime import datetime
    if isinstance(obj, datetime):
        return obj.strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(obj, (set, frozenset)):
        return sorted(obj)
    raise TypeError(f"{type(obj).__name__} is not JSON serializable")


def _fsync_write(path, text):
    """Write a file and flush it to disk before the rename can be trusted."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _walk_times(obj, keys=()):
    """Restore ISO strings to datetimes wherever the schema says they are times."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys and isinstance(v, str):
                try:
                    obj[k] = parse_dt(v, k)
                except DomainError:
                    raise DomainError(500, f"state file has a malformed timestamp in {k}")
            else:
                _walk_times(v, keys)
    elif isinstance(obj, list):
        for item in obj:
            _walk_times(item, keys)


def _revive_times(store):
    for q in store.qualifications.values():
        _walk_times(q, {"granted_at", "created_at", "invalidated_from", "at"})
    for rec in store.sessions.values():
        _walk_times(rec, {"start", "end", "created_at", "closed_at", "at"})
    for ev in store.evidence.values():
        _walk_times(ev, {"start", "end", "created_at"})
    for loan in store.loans.values():
        _walk_times(loan, {"deadline"})
    for intake in store.intakes.values():
        _walk_times(intake, {"received_at", "confirmed_at", "shelved_at",
                             "created_at", "updated_at", "at"})


class Store:
    def __init__(self):
        self.version = 1
        self.seq = 0
        self.categories = {}
        self.stations = {}
        self.steps = {}
        self.guardians = {}
        self.students = {}
        self.qualifications = {}
        self.sessions = {}
        self.evidence = {}
        self.scopes = {}
        self.executed_steps = {}
        self.audit = []
        # Equipment kit lending (reception-desk side)
        self.equipment_types = {}
        self.equipment_items = {}
        self.counters = {}
        self.loans = {}
        # Item returns (per-piece intake records adjudicated during counter sync)
        self.intakes = {}
        # Deposit settlement (one per loan, confirmed before first authorization)
        self.deposits = {}
        # Refund applications keyed by the stable application id
        self.refunds = {}
        # Registered local mock payment services (at most one enabled at a time)
        self.payment_services = {}
        # Serializes check-then-mutate request handling in the threaded server.
        self.lock = threading.RLock()
        # State file path, set by the server so domain code can write-ahead.
        self.path = None

    # ---------------------------------------------------------------- ids
    def next_id(self, prefix):
        self.seq += 1
        return f"{prefix}-{self.seq:04d}"

    def log(self, kind, **payload):
        self.audit.append({"at": fmt_dt(now()), "kind": kind, **payload})

    # ------------------------------------------------------------ lookups
    def category(self, cid):
        cat = self.categories.get(cid)
        if not cat:
            raise DomainError(404, f"unknown category {cid!r}")
        return cat

    def station(self, sid):
        st = self.stations.get(sid)
        if not st:
            raise DomainError(404, f"unknown station {sid!r}")
        return st

    def step(self, sid):
        st = self.steps.get(sid)
        if not st:
            raise DomainError(404, f"unknown step {sid!r}")
        return st

    def guardian(self, gid):
        g = self.guardians.get(gid) or self.students.get(gid)
        if not g:
            raise DomainError(404, f"unknown person {gid!r}")
        return g

    def student(self, sid):
        s = self.students.get(sid)
        if not s:
            raise DomainError(404, f"unknown student {sid!r}")
        return s

    def qualification(self, qid):
        q = self.qualifications.get(qid)
        if not q:
            raise DomainError(404, f"unknown qualification {qid!r}")
        return q

    def qualifications_of(self, gid):
        return sorted(
            (q for q in self.qualifications.values() if q["guardian_id"] == gid),
            key=lambda q: q["created_at"],
        )

    def status_at(self, q, at=None):
        """Status of a qualification record at a point in time (dated replay)."""
        events = q.get("status_events") or []
        current = "valid"  # records are created in the valid state
        for ev in sorted(events, key=lambda e: e["at"]):
            if at is None or ev["at"] <= at:
                current = ev["to"]
        return current

    def best_qualification(self, gid, cid, at=None):
        """Held record for (guardian, category) in the strongest status."""
        found = None
        for q in self.qualification_list(gid, cid):
            status = self.status_at(q, at)
            if found is None or STATUS_RANK[status] > STATUS_RANK[found[1]]:
                found = (q, status)
        if found is None:
            raise DomainError(409, f"guardian {gid!r} holds no qualification for category {cid!r}")
        return found

    def qualification_list(self, gid, cid):
        return [q for q in self.qualifications_of(gid) if q["category_id"] == cid]

    def scopes_of(self, cid):
        return sorted(
            (s for s in self.scopes.values() if s["category_id"] == cid),
            key=lambda s: s["version"],
        )

    def active_scope(self, cid):
        """The category's current curriculum (written into the category record)."""
        cat = self.categories.get(cid)
        if not cat or not cat.get("steps"):
            raise DomainError(409, f"category {cid!r} has no approved curriculum")
        return {"category_id": cid, "version": cat.get("version") or 0,
                "steps": cat["steps"]}

    # --------------------------------------------------------- persistence
    def to_dict(self):
        return {
            "version": self.version,
            "seq": self.seq,
            "categories": self.categories,
            "stations": self.stations,
            "steps": self.steps,
            "guardians": self.guardians,
            "students": self.students,
            "qualifications": self.qualifications,
            "sessions": self.sessions,
            "evidence": self.evidence,
            "scopes": self.scopes,
            "executed_steps": self.executed_steps,
            "audit": self.audit,
            "equipment_types": self.equipment_types,
            "equipment_items": self.equipment_items,
            "counters": self.counters,
            "loans": self.loans,
            "intakes": self.intakes,
            "deposits": self.deposits,
            "refunds": self.refunds,
            "payment_services": self.payment_services,
        }

    def save(self, path):
        text = json.dumps(self.to_dict(), ensure_ascii=False, indent=2,
                          sort_keys=True, default=_encode_default) + "\n"
        _fsync_write(path, text)

    @classmethod
    def load(cls, path):
        store = cls()
        if not os.path.exists(path):
            return store
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        for key in ("categories", "stations", "steps", "guardians", "students",
                    "qualifications", "sessions", "evidence", "scopes",
                    "executed_steps", "equipment_types", "equipment_items",
                    "counters", "loans", "intakes", "deposits", "refunds",
                    "payment_services"):
            setattr(store, key, raw.get(key) or {})
        for sid, mapping in store.executed_steps.items():
            store.executed_steps[sid] = {k: (v if isinstance(v, str) else v.get("record_id"))
                                        for k, v in mapping.items()}
        store.seq = int(raw.get("seq") or 0)
        store.audit = raw.get("audit") or []
        store.version = int(raw.get("version") or 1)
        _revive_times(store)
        # Steps live inside categories in the file; re-index them for lookup.
        for cat in store.categories.values():
            for step in cat.get("steps") or []:
                step.setdefault("step_id", step["id"])
                step["category_id"] = cat["id"]
                store.steps[step["id"]] = step
        return store

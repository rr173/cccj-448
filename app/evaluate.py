"""Evidence evaluation: who validly witnessed which practical segment, when.

Rules implemented here:

* A completed execution is a list of contiguous segments, each with one
  supervisor.
* A segment is validly witnessed only if its whole interval is covered by
  (a) time windows in which the supervisor held a usable qualification for
  the step's required category, or (b) independent confirmations from a
  second person who was present, held a usable qualification during the
  confirmed interval, was not confirmed-supervising another student then,
  and does not rest on the record being repaired.
* "Usable" is evaluated *at that point in time*: a qualification that is
  later suspended still covers work it supervised earlier; a retroactively
  invalidated qualification covers nothing; a qualification acquired later
  never covers earlier work.
* A qualification whose basis is gone is challenged and no longer usable
  from that point on, but its earlier valid windows stay valid.
* Witness loops (A's certificate resting on B who rested on A) break: an
  evaluation that returns to the qualification it is checking counts as
  unusable, so circular proof cannot manufacture a valid qualification.
"""
from __future__ import annotations

from datetime import timedelta
MICRO = timedelta(microseconds=1)  # offset used to test an interval's open end


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


class Evaluator:
    def __init__(self, store):
        self.store = store
        self._usable = {}       # (qid, at) -> bool  (computed without a cycle)
        self._evidence = {}     # (record_id, exclude) -> evaluated dict
        self._status = {}       # qid -> derived status now
        self._anchor = {}       # qid -> time its evidence is judged at

    # ------------------------------------------------------------ status
    def store_now(self):
        latest = None
        for rec in self.store.sessions.values():
            for seg in rec.get("segments") or []:
                end = seg.get("end")
                if end and (latest is None or end > latest):
                    latest = end
        from .util import now as _now
        current = _now()
        return max(latest, current) if latest else current

    def event_status(self, q, at=None):
        if at is not None and at < q["granted_at"]:
            return "not_held"
        status = "valid"
        for ev in sorted(q.get("status_events") or [], key=lambda e: (e["at"], e.get("seq", 0))):
            if at is None or ev["at"] <= at:
                status = ev["to"]
        return status

    def windows(self, q):
        """Event-history windows in which q was formally valid."""
        start = q["granted_at"]
        status = "valid"
        out = []
        for ev in sorted(q.get("status_events") or [], key=lambda e: (e["at"], e.get("seq", 0))):
            at = max(ev["at"], q["granted_at"])
            to = ev["to"]
            if to == status:
                continue
            if status == "valid" and at > start:
                out.append((start, at))
            if to == "valid":
                start = at
            status = to
        if status == "valid":
            out.append((start, None))
        return out

    # ------------------------------------------------------------ usability
    def usable_at(self, q, at, stack=()):
        """Held, valid and still founded on real evidence at instant `at`."""
        if at is None:
            at = self.store_now()
        if at < q["granted_at"]:
            return False
        if q["id"] in stack:
            return False  # circular proof
        key = (q["id"], at)
        if key in self._usable and self._usable[key]:
            return True
        if self.event_status(q, at) != "valid":
            return False
        stack = tuple(stack) + (q["id"],)
        ok = self.basis_holds(q, stack)
        # A positive answer never depends on the exclusion stack; a negative
        # one is only authoritative when nothing was excluded.
        if ok or not stack[:-1]:
            self._usable[key] = ok
        return ok

    def basis_holds(self, q, stack=(), _check_rests_on=True):
        """Do the executions and witnesses behind q still prove it?

        Besides the witnesses named in the records, every qualification listed
        as evidence support must itself still be usable.  A support entry that
        points back into the chain being checked (directly or through a cycle)
        cannot be shown to hold, so the chain collapses rather than closing on
        itself.
        """
        if q.get("root"):
            return True  # founder credential granted outside the workshop
        records = q.get("records") or {}
        if not records:
            return False
        for step_id, rec_id in records.items():
            rec = self.store.sessions.get(rec_id)
            if not rec or rec["status"] != "completed":
                return False
            if not self.record_evidence(rec, stack=stack)["valid"]:
                return False
        if _check_rests_on:
            anchor = self.support_anchor(q)
            for qid in q.get("support") or []:
                if qid == q["id"]:
                    continue
                other = self.store.qualifications.get(qid)
                if other is None or not self.usable_at(other, anchor, stack):
                    return False
        return True

    def support_anchor(self, q):
        """Latest execution end behind q; evidence is judged as of that instant."""
        if q["id"] in self._anchor:
            return self._anchor[q["id"]]
        ends = []
        for rec_id in (q.get("records") or {}).values():
            rec = self.store.sessions.get(rec_id)
            if rec and rec.get("segments"):
                ends.append(max(s["end"] for s in rec["segments"] if s["end"]))
        self._anchor[q["id"]] = max(ends) if ends else q["granted_at"]
        return self._anchor[q["id"]]

    def derived_status(self, q):
        """Event status, downgraded to 'challenged' when the basis is gone."""
        if q["id"] in self._status:
            return self._status[q["id"]]
        st = self.event_status(q)
        if st != "valid":
            self._status[q["id"]] = st
            return st
        probe = self.basis_holds(q)
        result = "valid" if probe else "challenged"
        self._status[q["id"]] = result
        return result

    def covered_pieces(self, q, start, end, stack=()):
        """Sub-intervals of [start, end) during which q was usable."""
        out = []
        for w_start, w_end in self.windows(q):
            lo = max(w_start, start)
            hi = end if w_end is None else min(w_end, end)
            if lo >= hi:
                continue
            if self.usable_at(q, lo, stack) and self.usable_at(q, hi - MICRO, stack):
                out.append((lo, hi))
        return out

    def covers(self, q, start, end, stack=()):
        """The qualification covers [start, end) while usable throughout."""
        if end <= start:
            return False
        for w_start, w_end in self.windows(q):
            if w_start > start:
                continue
            if w_end is not None and w_end < end:
                continue
            if not self.usable_at(q, start, stack):
                continue
            if not self.usable_at(q, end - MICRO, stack):
                continue
            return True
        return False

    def person_quals(self, person_id, category_id):
        return [q for q in self.store.qualifications.values()
                if q["person_id"] == person_id and q["category_id"] == category_id]

    # ------------------------------------------------------------ records
    def confirmation_problem(self, conf, record, step):
        if conf["record_id"] != record["id"]:
            return "confirmation belongs to another record"
        if conf["status"] != "confirmed":
            return "confirmation is not confirmed"
        if conf.get("present") is not True:
            return "witness presence was not attested"
        if conf["witness_id"] == record["student_id"]:
            return "student cannot confirm their own execution"
        if conf["start"] >= conf["end"]:
            return "confirmation interval is empty"
        # A person who supervised any part of this execution is not an
        # independent witness for it.
        for seg in record.get("segments") or []:
            if seg["guardian_id"] == conf["witness_id"] and \
                    seg["start"] < conf["end"] and conf["start"] < seg["end"]:
                return "witness supervised this execution themself"
        if not any(self.covers(q, conf["start"], conf["end"])
                   for q in self.person_quals(conf["witness_id"], step["required_category_id"])):
            return "witness held no valid qualification for the whole interval"
        for other in self.store.sessions.values():
            if other["id"] == record["id"] or other["status"] == "aborted":
                continue
            if other["student_id"] == record["student_id"]:
                continue
            for seg in other.get("segments") or []:
                seg_end = seg["end"]
                if seg["guardian_id"] != conf["witness_id"]:
                    continue
                if seg_end is None:
                    # still-open supervision counts for any overlap
                    if seg["start"] < conf["end"]:
                        return "witness is supervising another student in the interval"
                elif seg["start"] < conf["end"] and conf["start"] < seg_end:
                    return "witness was confirmed supervising another student then"
        return None

    def record_evidence(self, record, stack=()):
        exclude = set(stack)
        cache_key = (record["id"], tuple(sorted(stack)))
        if cache_key in self._evidence:
            return self._evidence[cache_key]
        step = self.store.step(record["step_id"])
        out = {"record_id": record["id"], "step_id": step["id"], "valid": False,
               "segments": [], "problems": [], "support": set()}
        if record["status"] != "completed":
            out["problems"].append("execution is not completed")
            self._evidence[cache_key] = out
            return out
        segments = record.get("segments") or []
        if not segments:
            out["problems"].append("no execution segments recorded")
            self._evidence[cache_key] = out
            return out
        confs = [c for c in self.store.evidence.values() if c["record_id"] == record["id"]]

        good = True
        for seg in segments:
            if seg["guardian_id"] == record["student_id"]:
                out["problems"].append("step supervised by the student themself")
                good = False
            pieces = []
            sources = []
            for q in self.person_quals(seg["guardian_id"], step["required_category_id"]):
                if q["id"] in exclude:
                    continue
                covered = self.covered_pieces(q, seg["start"], seg["end"], stack)
                if covered:
                    pieces.extend(covered)
                    for q in self.person_quals(seg["guardian_id"], step["required_category_id"]):
                        if q["id"] in exclude:
                            continue
                        if self.covered_pieces(q, seg["start"], seg["end"], stack):
                            sources.append({"kind": "supervisor",
                                            "person_id": seg["guardian_id"],
                                            "qualification_id": q["id"]})
                            out["support"] |= self.support_of(q)
            for conf in confs:
                problem = self.confirmation_problem(conf, record, step)
                if problem:
                    continue
                lo, hi = max(seg["start"], conf["start"]), min(seg["end"], conf["end"])
                if lo >= hi:
                    continue
                pieces.append((lo, hi))
                sources.append({"kind": "confirmation", "id": conf["id"],
                                "person_id": conf["witness_id"]})
                for q in self.person_quals(conf["witness_id"], step["required_category_id"]):
                    if q["id"] in exclude:
                        continue
                    if self.covers(q, conf["start"], conf["end"], stack):
                        out["support"] |= self.support_of(q)
            covered, gaps = _union_covers(pieces, seg["start"], seg["end"])
            if not covered:
                good = False
                out["problems"].append("uncovered supervision interval")
            out["segments"].append({
                "start": iso(seg["start"]), "end": iso(seg["end"]),
                "guardian_id": seg["guardian_id"], "covered": covered,
                "gaps": [[iso(a), iso(b)] for a, b in gaps], "sources": sources,
            })
        out["valid"] = good
        self._evidence[cache_key] = out
        return out

    def support_of(self, q):
        """Witness qualifications this record's evidence rests on."""
        return {q["id"]} | set(q.get("support") or set())


def _union_covers(pieces, start, end):
    cursor = start
    gaps = []
    for lo, hi in sorted(pieces):
        if lo > cursor:
            gaps.append((cursor, lo))
            cursor = lo
        cursor = max(cursor, hi)
        if cursor >= end:
            break
    if cursor < end:
        gaps.append((cursor, end))
    return (not gaps), gaps


def serialise(ev):
    return {
        "record_id": ev["record_id"],
        "step_id": ev["step_id"],
        "valid": ev["valid"],
        "segments": ev["segments"],
        "problems": ev["problems"],
        "support": sorted(ev["support"]),
    }

"""Qualification issuance and the revocation cascade."""
from __future__ import annotations

from .evaluate import Evaluator
from .util import DomainError, gap_free, now


def ordered_steps(store, cid):
    scope = store.active_scope(cid)
    return sorted(scope["steps"], key=lambda s: (s["order"], s["step_id"]))


def own_executions(store, gid, category_id):
    out = []
    for rec in store.sessions.values():
        if rec["student_id"] != gid or rec["status"] != "completed":
            continue
        step = store.step(rec["step_id"])
        if step["category_id"] != category_id:
            continue
        out.append(rec)
    return out


def check_chain(chosen, steps, problems):
    """Ordering: selected executions for consecutive steps must not overlap."""
    recs = [(step_id, rec) for step_id, step in
            ((s["step_id"], s) for s in steps) if (rec := chosen.get(step_id))]
    for i in range(len(recs) - 1):
        a_id, a = recs[i]
        b_id, b = recs[i + 1]
        a_end = max(seg["end"] for seg in a["segments"])
        b_start = min(seg["start"] for seg in b["segments"])
        if a_end > b_start:
            problems.append(f"execution order violated: {b_id} starts before {a_id} ends")
    for step in steps:
        rec = chosen.get(step["step_id"])
        for prereq in step.get("prerequisites") or []:
            pre = chosen.get(prereq)
            if rec and pre:
                if max(seg["end"] for seg in pre["segments"]) > \
                        min(seg["start"] for seg in rec["segments"]):
                    problems.append(f"prerequisite violated: {step['step_id']} needs {prereq} first")


def eligible(store, gid, cid):
    """Which of a guardian's own completed executions count for issuance."""
    ev = Evaluator(store)
    steps = ordered_steps(store, cid)
    chosen = {}
    report = []
    for step in steps:
        best = None
        for rec in own_executions(store, gid, cid):
            if rec["step_id"] != step["step_id"]:
                continue
            if not ev.record_evidence(rec)["valid"]:
                continue
            segs = rec["segments"]
            if not gap_free(min(s["start"] for s in segs), max(s["end"] for s in segs),
                            [(s["start"], s["end"]) for s in segs]):
                continue
            if best is None or min(s["start"] for s in segs) < min(s2["start"] for s2 in best["segments"]):
                best = rec
        if best is None:
            report.append({"step_id": step["step_id"], "order": step["order"],
                           "eligible": False, "reason": "no valid execution"})
        else:
            chosen[step["step_id"]] = best
            report.append({"step_id": step["step_id"], "order": step["order"],
                           "eligible": True, "record_id": best["id"]})
    problems = []
    if len(chosen) != len(steps):
        problems.append("not every step has a valid execution")
    check_chain(chosen, steps, problems)
    return (not problems), report, problems, chosen, ev


def support_ids(store, gid, chosen, ev):
    support = set()
    for rec in chosen.values():
        for qid in ev.record_evidence(rec)["support"]:
            q = store.qualifications.get(qid)
            if q and q["person_id"] != gid:
                support.add(qid)
    return support


def recompute_support(store, q, exclude=()):
    """Support implied by the current evidence of q's own records."""
    ev = Evaluator(store)
    support = set()
    for rec_id in (q.get("records") or {}).values():
        rec = store.sessions.get(rec_id)
        if not rec:
            continue
        out = ev.record_evidence(rec, stack=tuple(exclude))
        for qid in out["support"]:
            sup = store.qualifications.get(qid)
            if sup is None or sup["id"] in exclude or qid == q["id"]:
                continue
            support.add(qid)
    return support


def issue(store, gid, cid):
    ok, report, problems, chosen, ev = eligible(store, gid, cid)
    if not ok:
        raise DomainError(409, "qualification cannot be issued: " + "; ".join(problems),
                          details=[{"problem": p} for p in problems])
    q = {
        "id": store.next_id("qual"),
        "guardian_id": gid,
        "person_id": gid,
        "category_id": cid,
        "status": "valid",
        "granted_at": max(max(s["end"] for s in r["segments"]) for r in chosen.values()),
        "created_at": now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "support": sorted(support_ids(store, gid, chosen, ev)),
        "records": {sid: r["id"] for sid, r in chosen.items()},
        "status_events": [],
        "suspect": False,
        "checks": [],
        "revoked_reason": None,
    }
    store.qualifications[q["id"]] = q
    return q


def dependents(store, qual_id):
    """All qualifications whose evidence rests transitively on qual_id."""
    seen = set()
    frontier = {qual_id}
    while frontier:
        current = frontier.pop()
        for other in store.qualifications.values():
            if other["id"] in seen or other["id"] == qual_id:
                continue
            if current in (other.get("support") or []):
                seen.add(other["id"])
                frontier.add(other["id"])
    return seen


def cascade(store):
    """Mark dependent qualifications challenged when their support is unusable.

    Iterated to a fixpoint: challenging A can remove B's basis, which can in
    turn remove C's basis.  Earlier valid windows are preserved because
    status is time-based; only later work is affected.
    """
    changed = []
    stop = now()
    for _ in range(64):
        ev = Evaluator(store)
        progress = False
        for q in sorted(store.qualifications.values(), key=lambda x: x["created_at"]):
            if ev.event_status(q) != "valid":
                q["suspect"] = True
                continue
            why = evaluate_why(store, ev, q)
            if not why:
                q["suspect"] = ev.derived_status(q) != "valid"
                continue
            q["suspect"] = True
            store.seq += 1
            q["status_events"].append({
                "at": stop, "to": "challenged",
                "reason": "basis lost: " + "; ".join(why), "seq": store.seq,
            })
            q["revoked_reason"] = "basis lost: " + "; ".join(why)
            changed.append(q["id"])
            progress = True
        if not progress:
            break
    return changed


def evaluate_why(store, ev, q):
    """Why a formally valid qualification no longer stands on real evidence."""
    why = []
    if not ev.basis_holds(q, (q["id"],)):
        why.append("its supporting evidence no longer holds")
    return why

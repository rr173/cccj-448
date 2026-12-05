"""Request handlers.  Each takes (store, body, params) and returns JSON-able."""
from __future__ import annotations

from .util import DomainError, parse_dt, fmt_dt, now
from .evaluate import Evaluator
from . import quals


# ---------------------------------------------------------------- helpers
def need(body, field, kind=str):
    value = body.get(field)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise DomainError(400, f"missing required field {field!r}")
    if not isinstance(value, kind):
        raise DomainError(400, f"field {field!r} has the wrong type")
    return value


def person_out(store, p):
    return {"id": p["id"], "name": p["name"], "created_at": p["created_at"]}


def guardian_out(store, g):
    return {**person_out(store, g), "default_category_id": g.get("default_category_id")}


def step_out(store, s):
    return {
        "id": s["id"],
        "order": s["order"],
        "title": s["title"],
        "required_category_id": s["required_category_id"],
        "skill_category": s["required_category_id"],
        "duration_minutes": s["duration_minutes"],
        "min_minutes": s.get("min_minutes"),
        "max_minutes": s.get("max_minutes"),
        "prerequisites": s.get("prerequisites") or [],
    }


def category_out(store, c):
    return {
        "id": c["id"], "name": c["name"], "version": c["version"],
        "equivalents": c.get("equivalents") or [],
        "steps": [step_out(store, s) for s in sorted(c["steps"], key=lambda x: x["order"])],
    }


def station_out(s):
    return {k: s[k] for k in ("id", "name", "category_id", "risk_level", "active")}


def session_out(store, r):
    step = store.step(r["step_id"])
    return {
        "id": r["id"], "student_id": r["student_id"], "step_id": r["step_id"],
        "category_id": step["category_id"],
        "station_id": r["station_id"],
        "status": r["status"],
        "guardian_id": r["segments"][-1]["guardian_id"] if r["segments"] else None,
        "segments": [{"start": fmt_dt(s["start"]), "end": fmt_dt(s["end"]),
                      "guardian_id": s["guardian_id"], "station_id": s.get("station_id")}
                     for s in r["segments"]],
        "moves": [{"from": m["from"], "to": m["to"], "at": fmt_dt(m["at"])}
                  for m in (r.get("moves") or [])],
        "evidence": [
            {"id": c["id"], "witness_id": c["witness_id"], "status": c["status"],
             "present": c["present"],
             "start": fmt_dt(c["start"]), "end": fmt_dt(c["end"]),
             "statement": c.get("statement")}
            for c in store.evidence.values() if c["record_id"] == r["id"]
        ],
        "created_at": fmt_dt(r["created_at"]),
        "closed_at": fmt_dt(r.get("closed_at")),
    }


def qual_out(store, q, ev=None):
    ev = ev or Evaluator(store)
    return {
        "id": q["id"], "guardian_id": q["guardian_id"],
        "person_id": q["person_id"],
        "category_id": q["category_id"],
        "status": ev.derived_status(q),
        "event_status": ev.event_status(q),
        "suspect": bool(q.get("suspect")),
        "valid_from": fmt_dt(q["granted_at"]),
        "support": q.get("support") or [],
        "records": q.get("records") or {},
        "events": [
            {"at": fmt_dt(e["at"]), "to": e["to"], "reason": e.get("reason")}
            for e in sorted(q.get("status_events") or [], key=lambda e: (e["at"], e.get("seq", 0)))
        ],
        "suspect_reason": q.get("revoked_reason"),
    }


def qualification_of_category(store, gid, cid):
    """The guardian's best qualification for a category, or raise."""
    for q in sorted(store.qualifications_of(gid), key=lambda x: x["granted_at"], reverse=True):
        if q["category_id"] == cid:
            return q
    raise DomainError(409, f"guardian {gid!r} holds no qualification for category {cid!r}")


def usable_qualification(store, gid, cid, at):
    """Usability (as of `at`) picking the most recently granted candidate."""
    ev = Evaluator(store)
    pool = [q for q in store.qualifications.values()
            if q["person_id"] == gid and q["category_id"] == cid]
    pool.sort(key=lambda q: q["granted_at"], reverse=True)
    for q in pool:
        if ev.usable_at(q, at):
            return q
    return None


# --------------------------------------------------------------- categories
def create_category(store, body, params):
    name = need(body, "name")
    cid = body.get("id") or store.next_id("cat")
    if cid in store.categories:
        raise DomainError(409, f"category {cid!r} already exists")
    cat = {"id": cid, "name": name, "version": 0,
           "equivalents": list(body.get("equivalents") or []), "steps": []}
    store.categories[cid] = cat
    store.log("category_created", category_id=cid)
    return 201, category_out(store, cat)


def list_categories(store, body, params):
    return 200, [category_out(store, c) for c in store.categories.values()]


def get_category(store, body, params):
    return 200, category_out(store, store.category(params["cid"]))


def set_curriculum(store, body, params):
    cid = params["cid"]
    cat = store.category(cid)
    steps = body.get("steps")
    if not isinstance(steps, list) or not steps:
        raise DomainError(400, "steps must be a non-empty list")
    equivalences = body.get("equivalents")
    if equivalences is not None:
        if not isinstance(equivalences, list):
            raise DomainError(400, "equivalents must be a list of station-id pairs")
        for pair in equivalences:
            if not (isinstance(pair, (list, tuple)) and len(pair) == 2):
                raise DomainError(400, "each equivalence must be a [station, station] pair")
            for sid in pair:
                if sid not in store.stations:
                    raise DomainError(400, f"equivalence names unknown station {sid!r}")
        cat["equivalents"] = [[a, b] for a, b in equivalences]
    ids = set()
    normalised = []
    for i, raw in enumerate(steps):
        step_id = raw.get("id") or f"{cid}-s{i + 1}"
        if step_id in ids:
            raise DomainError(400, f"duplicate step id {step_id!r}")
        ids.add(step_id)
        title = raw.get("title") or step_id
        cat_required = raw.get("required_category")
        if cat_required is not None and cat_required not in store.categories:
            raise DomainError(400, f"step {step_id} requires unknown category {cat_required!r}")
        duration = raw.get("duration_minutes")
        if duration is not None:
            if not isinstance(duration, int) or duration <= 0:
                raise DomainError(400, f"step {step_id}: duration_minutes must be a positive int")
        normalised.append({
            "id": step_id, "order": i + 1, "title": title,
            "category_id": cid,
            "required_category_id": cat_required or cid,
            "duration_minutes": duration or 30,
            "min_minutes": raw.get("min_minutes"),
            "max_minutes": raw.get("max_minutes"),
            "prerequisites": list(raw.get("prerequisites") or []),
        })
    known = {s["id"] for s in normalised}
    for s in normalised:
        for pre in s["prerequisites"]:
            if pre not in known:
                raise DomainError(400, f"step {s['id']} names unknown prerequisite {pre!r}")
    cat["version"] += 1
    cat["steps"] = normalised
    for s in normalised:
        s["step_id"] = s["id"]
        store.steps[s["id"]] = {**s, "category_id": cid}
    store.log("curriculum_published", category_id=cid, version=cat["version"],
              step_ids=[s["id"] for s in normalised])
    return 200, category_out(store, cat)


# ------------------------------------------------------------------- staff
def create_person(store, body, params):
    name = need(body, "name")
    pid = body.get("id") or store.next_id("person")
    if pid in store.students:
        raise DomainError(409, f"person {pid!r} already exists")
    p = {"id": pid, "name": name, "created_at": now().strftime("%Y-%m-%dT%H:%M:%SZ")}
    store.students[pid] = p
    store.log("person_created", person_id=pid)
    return 201, person_out(store, p)


def list_people(store, body, params):
    return 200, [person_out(store, p) for p in store.students.values()]


def get_person(store, body, params):
    pid = params["pid"]
    if pid not in store.students:
        raise DomainError(404, f"unknown person {pid!r}")
    return 200, {
        **person_out(store, store.students[pid]),
        "qualifications": [qual_out(store, q) for q in store.qualifications_of(pid)],
        "executions": [session_out(store, r) for r in store.sessions.values()
                       if r["student_id"] == pid],
    }


def create_guardian(store, body, params):
    gid = body.get("id") or store.next_id("guardian")
    if gid in store.guardians:
        raise DomainError(409, f"guardian {gid!r} already exists")
    # A learner may later take on supervising duties; that is the same person.
    existing = store.students.get(gid)
    if existing is not None:
        name = body.get("name") or existing["name"]
        created = existing["created_at"]
    else:
        name = need(body, "name")
        created = now().strftime("%Y-%m-%dT%H:%M:%SZ")
    g = {"id": gid, "name": name, "default_category_id": body.get("default_category"),
         "created_at": created}
    store.guardians[gid] = g
    store.log("guardian_created", guardian_id=gid)
    return 201, guardian_out(store, g)


def list_guardians(store, body, params):
    return 200, [guardian_out(store, g) for g in store.guardians.values()]


# -------------------------------------------------------------- stations
def create_station(store, body, params):
    sid = need(body, "id")
    name = need(body, "name")
    cid = need(body, "category")
    store.category(cid)
    risk = body.get("risk_level", "low")
    if risk not in ("low", "high"):
        raise DomainError(400, "risk_level must be 'low' or 'high'")
    st = {"id": sid, "name": name, "category_id": cid, "risk_level": risk,
          "active": bool(body.get("active", True))}
    store.stations[sid] = st
    store.log("station_created", station_id=sid, category_id=cid)
    return 201, station_out(st)


def list_stations(store, body, params):
    return 200, [station_out(s) for s in store.stations.values()]


# ------------------------------------------------------- sessions & records
def start_session(store, body, params):
    student = need(body, "student_id")
    store.student(student)
    step = store.step(need(body, "step_id"))
    station = store.station(need(body, "station_id"))
    guardian = need(body, "guardian_id")
    store.guardian(guardian)
    start = parse_dt(body.get("start") or fmt_dt(now()), "start")
    if station["category_id"] != step["category_id"]:
        raise DomainError(400, f"station {station['id']} is not in category {step['category_id']}")
    if station["risk_level"] != "low":
        raise DomainError(400, "only low-risk stations may be used for direct practice")
    _check_sequence(store, student, step)
    _check_costudent(store, student, start)
    _check_guardian_busy(store, guardian, start)
    _require_usable(store, guardian, step["required_category_id"], start,
                    f"guardian {guardian!r} cannot supervise {step['id']} at that time")
    rid = store.next_id("record")
    rec = {"id": rid, "student_id": student, "step_id": step["id"],
           "station_id": station["id"], "status": "scheduled",
           "segments": [{"guardian_id": guardian, "station_id": station["id"],
                         "start": start, "end": None}],
           "moves": [], "created_at": now().strftime("%Y-%m-%dT%H:%M:%SZ"),
           "closed_at": None}
    store.sessions[rid] = rec
    store.log("session_started", record_id=rid, student_id=student,
              step_id=step["id"], guardian_id=guardian)
    return 201, session_out(store, rec)


def _require_usable(store, gid, cid, at, prefix):
    q = usable_qualification(store, gid, cid, at)
    if q is None:
        held = qualification_of_category(store, gid, cid) if store.qualifications_of(gid) else None
        status = Evaluator(store).derived_status(held) if held else "not held"
        raise DomainError(409, f"{prefix} (qualification status: {status})")
    return q


def _check_costudent(store, student, at):
    for other in store.sessions.values():
        if other["student_id"] != student or other["status"] in ("completed", "aborted"):
            continue
        if other["segments"] and other["segments"][-1]["end"] is None:
            raise DomainError(409, "student already has an active execution")


def _check_sequence(store, student, step):
    for other in store.sessions.values():
        if other["student_id"] != student or other["status"] not in ("completed", "scheduled"):
            continue
        other_step = store.step(other["step_id"])
        if other_step["order"] > step["order"]:
            raise DomainError(409, "cannot schedule an earlier step after a later one")
        if other_step["order"] == step["order"] and other["status"] == "completed":
            raise DomainError(409, f"step {step['id']} was already completed")
    for pre in step.get("prerequisites") or []:
        done = [r for r in store.sessions.values()
                if r["student_id"] == student and r["step_id"] == pre and r["status"] == "completed"]
        if not done:
            raise DomainError(409, f"prerequisite {pre!r} is not completed")


def _check_guardian_busy(store, gid, start):
    """A guardian attends one learner at a time, whatever the equipment."""
    for other in store.sessions.values():
        if other["status"] == "aborted":
            continue
        for seg in other.get("segments") or []:
            if seg["guardian_id"] != gid:
                continue
            end = seg["end"]
            if end is None or end > start:
                raise DomainError(409, "guardian is already supervising another student then")


def switch_guardian(store, body, params):
    rec = _record(store, params["sid"])
    gid = need(body, "guardian_id")
    store.guardian(gid)
    at = parse_dt(body.get("at") or fmt_dt(now()), "at")
    active = rec["segments"][-1]
    if rec["status"] not in ("scheduled", "in_progress"):
        raise DomainError(409, "execution is not open")
    if at <= active["start"]:
        raise DomainError(400, "switch time must be after the current segment's start")
    step = store.step(rec["step_id"])
    _check_guardian_busy(store, gid, at)
    _require_usable(store, gid, step["required_category_id"], at,
                    f"guardian {gid!r} cannot take over {step['id']} at that time")
    active["end"] = at  # the outgoing supervisor's segment closes here
    rec["segments"].append({"guardian_id": gid, "station_id": rec["station_id"],
                            "start": at, "end": None})
    if rec["status"] == "scheduled":
        rec["status"] = "in_progress"
    store.log("guardian_switched", record_id=rec["id"], guardian_id=gid, at=fmt_dt(at))
    return 200, session_out(store, rec)


def move_session(store, body, params):
    rec = _record(store, params["sid"])
    target = store.station(need(body, "station_id"))
    at = parse_dt(body.get("at") or fmt_dt(now()), "at")
    if rec["status"] not in ("scheduled", "in_progress"):
        raise DomainError(409, "execution is not open")
    step = store.step(rec["step_id"])
    if step["id"] in store.executed_steps.get(rec["student_id"], {}):
        raise DomainError(409, "step has already been executed; a move is no longer allowed")
    if target["category_id"] != step["category_id"]:
        raise DomainError(400, "equivalent station must serve the same category")
    if rec["station_id"] == target["id"]:
        return 200, session_out(store, rec)
    if not equivalent(store, rec["station_id"], target["id"]):
        raise DomainError(409, f"station {target['id']} is not equivalent to {rec['station_id']}")
    rec["moves"].append({"from": rec["station_id"], "to": target["id"], "at": at})
    rec["station_id"] = target["id"]
    rec["segments"][-1]["station_id"] = target["id"]
    store.log("station_moved", record_id=rec["id"], to=target["id"], at=fmt_dt(at))
    return 200, session_out(store, rec)


def equivalent(store, a, b):
    cat = store.category(store.station(a)["category_id"])
    pairs = cat.get("equivalents") or []
    return [a, b] in pairs or [b, a] in pairs


def finish_session(store, body, params):
    rec = _record(store, params["sid"])
    end = parse_dt(body.get("end") or fmt_dt(now()), "end")
    if rec["status"] in ("completed", "aborted"):
        raise DomainError(409, "execution is already closed")
    active = rec["segments"][-1]
    if end <= active["start"]:
        raise DomainError(400, "end must be after the active segment's start")
    step = store.step(rec["step_id"])
    total = _total_minutes(rec, end)
    lo = step.get("min_minutes") or step["duration_minutes"]
    hi = step.get("max_minutes")
    if total < lo or (hi is not None and total > hi):
        raise DomainError(409, f"practical duration {total} min is outside the required band")
    if body.get("check_qualification") is not False:
        gid = active["guardian_id"]
        if usable_qualification(store, gid, step["required_category_id"], end) is None:
            raise DomainError(409, f"guardian {gid!r} held no usable qualification at completion")
    for seg in rec["segments"]:
        if seg["end"] is None:
            seg["end"] = end
    rec["status"] = "completed"
    executed = store.executed_steps.setdefault(rec["student_id"], {})
    executed[rec["step_id"]] = rec["id"]
    rec["closed_at"] = now().strftime("%Y-%m-%dT%H:%M:%SZ")
    store.log("session_completed", record_id=rec["id"], end=fmt_dt(end))
    return 200, session_out(store, rec)


def _total_minutes(rec, end):
    """Sum of every segment, treating the last one as running to `end`."""
    total = 0.0
    for i, seg in enumerate(rec["segments"]):
        stop = end if (i == len(rec["segments"]) - 1 or seg["end"] is None) else seg["end"]
        total += (stop - seg["start"]).total_seconds() / 60
    return total


def abort_session(store, body, params):
    rec = _record(store, params["sid"])
    if rec["status"] in ("completed", "aborted"):
        raise DomainError(409, "execution is already closed")
    rec["status"] = "aborted"
    rec["closed_at"] = now().strftime("%Y-%m-%dT%H:%M:%SZ")
    rec["abort_reason"] = body.get("reason")
    store.log("session_aborted", record_id=rec["id"], reason=body.get("reason"))
    return 200, session_out(store, rec)


def list_sessions(store, body, params):
    return 200, [session_out(store, r) for r in store.sessions.values()]


def get_session(store, body, params):
    return 200, session_out(store, _record(store, params["sid"]))


def _record(store, rid):
    rec = store.sessions.get(rid)
    if not rec:
        raise DomainError(404, f"unknown record {rid!r}")
    return rec


# ------------------------------------------------------------------ evidence
def add_evidence(store, body, params):
    rec = _record(store, params["rid"])
    witness = need(body, "witness_id")
    store.guardian(witness)
    start = parse_dt(need(body, "start"), "start")
    end = parse_dt(need(body, "end"), "end")
    if end <= start:
        raise DomainError(400, "end must be after start")
    statement = need(body, "statement")
    status = "pending"
    problem = _confirmation_problem(store, {
        "record_id": rec["id"], "witness_id": witness, "start": start,
        "end": end, "present": body.get("present") is True, "status": "confirmed"})
    if problem:
        raise DomainError(409, f"second witness cannot attest: {problem}")
    if body.get("confirm", False):
        status = "confirmed"
    ev = {
        "id": store.next_id("ev"), "record_id": rec["id"], "witness_id": witness,
        "start": start, "end": end, "statement": statement,
        "present": body.get("present") is True,
        "status": status,
        "created_at": now().strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    store.evidence[ev["id"]] = ev
    store.log("evidence_submitted", evidence_id=ev["id"], record_id=rec["id"],
              witness_id=witness)
    return 201, _evidence_out(ev)


def _evidence_out(ev):
    return {"id": ev["id"], "record_id": ev["record_id"], "witness_id": ev["witness_id"],
            "start": fmt_dt(ev["start"]), "end": fmt_dt(ev["end"]),
            "present": ev["present"], "status": ev["status"],
            "statement": ev["statement"]}


def _confirmation_problem(store, conf):
    record = _record(store, conf["record_id"])
    step = store.step(record["step_id"])
    return Evaluator(store).confirmation_problem(conf, record, step)


def list_evidence(store, body, params):
    _record(store, params["rid"])
    return 200, [_evidence_out(e) for e in store.evidence.values()
                 if e["record_id"] == params["rid"]]


def confirm_evidence(store, body, params):
    eid = params["eid"]
    ev = store.evidence.get(eid)
    if not ev:
        raise DomainError(404, f"unknown evidence {eid!r}")
    if ev["status"] != "pending":
        raise DomainError(409, f"evidence is already {ev['status']}")
    problem = _confirmation_problem(store, {**ev, "status": "confirmed"})
    if problem:
        raise DomainError(409, f"confirmation rejected: {problem}")
    ev["status"] = "confirmed"
    store.log("evidence_confirmed", evidence_id=eid)
    return 200, _evidence_out(ev)


def reject_evidence(store, body, params):
    ev = store.evidence.get(params["eid"])
    if not ev:
        raise DomainError(404, "unknown evidence")
    if ev["status"] == "rejected":
        raise DomainError(409, "evidence is already rejected")
    ev["status"] = "rejected"
    store.log("evidence_rejected", evidence_id=ev["id"], reason=body.get("reason"))
    return 200, _evidence_out(ev)


# ------------------------------------------------------------ qualifications
def issue_qualification(store, body, params):
    gid = params["gid"]
    store.guardian(gid)
    cid = need(body, "category_id")
    store.category(cid)
    for q in store.qualifications_of(gid):
        if q["category_id"] == cid and Evaluator(store).derived_status(q) in ("valid", "suspended"):
            raise DomainError(409, f"guardian already holds a qualification for {cid}")
    q = quals.issue(store, gid, cid)
    quals.cascade(store)
    store.log("qualification_issued", qualification_id=q["id"], guardian_id=gid,
              category_id=cid)
    return 201, qual_out(store, q)


def list_qualifications(store, body, params):
    store.guardian(params["gid"])
    return 200, [qual_out(store, q) for q in store.qualifications_of(params["gid"])]


def get_qualification(store, body, params):
    return 200, qual_out(store, store.qualification(params["qid"]))


def _status_event(store, q, to, reason):
    store.seq += 1
    q["status_events"].append({"at": now(), "to": to, "reason": reason, "seq": store.seq})


def suspend_qualification(store, body, params):
    q = store.qualification(params["qid"])
    if Evaluator(store).event_status(q) != "valid":
        raise DomainError(409, f"qualification is {Evaluator(store).event_status(q)}")
    reason = need(body, "reason")
    _status_event(store, q, "suspended", reason)
    store.log("qualification_suspended", qualification_id=q["id"], reason=reason)
    return 200, qual_out(store, q)


def reinstate_qualification(store, body, params):
    q = store.qualification(params["qid"])
    ev_before = Evaluator(store)
    if ev_before.event_status(q) != "suspended":
        raise DomainError(409, "only a suspended qualification can be reinstated here")
    if not ev_before.basis_holds(q, (q["id"],)):
        raise DomainError(409, "basis no longer valid; use reinstate-previously-invalid")
    _status_event(store, q, "valid", body.get("reason") or "reinstated")
    store.log("qualification_reinstated", qualification_id=q["id"])
    return 200, qual_out(store, q)


def invalidate_qualification(store, body, params):
    """Retroactively void a qualification from its original grant date."""
    q = store.qualification(params["qid"])
    reason = need(body, "reason")
    since = parse_dt(body.get("since") or fmt_dt(q["granted_at"]), "since")
    if since < q["granted_at"]:
        raise DomainError(400, "invalidation cannot predate the grant")
    _status_event(store, q, "voided", reason)
    q["invalidated_from"] = since
    q["status"] = "voided"
    # Retroactive events are replayed from the grant date, so add an event
    # pinned at the grant instant and re-anchor the live one.
    q["status_events"] = [e for e in q["status_events"]
                          if not (e["to"] == "voided" and e.get("reason") == reason)]
    store.seq += 1
    q["status_events"].append({"at": since, "to": "voided", "reason": reason,
                               "seq": store.seq})
    store.log("qualification_invalidated", qualification_id=q["id"],
              since=fmt_dt(since), reason=reason)
    affected = quals.cascade(store)
    return 200, {**qual_out(store, q), "cascaded": affected}


def reinstate_invalid(store, body, params):
    """Re-derive validity after repair work; may not resurrect a voided grant."""
    q = store.qualification(params["qid"])
    if q.get("invalidated_from"):
        raise DomainError(409, "a qualification void from its grant cannot be restored; "
                               "issue a new qualification instead")
    ev = Evaluator(store)
    if ev.derived_status(q) != "challenged":
        raise DomainError(409, "qualification is not challenged")
    if not ev.basis_holds(q, (q["id"],), _check_rests_on=False):
        raise DomainError(409, "supporting executions still lack valid proof")
    # The repair replaces the evidence basis; record what now supports it.
    q["support"] = sorted(quals.recompute_support(store, q, exclude=(q["id"],)))
    _status_event(store, q, "valid", body.get("reason") or "restored after repair")
    q["revoked_reason"] = None
    store.log("qualification_restored", qualification_id=q["id"])
    return 200, qual_out(store, q)


# ------------------------------------------------------------------- trace
def trace_qualification(store, body, params):
    q = store.qualification(params["qid"])
    return 200, build_trace(store, q, _seen=set())


def build_trace(store, q, _seen=None):
    """Full evidence tree for one qualification, recursively through its support."""
    if _seen is None:
        _seen = set()
    steps = quals.ordered_steps(store, q["category_id"])
    ev = Evaluator(store)
    records = q.get("records") or {}
    nodes = []
    for step in steps:
        rid = records.get(step["step_id"])
        if not rid:
            nodes.append({"step_id": step["step_id"], "order": step["order"], "record_id": None,
                          "valid": False, "reason": "step has no recorded execution"})
            continue
        rec = store.sessions.get(rid)
        if not rec:
            nodes.append({"step_id": step["step_id"], "record_id": rid,
                          "valid": False, "reason": "record missing"})
            continue
        out = ev.record_evidence(rec)
        nodes.append({
            "step_id": step["step_id"], "order": step["order"], "title": step["title"],
            "record_id": rid, "valid": out["valid"],
            "segments": out["segments"], "problems": out["problems"],
        })
    extra = [r for r in store.sessions.values()
             if r["student_id"] == q["person_id"] and r["status"] == "completed"
             and r["step_id"] not in records]
    node = {
        "qualification_id": q["id"], "guardian_id": q["guardian_id"],
        "category_id": q["category_id"],
        "status": ev.derived_status(q),
        "event_status": ev.event_status(q),
        "suspect": bool(q.get("suspect")),
        "valid_from": fmt_dt(q["granted_at"]),
        "steps": nodes,
        "unused_executions": [r["id"] for r in extra],
        "support": q.get("support") or [],
        "events": [{"at": fmt_dt(e["at"]), "to": e["to"], "reason": e.get("reason")}
                   for e in sorted(q.get("status_events") or [], key=lambda e: (e["at"], e.get("seq", 0)))],
        "dependents": sorted(quals.dependents(store, q["id"])),
        "windows": [[fmt_dt(a), fmt_dt(b)] for a, b in ev.windows(q)],
    }
    _seen.add(q["id"])
    node["rests_on"] = [
        build_trace(store, store.qualifications[qid], _seen)
        for qid in (q.get("support") or [])
        if qid in store.qualifications and qid not in _seen
    ]
    return node


# ------------------------------------------------------------------ admin
def reverify(store, body, params):
    changed = quals.cascade(store)
    store.log("reverify", changed=changed)
    return 200, {"changed": changed,
                 "qualifications": [qual_out(store, q) for q in store.qualifications.values()]}


def list_audit(store, body, params):
    return 200, store.audit

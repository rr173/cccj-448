"""Retroactive invalidation, suspension scope, and repair by second witness."""
import unittest

from tests.helpers import Base, setup_world, make_people, make_guardians, run_step, seed_root


class TestRevocation(Base):
    def _world(self, steps=3):
        setup_world(self.c, steps=steps)
        make_people(self.c, "learner", "helper")
        make_guardians(self.c, "tea")
        seed_root(self.c, self.srv.store, "tea")

    def test_suspension_only_hits_later_supervision(self):
        self._world()
        run_step(self.c, "learner", "tea", "a1", "2026-01-01T09:00:00Z", "2026-01-01T09:30:00Z")
        _, q = self.c.post("/guardians/tea/qualifications", {"category_id": "cat-A"})
        # tea already seeded -> no second issuance expected
        # suspend, then a later step is attempted
        tea_q = [x for x in self.srv.store.qualifications.values()
                 if x["person_id"] == "tea"][0]
        self.c.post(f"/qualifications/{tea_q['id']}/suspend",
                    {"reason": "lapse"}, 200)
        # earlier execution still counts
        _, trace = self.c.get(f"/trace/{tea_q['id']}", 200)
        self.c.post("/sessions", {"student_id": "learner", "step_id": "a2",
                                  "station_id": "st-low", "guardian_id": "tea",
                                  "start": "2027-01-02T09:00:00Z"}, 409)

    def test_retroactive_invalidation_rechecks_each_segment(self):
        self._world()
        r1 = run_step(self.c, "learner", "tea", "a1",
                      "2026-01-01T09:00:00Z", "2026-01-01T09:30:00Z")
        tea_q = [x for x in self.srv.store.qualifications.values()
                 if x["person_id"] == "tea"][0]
        _, res = self.c.post(f"/qualifications/{tea_q['id']}/invalidate",
                             {"reason": "credential never granted"}, 200)
        _, ev = self.c.get(f"/records/{r1}/evidence", 200)
        _, trace = self.c.get(f"/qualifications/{tea_q['id']}", 200)
        self.assertEqual(trace["event_status"], "voided")
        # learner's qualification, if any, must not rest on the void record
        for q in self.srv.store.qualifications.values():
            if q["person_id"] == "learner":
                self.assertNotIn(tea_q["id"], q.get("support") or [])

    def test_second_witness_repairs_a_gap(self):
        self._world()
        # tea's credential is voided from 09:20, so the tail needs a second witness
        _, s = self.c.post("/sessions", {"student_id": "learner", "step_id": "a1",
                                         "station_id": "st-low", "guardian_id": "tea",
                                         "start": "2026-01-01T09:00:00Z"}, 201)
        self.c.post(f"/sessions/{s['id']}/move",
                    {"station_id": "st-low2", "at": "2026-01-01T09:15:00Z"}, 200)
        # helper is qualified for cat-A and was present 09:20-10:00
        make_guardians(self.c, "helper")
        seed_root(self.c, self.srv.store, "helper", granted="2026-01-01T08:00:00Z")
        self.c.post(f"/sessions/{s['id']}/finish", {"end": "2026-01-01T10:00:00Z"}, 200)
        tea_q = [x for x in self.srv.store.qualifications.values()
                 if x["person_id"] == "tea"][0]
        self.c.post(f"/qualifications/{tea_q['id']}/invalidate",
                    {"reason": "never granted", "since": "2026-01-01T09:20:00Z"}, 200)
        rid = s["id"]
        _, e = self.c.post(f"/records/{rid}/evidence",
                           {"witness_id": "helper", "start": "2026-01-01T09:20:00Z",
                            "end": "2026-01-01T10:00:00Z", "present": True,
                            "statement": "I watched the whole tail"}, 201)
        self.c.post(f"/evidence/{e['id']}/confirm", {}, 200)
        _, ev = self.c.get(f"/records/{rid}/evidence", 200)
        # the record is repaired
        from app.evaluate import Evaluator
        out = Evaluator(self.srv.store).record_evidence(self.srv.store.sessions[rid])
        self.assertTrue(out["valid"])

    def test_witness_must_not_be_supervising_someone_else(self):
        self._world()
        make_guardians(self.c, "helper")
        seed_root(self.c, self.srv.store, "helper", granted="2026-01-01T08:00:00Z")
        make_people(self.c, "other")
        run_step(self.c, "other", "helper", "a1", "2026-01-01T09:00:00Z", "2026-01-01T09:30:00Z")
        _, s = self.c.post("/sessions", {"student_id": "learner", "step_id": "a1",
                                         "station_id": "st-low", "guardian_id": "tea",
                                         "start": "2026-01-01T10:00:00Z"}, 201)
        self.c.post(f"/sessions/{s['id']}/finish", {"end": "2026-01-01T10:30:00Z"}, 200)
        _, e = self.c.post(f"/records/{s['id']}/evidence",
                           {"witness_id": "helper", "start": "2026-01-01T09:00:00Z",
                            "end": "2026-01-01T09:30:00Z", "present": True,
                            "statement": "also there"}, 409)

    def test_later_qualification_cannot_backfill(self):
        self._world()
        make_guardians(self.c, "late")
        # late only qualified from 2026-02-01
        seed_root(self.c, self.srv.store, "late", granted="2026-02-01T00:00:00Z")
        _, s = self.c.post("/sessions", {"student_id": "learner", "step_id": "a1",
                                         "station_id": "st-low", "guardian_id": "tea",
                                         "start": "2026-01-01T09:00:00Z"}, 201)
        self.c.post(f"/sessions/{s['id']}/finish", {"end": "2026-01-01T10:00:00Z"}, 200)
        tea_q = [x for x in self.srv.store.qualifications.values()
                 if x["person_id"] == "tea"][0]
        self.c.post(f"/qualifications/{tea_q['id']}/invalidate", {"reason": "void"}, 200)
        _, e = self.c.post(f"/records/{s['id']}/evidence",
                           {"witness_id": "late", "start": "2026-01-01T09:00:00Z",
                            "end": "2026-01-01T10:00:00Z", "present": True,
                            "statement": "trust me"}, 409)


class TestCircularity(Base):
    def test_circular_support_cannot_bootstrap(self):
        setup_world(self.c, steps=3)
        make_people(self.c, "p", "q")
        make_guardians(self.c, "ga", "gb")
        seed_root(self.c, self.srv.store, "ga")
        self.srv.store.qualifications  # ga holds the only root credential
        # p is witnessed by ga; q is witnessed by ga too.  If each then
        # witnesses the other's remaining steps and both are claimed to rest
        # only on each other, the loop must collapse.
        for step, s0 in (("a1", "09:00"), ("a2", "10:00"), ("a3", "11:00")):
            run_step(self.c, "p", "ga", step,
                     f"2026-01-01T{s0}:00Z", f"2026-01-01T{s0.replace(':00',':30')}:00Z")
        _, qa = self.c.post("/guardians/p/qualifications", {"category_id": "cat-A"}, 201)
        # reroute qa's support onto a credential that only rests on qa itself
        self.srv.store.qualifications[qa["id"]]["support"] = ["qual-loop"]
        self.srv.store.qualifications["qual-loop"] = {
            "id": "qual-loop", "guardian_id": "gb", "person_id": "gb",
            "category_id": "cat-A", "status": "valid",
            "granted_at": self.srv.store.qualifications[qa["id"]]["granted_at"],
            "created_at": "2026-01-01T11:00:00Z",
            "support": [qa["id"]], "records": {}, "status_events": [],
            "suspect": False, "checks": [], "revoked_reason": None,
        }
        self.srv.store.seq += 1
        _, res = self.c.post("/reverify", {}, 200)
        st = {q["id"]: q["status"] for q in res["qualifications"]}
        self.assertEqual(st["qual-loop"], "challenged")
        self.assertEqual(st[qa["id"]], "challenged")


if __name__ == "__main__":
    unittest.main()

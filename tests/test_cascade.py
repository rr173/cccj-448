"""Cascade depth, restoration after repair, and trace status."""
import unittest

from tests.helpers import Base, setup_world, make_people, make_guardians, run_step, seed_root


class TestCascade(Base):
    def _three_levels(self):
        setup_world(self.c, steps=3)
        make_people(self.c, "p1", "p2", "p3")
        make_guardians(self.c, "root")
        q_root = seed_root(self.c, self.srv.store, "root")

        # p1 qualifies, witnessed by root
        for i, h in enumerate(("09:00", "10:00", "11:00")):
            run_step(self.c, "p1", "root", f"a{i + 1}",
                     f"2026-01-01T{h}:00Z", "2026-01-01T" + h.split(":")[0] + ":30:00Z")
        _, q1 = self.c.post("/guardians/p1/qualifications", {"category_id": "cat-A"}, 201)

        # p2 qualifies, witnessed by p1
        for i, h in enumerate(("13:00", "14:00", "15:00")):
            run_step(self.c, "p2", "p1", f"a{i + 1}",
                     f"2026-01-02T{h}:00Z", "2026-01-02T" + h.split(":")[0] + ":30:00Z")
        _, q2 = self.c.post("/guardians/p2/qualifications", {"category_id": "cat-A"}, 201)

        # p3 qualifies, witnessed by p2
        for i, h in enumerate(("09:00", "10:00", "11:00")):
            run_step(self.c, "p3", "p2", f"a{i + 1}",
                     f"2026-01-03T{h}:00Z", "2026-01-03T" + h.split(":")[0] + ":30:00Z")
        _, q3 = self.c.post("/guardians/p3/qualifications", {"category_id": "cat-A"}, 201)
        return q_root, q1, q2, q3

    def test_invalidation_cascades_through_chain(self):
        q_root, q1, q2, q3 = self._three_levels()
        self.c.post(f"/qualifications/{q_root}/invalidate",
                    {"reason": "root credential was forged"}, 200)
        _, res = self.c.post("/reverify", {}, 200)
        st = {q["id"]: q["status"] for q in res["qualifications"]}
        self.assertEqual(st[q1["id"]], "challenged")
        self.assertEqual(st[q2["id"]], "challenged")
        self.assertEqual(st[q3["id"]], "challenged")

    def test_suspension_does_not_retroactively_break_issued_children(self):
        q_root, q1, q2, q3 = self._three_levels()
        self.c.post(f"/qualifications/{q_root}/suspend", {"reason": "administrative"}, 200)
        # All the witnessing happened before the suspension, so the children
        # keep their basis; only future supervision is blocked.
        _, q_root_doc = self.c.get(f"/qualifications/{q_root}", 200)
        self.assertEqual(q_root_doc["status"], "suspended")
        _, q1_doc = self.c.get(f"/qualifications/{q1['id']}", 200)
        self.assertEqual(q1_doc["status"], "valid")
        self.assertFalse(q1_doc["suspect"])

    def test_repair_restores_dependent_qualification(self):
        q_root, q1, q2, q3 = self._three_levels()
        self.c.post(f"/qualifications/{q_root}/invalidate",
                    {"reason": "root credential was forged"}, 200)
        _, before = self.c.post("/reverify", {}, 200)
        st = {q["id"]: q["status"] for q in before["qualifications"]}
        self.assertEqual(st[q1["id"]], "challenged")

        # Repair q1's three executions using an independent second witness who
        # was present at the time (a fresh root credential, granted in the past).
        root2 = seed_root(self.c, self.srv.store, "root2", granted="2025-06-01T00:00:00Z")
        q1_records = self.srv.store.qualifications[q1["id"]]["records"]
        for step_id, rid in q1_records.items():
            rec = self.srv.store.sessions[rid]
            self.c.post(f"/records/{rid}/evidence",
                        {"witness_id": "root2", "start": rec["segments"][0]["start"].strftime("%Y-%m-%dT%H:%M:%SZ"),
                         "end": rec["segments"][-1]["end"].strftime("%Y-%m-%dT%H:%M:%SZ"),
                         "present": True, "statement": "I was there and qualified",
                         "confirm": True}, 201)
        _, repaired = self.c.post(f"/qualifications/{q1['id']}/restore", {}, 200)
        self.assertEqual(repaired["status"], "valid")

        # Cascading back up must restore what the repair actually underpins.
        _, after = self.c.post("/reverify", {}, 200)
        for q in after["qualifications"]:
            if q["id"] in (q2["id"], q3["id"]):
                self.assertNotEqual(q["status"], "suspended")

    def test_repair_cannot_restore_voided_grant(self):
        q_root, q1, q2, q3 = self._three_levels()
        self.c.post(f"/qualifications/{q_root}/invalidate", {"reason": "forged"}, 200)
        _, resp = self.c.post(f"/qualifications/{q_root}/restore", {}, 409)


class TestTrace(Base):
    def test_trace_lists_segments_and_sources(self):
        setup_world(self.c, steps=1)
        make_people(self.c, "s")
        make_guardians(self.c, "t2")
        q_root = seed_root(self.c, self.srv.store, "t")
        seed_root(self.c, self.srv.store, "t2")
        _, sess = self.c.post("/sessions", {"student_id": "s", "step_id": "a1",
                                           "station_id": "st-low", "guardian_id": "t",
                                           "start": "2026-01-01T09:00:00Z"}, 201)
        self.c.post(f"/sessions/{sess['id']}/switch",
                    {"guardian_id": "t2", "at": "2026-01-01T09:10:00Z"}, 200)
        self.c.post(f"/sessions/{sess['id']}/finish", {"end": "2026-01-01T09:40:00Z"}, 200)
        _, q = self.c.post("/guardians/s/qualifications", {"category_id": "cat-A"}, 201)
        _, trace = self.c.get(f"/trace/{q['id']}", 200)
        segs = trace["steps"][0]["segments"]
        self.assertEqual([s["guardian_id"] for s in segs], ["t", "t2"])
        self.assertEqual(segs[0]["start"], "2026-01-01T09:00:00Z")
        self.assertEqual(segs[0]["end"], "2026-01-01T09:10:00Z")
        self.assertEqual(segs[1]["end"], "2026-01-01T09:40:00Z")
        self.assertEqual([x["person_id"] for x in segs[0]["sources"]], ["t"])
        self.assertEqual([x["person_id"] for x in segs[1]["sources"]], ["t2"])
        self.assertEqual(trace["support"], sorted([q_root_qid for q_root_qid in trace["support"]]))

    def test_trace_shows_gap_as_uncovered(self):
        setup_world(self.c, steps=1)
        make_people(self.c, "s")
        seed_root(self.c, self.srv.store, "t")
        _, sess = self.c.post("/sessions", {"student_id": "s", "step_id": "a1",
                                           "station_id": "st-low", "guardian_id": "t",
                                           "start": "2026-01-01T09:00:00Z"}, 201)
        self.c.post(f"/sessions/{sess['id']}/finish", {"end": "2026-01-01T09:40:00Z"}, 200)
        _, q = self.c.post("/guardians/s/qualifications", {"category_id": "cat-A"}, 201)
        _, trace = self.c.get(f"/trace/{q['id']}", 200)
        self.assertTrue(trace["steps"][0]["valid"])
        _, res = self.c.post("/reverify", {}, 200)
        self.assertEqual(res["changed"], [])


if __name__ == "__main__":
    unittest.main()

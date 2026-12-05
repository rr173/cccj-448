"""Two witnesses can never manufacture a qualification out of thin air."""
import unittest

from tests.helpers import Base, setup_world, make_people, make_guardians, run_step, seed_root


class TestMutualWitnessing(Base):
    def test_two_unqualified_people_cannot_certify_each_other(self):
        setup_world(self.c, steps=2)
        make_people(self.c, "x", "y")
        # neither holds a qualification
        for step, h in (("a1", 9), ("a2", 10)):
            self.c.post("/sessions", {"student_id": "x", "step_id": step,
                                      "station_id": "st-low", "guardian_id": "y",
                                      "start": f"2026-01-01T{h:02d}:00:00Z"}, 409)
        # fabricate completed records directly, as if an offline log were loaded
        from app.util import parse_dt
        for step, h in (("a1", 9), ("a2", 10)):
            rid = self.srv.store.next_id("record")
            self.srv.store.sessions[rid] = {
                "id": rid, "student_id": "x", "step_id": step,
                "station_id": "st-low", "status": "completed",
                "segments": [{"guardian_id": "y", "station_id": "st-low",
                              "start": parse_dt(f"2026-01-01T{h:02d}:00:00Z"),
                              "end": parse_dt(f"2026-01-01T{h:02d}:30:00Z")}],
                "moves": [], "created_at": "2026-01-01T11:00:00Z", "closed_at": None,
            }
        _, resp = self.c.post("/guardians/x/qualifications", {"category_id": "cat-A"}, 409)
        self.assertIn("not every step", resp["error"])

    def test_second_witness_must_hold_it_themselves(self):
        setup_world(self.c, steps=1)
        make_people(self.c, "student")
        make_guardians(self.c, "supervisor", "rookie")
        seed_root(self.c, self.srv.store, "supervisor")
        # rookie has no cat-A qualification
        _, sess = self.c.post("/sessions", {"student_id": "student", "step_id": "a1",
                                           "station_id": "st-low", "guardian_id": "supervisor",
                                           "start": "2026-01-01T09:00:00Z"}, 201)
        self.c.post(f"/records/{sess['id']}/evidence",
                    {"witness_id": "rookie", "start": "2026-01-01T09:00:00Z",
                     "end": "2026-01-01T09:30:00Z", "present": True,
                     "statement": "I was there"}, 409)

    def test_witness_also_serving_as_student_of_own_record(self):
        setup_world(self.c, steps=1)
        make_people(self.c, "student")
        seed_root(self.c, self.srv.store, "supervisor")
        make_guardians(self.c, "student")  # the learner now also supervises
        _, sess = self.c.post("/sessions", {"student_id": "student", "step_id": "a1",
                                           "station_id": "st-low", "guardian_id": "supervisor",
                                           "start": "2026-01-01T09:00:00Z"}, 201)
        self.c.post(f"/records/{sess['id']}/evidence",
                    {"witness_id": "student", "start": "2026-01-01T09:00:00Z",
                     "end": "2026-01-01T09:30:00Z", "present": True,
                     "statement": "self"}, 409)


if __name__ == "__main__":
    unittest.main()

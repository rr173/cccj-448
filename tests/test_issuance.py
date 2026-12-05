"""Issuance, ordering, and basic isolation rules."""
import unittest

from tests.helpers import Base, setup_world, make_people, make_guardians, run_step, seed_root


class TestIssuance(Base):
    def test_requires_all_steps_in_order(self):
        setup_world(self.c, steps=3)
        make_people(self.c, "alice")
        make_guardians(self.c, "tea")
        seed_root(self.c, self.srv.store, "tea")

        run_step(self.c, "alice", "tea", "a1", "2026-01-01T09:00:00Z", "2026-01-01T09:30:00Z")
        run_step(self.c, "alice", "tea", "a2", "2026-01-01T10:00:00Z", "2026-01-01T10:30:00Z")
        # only two of three steps -> refused
        st, body = self.c.post("/guardians/alice/qualifications", {"category_id": "cat-A"}, 409)
        self.assertIn("not every step", body["error"])

        run_step(self.c, "alice", "tea", "a3", "2026-01-01T11:00:00Z", "2026-01-01T11:30:00Z")
        st, q = self.c.post("/guardians/alice/qualifications", {"category_id": "cat-A"}, 201)
        self.assertEqual(q["status"], "valid")
        self.assertTrue(all(n["valid"] for n in
                            self.c.get(f"/trace/{q['id']}", 200)[1]["steps"]))

    def test_out_of_order_execution_blocks_issuance(self):
        setup_world(self.c, steps=3)
        make_people(self.c, "bob")
        make_guardians(self.c, "tea")
        seed_root(self.c, self.srv.store, "tea")
        run_step(self.c, "bob", "tea", "a2", "2026-01-01T09:00:00Z", "2026-01-01T09:30:00Z", )
        # a1 attempted later is refused at scheduling time
        self.c.post("/sessions", {"student_id": "bob", "step_id": "a1",
                                  "station_id": "st-low", "guardian_id": "tea",
                                  "start": "2026-01-01T10:00:00Z"}, 409)

    def test_station_must_serve_category_and_low_risk(self):
        setup_world(self.c, steps=1)
        make_people(self.c, "cara")
        make_guardians(self.c, "tea")
        seed_root(self.c, self.srv.store, "tea")
        self.c.post("/sessions", {"student_id": "cara", "step_id": "a1",
                                  "station_id": "st-high", "guardian_id": "tea",
                                  "start": "2026-01-01T09:00:00Z"}, 400)

    def test_guardian_needs_qualification(self):
        setup_world(self.c, steps=1)
        make_people(self.c, "dan")
        make_guardians(self.c, "nobody")
        self.c.post("/sessions", {"student_id": "dan", "step_id": "a1",
                                  "station_id": "st-low", "guardian_id": "nobody",
                                  "start": "2026-01-01T09:00:00Z"}, 409)


if __name__ == "__main__":
    unittest.main()

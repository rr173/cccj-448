"""Guardian switching, station moves, exclusivity, and duration checks."""
import unittest

from tests.helpers import Base, setup_world, make_people, make_guardians, run_step, seed_root


class TestSessions(Base):
    def _world(self):
        setup_world(self.c, steps=1)
        make_people(self.c, "stu", "other")
        make_guardians(self.c, "g1", "g2")
        seed_root(self.c, self.srv.store, "g1")
        seed_root(self.c, self.srv.store, "g2")

    def test_guardian_may_hand_over_midway(self):
        self._world()
        _, s = self.c.post("/sessions", {"student_id": "stu", "step_id": "a1",
                                         "station_id": "st-low", "guardian_id": "g1",
                                         "start": "2026-01-01T09:00:00Z"}, 201)
        self.c.post(f"/sessions/{s['id']}/switch",
                    {"guardian_id": "g2", "at": "2026-01-01T09:20:00Z"}, 200)
        _, done = self.c.post(f"/sessions/{s['id']}/finish",
                              {"end": "2026-01-01T10:00:00Z"}, 200)
        self.assertEqual([x["guardian_id"] for x in done["segments"]], ["g1", "g2"])

    def test_one_guardian_per_student_even_with_free_equipment(self):
        self._world()
        _, a = self.c.post("/sessions", {"student_id": "stu", "step_id": "a1",
                                         "station_id": "st-low", "guardian_id": "g1",
                                         "start": "2026-01-01T09:00:00Z"}, 201)
        _, b = self.c.post("/sessions", {"student_id": "other", "step_id": "a1",
                                         "station_id": "st-low2", "guardian_id": "g1",
                                         "start": "2026-01-01T09:10:00Z"}, 409)

    def test_student_cannot_run_two_sessions(self):
        self._world()
        self.c.post("/sessions", {"student_id": "stu", "step_id": "a1",
                                  "station_id": "st-low", "guardian_id": "g1",
                                  "start": "2026-01-01T09:00:00Z"}, 201)
        self.c.post("/sessions", {"student_id": "stu", "step_id": "a1",
                                  "station_id": "st-low2", "guardian_id": "g2",
                                  "start": "2026-01-01T09:05:00Z"}, 409)

    def test_move_before_work_keeps_history(self):
        self._world()
        _, s = self.c.post("/sessions", {"student_id": "stu", "step_id": "a1",
                                         "station_id": "st-low", "guardian_id": "g1",
                                         "start": "2026-01-01T09:00:00Z"}, 201)
        _, moved = self.c.post(f"/sessions/{s['id']}/move",
                               {"station_id": "st-low2", "at": "2026-01-01T09:05:00Z"}, 200)
        self.assertEqual(moved["station_id"], "st-low2")
        self.assertEqual(len(moved["moves"]), 1)
        # original start still intact -- move must not rewrite the record
        self.assertEqual(moved["segments"][0]["start"], "2026-01-01T09:00:00Z")

    def test_move_after_work_is_refused(self):
        self._world()
        _, s = self.c.post("/sessions", {"student_id": "stu", "step_id": "a1",
                                         "station_id": "st-low", "guardian_id": "g1",
                                         "start": "2026-01-01T09:00:00Z"}, 201)
        self.c.post(f"/sessions/{s['id']}/finish", {"end": "2026-01-01T09:40:00Z"}, 200)
        self.c.post(f"/sessions/{s['id']}/move",
                    {"station_id": "st-low2", "at": "2026-01-01T09:45:00Z"}, 409)

    def test_non_equivalent_move_refused(self):
        self._world()
        self.c.post("/stations", {"id": "st-far", "name": "Far", "category": "cat-B"}, 201)
        _, s = self.c.post("/sessions", {"student_id": "stu", "step_id": "a1",
                                         "station_id": "st-low", "guardian_id": "g1",
                                         "start": "2026-01-01T09:00:00Z"}, 201)
        self.c.post(f"/sessions/{s['id']}/move",
                    {"station_id": "st-far", "at": "2026-01-01T09:05:00Z"}, 400)

    def test_short_duration_refused(self):
        self._world()
        _, s = self.c.post("/sessions", {"student_id": "stu", "step_id": "a1",
                                         "station_id": "st-low", "guardian_id": "g1",
                                         "start": "2026-01-01T09:00:00Z"}, 201)
        self.c.post(f"/sessions/{s['id']}/finish", {"end": "2026-01-01T09:10:00Z"}, 409)


if __name__ == "__main__":
    unittest.main()

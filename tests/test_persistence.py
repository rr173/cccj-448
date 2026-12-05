"""Restart, persistence, and admin-surface checks."""
import json
import os
import tempfile
import threading
import unittest

from app.server import WorkshopServer
from app.store import Store
from tests.helpers import Base, Client, setup_world, make_people, make_guardians, run_step, seed_root


class TestPersistence(unittest.TestCase):
    def test_state_survives_restart(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "state.json")
        srv = WorkshopServer(("127.0.0.1", 0), path)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        thr = threading.Thread(target=srv.serve_forever, daemon=True)
        thr.start()
        c = Client(base)
        setup_world(c, steps=2)
        make_people(c, "s")
        seed_root(c, srv.store, "t")
        rec = run_step(c, "s", "t", "a1", "2026-01-01T09:00:00Z", "2026-01-01T09:30:00Z")
        _, q = c.post("/guardians/s/qualifications", {"category_id": "cat-A"}, 409)
        srv.shutdown()
        srv.server_close()

        srv2 = WorkshopServer(("127.0.0.1", 0), path)
        base2 = f"http://127.0.0.1:{srv2.server_address[1]}"
        thr2 = threading.Thread(target=srv2.serve_forever, daemon=True)
        thr2.start()
        c2 = Client(base2)
        _, cat = c2.get("/categories/cat-A", 200)
        self.assertEqual([s["id"] for s in cat["steps"]], ["a1", "a2"])
        _, sess = c2.get(f"/sessions/{rec}", 200)
        self.assertEqual(sess["status"], "completed")
        _, ev = c2.get(f"/records/{rec}/evidence", 200)
        self.assertEqual(ev, [])
        # a second pass still works after reload (datetimes were revived)
        _, q2 = c2.post("/guardians/s/qualifications", {"category_id": "cat-A"}, 409)
        self.assertIn("not every step", q2["error"])
        _, health = c2.get("/health", 200)
        self.assertTrue(health["ok"])
        srv2.shutdown()
        srv2.server_close()

    def test_bad_json_is_reported_cleanly(self):
        tmp = tempfile.mkdtemp()
        srv = WorkshopServer(("127.0.0.1", 0), os.path.join(tmp, "s.json"))
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        import urllib.request
        import urllib.error
        req = urllib.request.Request(base + "/categories", data=b"{oops",
                                     method="POST", headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req)
        except urllib.error.HTTPError as exc:
            body = json.loads(exc.read())
            self.assertEqual(exc.code, 400)
            self.assertIn("not valid JSON", body["error"])
        srv.shutdown()
        srv.server_close()

    def test_unknown_route_and_method(self):
        tmp = tempfile.mkdtemp()
        srv = WorkshopServer(("127.0.0.1", 0), os.path.join(tmp, "s.json"))
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        c = Client(base)
        c.get("/nope", 404)
        c.req("DELETE", "/sessions", expect=405)
        srv.shutdown()
        srv.server_close()

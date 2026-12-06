"""End-to-end HTTP tests for the workshop service."""
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error

from app.server import WorkshopServer
from app.quals import issue


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Client:
    def __init__(self, base):
        self.base = base

    def req(self, method, path, body=None, expect=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, method=method,
                                   headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r) as resp:
                status, payload = resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            status, payload = exc.code, json.loads(exc.read())
        if expect is not None:
            assert status == expect, f"{method} {path} -> {status} {payload}"
        return status, payload

    def get(self, path, expect=None):
        return self.req("GET", path, expect=expect)

    def post(self, path, body=None, expect=None):
        return self.req("POST", path, body=body or {}, expect=expect)


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.state = os.path.join(cls.tmp, "state.json")
        port = free_port()
        cls.srv = WorkshopServer(("127.0.0.1", port), cls.state)
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{port}"
        cls.c = Client(cls.base)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        # fresh store per test, served by the same HTTP server object
        from app.store import Store
        self.srv.store = Store()
        self.srv.store.path = self.srv.store_path
        self.c = Client(self.base)


def setup_world(c: Client, steps=1):
    """Category A with N steps, a low-risk station, a high-risk one."""
    c.post("/categories", {"id": "cat-A", "name": "Wood"}, 201)
    c.post("/categories", {"id": "cat-B", "name": "Metal"}, 201)
    c.post("/categories", {"id": "cat-C", "name": "Safety"}, 201)
    c.post("/stations", {"id": "st-low", "name": "Low bench", "category": "cat-A"}, 201)
    c.post("/stations", {"id": "st-low2", "name": "Low bench 2", "category": "cat-A"}, 201)
    c.post("/stations", {"id": "st-high", "name": "High bench", "category": "cat-A",
                         "risk_level": "high"}, 201)
    curriculum = {"steps": [{"id": f"a{i}", "title": f"A step {i}", "duration_minutes": 30}
                            for i in range(1, steps + 1)]}
    curriculum["equivalents"] = [["st-low", "st-low2"], ["st-low", "st-high"]]
    c.post("/categories/cat-A/curriculum", curriculum, 200)


def make_people(c, *ids):
    for pid in ids:
        c.post("/people", {"id": pid, "name": pid}, 201)


def make_guardians(c, *ids):
    for gid in ids:
        c.post("/guardians", {"id": gid, "name": gid}, 201)


def run_step(c, student, guardian, step, start, end, station="st-low", seed=0):
    """One clean completed execution; returns record id."""
    _, s = c.post("/sessions", {"student_id": student, "step_id": step,
                                "station_id": station, "guardian_id": guardian,
                                "start": start}, 201)
    _, done = c.post(f"/sessions/{s['id']}/finish", {"end": end}, 200)
    return done["id"]


def seed_root(c, store, gid, cid="cat-A", granted="2025-01-01T09:00:00Z"):
    """The founding teacher gets a qualification out of band (no records)."""
    from app.util import parse_dt
    if gid not in store.guardians:
        c.post("/guardians", {"id": gid, "name": gid}, 201)
    q = {"id": store.next_id("qual"), "guardian_id": gid, "person_id": gid,
         "category_id": cid, "status": "valid",
         "granted_at": parse_dt(granted),
         "created_at": granted, "support": [], "records": {},
         "status_events": [], "suspect": False, "checks": [],
         "revoked_reason": None, "root": True}
    store.qualifications[q["id"]] = q
    return q["id"]


def base_iso(h=9, m=0):
    return f"2026-01-01T{h:02d}:{m:02d}:00Z"


class CounterRig:
    """A lending-counter service that tests can stop and start at will.

    Restarting keeps the same port and state file, so it exercises the real
    persistence path; reception keeps pointing at the same base URL.
    """

    def __init__(self, counter_id):
        from app.counter import CounterServer
        self.counter_id = counter_id
        self._server_cls = CounterServer
        self.dir = tempfile.mkdtemp()
        self.state = os.path.join(self.dir, "counter.json")
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.srv = None
        self.start()

    def start(self):
        self.srv = self._server_cls(("127.0.0.1", self.port), self.state, self.counter_id)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        if self.srv is not None:
            self.srv.shutdown()
            self.srv.server_close()
            self.srv = None

    def reset(self):
        from app.counter import CounterStore
        self.srv.store = CounterStore(self.counter_id)
        # The new store starts at inventory_version 0 again; make sure nothing
        # cached on the listening server object survives the reset.
        self.srv.store.counter_id = self.counter_id


class PaymentRig:
    """A mock payment service that tests/smoke can stop and start at will.

    Restarting keeps the same port and state file, exercising the real
    persistence path; the reception desk keeps pointing at the same base URL.
    """

    def __init__(self, payment_id):
        from app.payment import PaymentServer
        self.payment_id = payment_id
        self._server_cls = PaymentServer
        self.dir = tempfile.mkdtemp()
        self.state = os.path.join(self.dir, "payment.json")
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.srv = None
        self.thread = None
        self.start()

    def start(self):
        self.srv = self._server_cls(("127.0.0.1", self.port), self.state,
                                     self.payment_id)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        if self.srv is not None:
            self.srv.shutdown()
            self.srv.server_close()
            self.srv = None

    def reset(self):
        from app.payment import PaymentStore
        self.srv.store = PaymentStore(self.payment_id)
        self.srv.store.path = self.state

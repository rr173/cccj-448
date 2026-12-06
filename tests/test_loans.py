"""End-to-end tests for equipment kit lending (reception desk + counters)."""
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone

from app.server import WorkshopServer
from app.store import Store
from tests.helpers import Client, CounterRig, free_port, make_people, seed_root

FAR_FUTURE = "2099-01-01T10:00:00Z"


def future(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.state = os.path.join(cls.tmp, "reception.json")
        cls.port = free_port()
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.srv = WorkshopServer(("127.0.0.1", cls.port), cls.state)
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        cls.counter_a = CounterRig("counter-A")
        cls.counter_b = CounterRig("counter-B")

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.counter_a.stop()
        cls.counter_b.stop()

    def setUp(self):
        self.srv.store = Store()
        self.counter_a.reset()
        self.counter_b.reset()
        self.c = Client(self.base)
        self.ca = Client(self.counter_a.base)
        self.cb = Client(self.counter_b.base)
        # World: category cat-A; member mei holds a cat-A qualification, bo none.
        self.c.post("/categories", {"id": "cat-A", "name": "Wood"}, 201)
        make_people(self.c, "mei", "bo")
        seed_root(self.c, self.srv.store, "mei", "cat-A")
        self.c.post("/counters", {"id": "counter-A", "name": "Counter A",
                                  "base_url": self.counter_a.base}, 201)
        self.c.post("/counters", {"id": "counter-B", "name": "Counter B",
                                  "base_url": self.counter_b.base}, 201)
        self.c.post("/equipment/types",
                    {"id": "tt-drill", "name": "Drill", "required_category": "cat-A"}, 201)
        self.c.post("/equipment/types", {"id": "tt-battery", "name": "Battery"}, 201)
        for serial in ("DRILL-1", "DRILL-2"):
            self.c.post("/equipment/items",
                        {"serial": serial, "type_id": "tt-drill",
                         "counter_id": "counter-A"}, 201)
        for serial in ("BAT-1", "BAT-2", "BAT-3"):
            self.c.post("/equipment/items",
                        {"serial": serial, "type_id": "tt-battery",
                         "counter_id": "counter-A"}, 201)
        self.c.post("/equipment/items",
                    {"serial": "DRILL-9", "type_id": "tt-drill",
                     "counter_id": "counter-B"}, 201)

    # ------------------------------------------------------------- helpers
    def make_loan(self, lid="L1", member="mei", counter="counter-A",
                  items=None, deadline=FAR_FUTURE, expect=201):
        items = items if items is not None else {"tt-drill": 1}
        status, loan = self.c.post("/loans",
                                   {"id": lid, "member_id": member,
                                    "counter_id": counter, "items": items,
                                    "deadline": deadline}, expect)
        return loan

    def authorize(self, lid="L1", expect=201, **body):
        return self.c.post(f"/loans/{lid}/authorize", body, expect)[1]

    def sync(self, cid="counter-A"):
        return self.c.post(f"/counters/{cid}/sync", {}, 200)[1]

    def stock(self, cid="counter-A"):
        return self.c.get(f"/counters/{cid}/stock", 200)[1]["types"]

    def active_auth_id(self, lid="L1"):
        loan = self.c.get(f"/loans/{lid}", 200)[1]
        return loan["rounds"][-1]["id"]


class TestRegistration(Base):
    def test_validation(self):
        self.c.post("/equipment/types",
                    {"id": "tt-x", "name": "X", "required_category": "nope"}, 404)
        self.c.post("/equipment/items",
                    {"serial": "S1", "type_id": "nope", "counter_id": "counter-A"}, 404)
        self.c.post("/equipment/items",
                    {"serial": "S1", "type_id": "tt-drill", "counter_id": "nope"}, 404)
        self.c.post("/equipment/items",
                    {"serial": "DRILL-1", "type_id": "tt-drill",
                     "counter_id": "counter-A"}, 409)  # duplicate serial
        self.c.post("/counters", {"id": "counter-A", "name": "dup",
                                  "base_url": "http://127.0.0.1:1"}, 409)
        self.c.post("/counters", {"id": "counter-C", "name": "bad",
                                  "base_url": "not-a-url"}, 400)

    def test_loan_validation(self):
        self.make_loan(member="nobody", expect=404)
        self.make_loan(counter="nowhere", expect=404)
        self.make_loan(items={"tt-ghost": 1}, expect=404)
        self.make_loan(items={"tt-drill": 0}, expect=400)
        self.make_loan(items={}, expect=400)
        self.make_loan(deadline="2020-01-01T00:00:00Z", expect=400)  # past
        self.make_loan(lid="L1")
        self.make_loan(lid="L1", expect=409)  # duplicate id


class TestAuthorization(Base):
    def test_qualification_checked_at_authorize(self):
        # bo holds no cat-A qualification, so no drill kit for them.
        self.make_loan(lid="L-bo", member="bo")
        status, out = self.c.post("/loans/L-bo/authorize", {}, 409)
        self.assertIn("qualification", out["error"])
        # ... but a battery-only kit needs no qualification.
        self.make_loan(lid="L-bo2", member="bo", items={"tt-battery": 1})
        self.authorize("L-bo2")

    def test_stock_reserved_and_not_double_promised(self):
        self.make_loan(items={"tt-drill": 2})
        loan = self.authorize()
        self.assertEqual(loan["state"], "authorized")
        self.assertTrue(loan["rounds"][0]["delivered"])
        self.assertEqual(self.stock()["tt-drill"]["available"], 0)
        self.assertEqual(self.stock()["tt-drill"]["reserved"], 2)
        # A second order for the same type finds nothing left to promise.
        self.make_loan(lid="L2", items={"tt-drill": 1})
        status, out = self.c.post("/loans/L2/authorize", {}, 409)
        self.assertIn("insufficient stock", out["error"])

    def test_second_round_blocked_until_settled(self):
        self.make_loan()
        self.authorize()
        self.c.post("/loans/L1/authorize", {}, 409)  # still unsettled

    def test_offline_authorize_then_sync_delivers(self):
        self.make_loan()
        self.counter_a.stop()
        try:
            loan = self.authorize()  # created and reserved, but undelivered
            self.assertEqual(loan["rounds"][0]["state"], "offered")
            self.assertFalse(loan["rounds"][0]["delivered"])
            self.assertEqual(self.stock()["tt-drill"]["reserved"], 1)
        finally:
            self.counter_a.start()
        report = self.sync()
        self.assertTrue(report["ok"])
        self.assertEqual(report["delivered"], [loan["rounds"][0]["id"]])
        _, view = self.ca.get(f"/authorizations/{loan['rounds'][0]['id']}", 200)
        self.assertEqual(view["state"], "open")


class TestPickup(Base):
    def test_pickup_and_idempotent_retry(self):
        self.make_loan(items={"tt-drill": 1, "tt-battery": 2})
        self.authorize()
        aid = self.active_auth_id()
        status, receipt = self.ca.post(f"/authorizations/{aid}/pickup",
                                       {"member_id": "mei"}, 201)
        self.assertEqual(receipt["serials"], ["BAT-1", "BAT-2", "DRILL-1"])
        self.assertEqual(receipt["serials_by_type"],
                         {"tt-battery": ["BAT-1", "BAT-2"], "tt-drill": ["DRILL-1"]})
        # Retry: the same receipt comes back, nothing is issued twice.
        status, again = self.ca.post(f"/authorizations/{aid}/pickup",
                                     {"member_id": "mei"}, 200)
        self.assertEqual(again, receipt)
        shelf = self.ca.get("/stock", 200)[1]["types"]
        self.assertEqual(shelf["tt-drill"]["shelf"], ["DRILL-2"])
        self.assertEqual(shelf["tt-battery"]["shelf"], ["BAT-3"])
        # Reception still shows the round open until it syncs.
        loan = self.c.get("/loans/L1", 200)[1]
        self.assertEqual(loan["state"], "authorized")
        report = self.sync()
        self.assertEqual(report["settled"][0]["outcome"], "handed_over")
        loan = self.c.get("/loans/L1", 200)[1]
        self.assertEqual(loan["state"], "fulfilled")
        self.assertEqual(loan["receipt"], receipt)
        items = {i["serial"]: i for i in self.c.get("/equipment/items", 200)[1]}
        self.assertEqual(items["DRILL-1"]["status"], "on_loan")
        self.assertEqual(items["DRILL-1"]["on_loan_by"], "L1")
        self.assertEqual(self.stock()["tt-drill"]["available"], 1)  # DRILL-2 free

    def test_pickup_checks_collector_and_auth(self):
        self.make_loan()
        self.authorize()
        aid = self.active_auth_id()
        self.ca.post(f"/authorizations/{aid}/pickup", {"member_id": "bo"}, 409)
        self.ca.post("/authorizations/auth-nope/pickup", {"member_id": "mei"}, 404)

    def test_first_pickup_exactly_at_deadline_is_refused(self):
        self.make_loan(deadline="2099-06-01T10:00:00Z")
        self.authorize()
        aid = self.active_auth_id()
        # At the deadline instant itself a first pickup is not allowed.
        self.ca.post(f"/authorizations/{aid}/pickup",
                     {"member_id": "mei", "at": "2099-06-01T10:00:00Z"}, 409)
        # One second earlier it works.
        status, receipt = self.ca.post(
            f"/authorizations/{aid}/pickup",
            {"member_id": "mei", "at": "2099-06-01T09:59:59Z"}, 201)
        # A completed handover stays queryable even after the deadline.
        status, again = self.ca.post(
            f"/authorizations/{aid}/pickup",
            {"member_id": "mei", "at": "2099-06-01T10:00:01Z"}, 200)
        self.assertEqual(again, receipt)

    def test_counter_never_splits_a_kit(self):
        # Two authorizations, one drill on the shelf: first come first served,
        # and the loser gets nothing at all.
        auth = {"counter_id": "counter-A", "order_id": "X", "member_id": "mei",
                "items": {"tt-drill": 1}, "deadline": FAR_FUTURE,
                "inventory_version": 1,
                "roster": [{"serial": "D1", "type_id": "tt-drill",
                            "status": "available"}]}
        self.ca.post("/authorizations", dict(auth, id="auth-1"), 201)
        self.ca.post("/authorizations", dict(auth, id="auth-2"), 201)
        self.ca.post("/authorizations/auth-1/pickup", {"member_id": "mei"}, 201)
        status, out = self.ca.post("/authorizations/auth-2/pickup",
                                   {"member_id": "mei"}, 409)
        self.assertIn("nothing was handed out", out["error"])
        _, view = self.ca.get("/authorizations/auth-1", 200)
        self.assertEqual(view["state"], "handed_over")


class TestCancelAndExpiry(Base):
    def test_cancel_releases_stock(self):
        self.make_loan()
        self.authorize()
        self.assertEqual(self.stock()["tt-drill"]["available"], 1)
        loan = self.c.post("/loans/L1/cancel", {}, 200)[1]
        self.assertEqual(loan["state"], "open")  # settled right away (counter up)
        self.assertEqual(loan["rounds"][0]["state"], "settled_not_handed_over")
        self.assertEqual(loan["rounds"][0]["settled"]["reason"], "cancelled")
        self.assertEqual(self.stock()["tt-drill"]["available"], 2)
        # The order can be authorized again (same counter, new round).
        loan = self.authorize()
        self.assertEqual(loan["rounds"][-1]["round"], 2)

    def test_cancel_is_idempotent(self):
        self.make_loan()
        self.authorize()
        # While the round is unsettled, repeating the cancel is a no-op retry.
        self.counter_a.stop()
        try:
            first = self.c.post("/loans/L1/cancel", {}, 200)[1]
            second = self.c.post("/loans/L1/cancel", {}, 200)[1]
            self.assertEqual(first["rounds"][0]["cancel_requested_at"],
                             second["rounds"][0]["cancel_requested_at"])
        finally:
            self.counter_a.start()
        self.sync()
        self.c.post("/loans/L1/cancel", {}, 409)  # already settled

    def test_pickup_beats_cancel_when_it_came_first(self):
        self.make_loan()
        self.authorize()
        aid = self.active_auth_id()
        _, receipt = self.ca.post(f"/authorizations/{aid}/pickup",
                                  {"member_id": "mei"}, 201)
        # The desk does not know yet; its cancel loses to the earlier pickup.
        loan = self.c.post("/loans/L1/cancel", {}, 200)[1]
        self.assertEqual(loan["state"], "fulfilled")
        self.assertEqual(loan["receipt"], receipt)

    def test_cancel_while_offline_stays_pending_until_sync(self):
        self.make_loan()
        self.authorize()
        self.counter_a.stop()
        try:
            loan = self.c.post("/loans/L1/cancel", {}, 200)[1]
            self.assertEqual(loan["state"], "authorized")
            self.assertTrue(loan["pending_verification"])
            # The stock is not released and cannot be re-promised meanwhile.
            self.assertEqual(self.stock()["tt-drill"]["available"], 1)
            self.make_loan(lid="L2", items={"tt-drill": 2})
            self.c.post("/loans/L2/authorize", {}, 409)
        finally:
            self.counter_a.start()
        report = self.sync()
        self.assertEqual(report["settled"][0]["outcome"], "not_handed_over")
        loan = self.c.get("/loans/L1", 200)[1]
        self.assertEqual(loan["state"], "open")
        self.assertEqual(self.stock()["tt-drill"]["available"], 2)

    def test_expiry_needs_counter_confirmation(self):
        self.make_loan(deadline=future(2))
        self.authorize()
        time.sleep(2.5)
        # The desk's own clock passing the deadline settles nothing by itself.
        loan = self.c.get("/loans/L1", 200)[1]
        self.assertEqual(loan["state"], "authorized")
        self.assertTrue(loan["pending_verification"])
        self.assertEqual(self.stock()["tt-drill"]["reserved"], 1)
        # The counter refuses a late first pickup...
        aid = self.active_auth_id()
        self.ca.post(f"/authorizations/{aid}/pickup", {"member_id": "mei"}, 409)
        # ... and once the desk hears from the counter, the round settles.
        report = self.sync()
        self.assertEqual(report["settled"][0]["reason"], "expired")
        loan = self.c.get("/loans/L1", 200)[1]
        self.assertEqual(loan["state"], "open")
        self.assertEqual(self.stock()["tt-drill"]["available"], 2)


class TestCounterChange(Base):
    def test_move_after_old_counter_confirms(self):
        self.make_loan()
        self.authorize()
        self.c.post("/loans/L1/authorize", {"counter_id": "counter-B"}, 409)
        self.c.post("/loans/L1/cancel", {}, 200)  # settles immediately (counter up)
        loan = self.authorize(counter_id="counter-B")
        self.assertEqual(loan["counter_id"], "counter-B")
        aid = loan["rounds"][-1]["id"]
        status, receipt = self.cb.post(f"/authorizations/{aid}/pickup",
                                       {"member_id": "mei"}, 201)
        self.assertEqual(receipt["serials"], ["DRILL-9"])
        self.sync("counter-B")
        loan = self.c.get("/loans/L1", 200)[1]
        self.assertEqual(loan["state"], "fulfilled")

    def test_new_round_rechecks_qualification_and_stock(self):
        self.make_loan()
        self.authorize()
        self.c.post("/loans/L1/cancel", {}, 200)
        # The member's qualification is suspended meanwhile.
        qid = self.c.get("/guardians/mei/qualifications", 200)[1][0]["id"]
        self.c.post(f"/qualifications/{qid}/suspend", {"reason": "review"}, 200)
        self.c.post("/loans/L1/authorize", {}, 409)
        self.c.post(f"/qualifications/{qid}/reinstate", {}, 200)
        self.authorize()

    def test_old_authorization_ignores_qualification_changes(self):
        self.make_loan()
        self.authorize()
        aid = self.active_auth_id()
        qid = self.c.get("/guardians/mei/qualifications", 200)[1][0]["id"]
        self.c.post(f"/qualifications/{qid}/suspend", {"reason": "review"}, 200)
        # The already-delivered authorization is governed only by the cancel
        # and the original deadline, so the pickup still goes through.
        self.ca.post(f"/authorizations/{aid}/pickup", {"member_id": "mei"}, 201)
        self.sync()
        self.assertEqual(self.c.get("/loans/L1", 200)[1]["state"], "fulfilled")


class TestUnreliableLink(Base):
    def test_cancel_before_authorization_leaves_tombstone(self):
        auth = {"id": "auth-x", "counter_id": "counter-A", "order_id": "Lx",
                "member_id": "mei", "items": {"tt-drill": 1}, "deadline": FAR_FUTURE,
                "inventory_version": 1,
                "roster": [{"serial": "D1", "type_id": "tt-drill",
                            "status": "available"}]}
        # Out of order: the cancel arrives first.
        _, view = self.ca.post("/authorizations/auth-x/cancel",
                               {"counter_id": "counter-A"}, 200)
        self.assertEqual(view["state"], "closed")
        self.assertEqual(view["close_reason"], "cancelled")
        # The late authorization is recorded but never comes alive.
        _, view = self.ca.post("/authorizations", auth, 200)
        self.assertEqual(view["state"], "closed")
        self.ca.post("/authorizations/auth-x/pickup", {"member_id": "mei"}, 409)
        # And a duplicate cancel stays consistent.
        _, view = self.ca.post("/authorizations/auth-x/cancel",
                               {"counter_id": "counter-A"}, 200)
        self.assertEqual(view["state"], "closed")

    def test_duplicate_delivery_is_idempotent(self):
        auth = {"id": "auth-dup", "counter_id": "counter-A", "order_id": "Lx",
                "member_id": "mei", "items": {"tt-drill": 1}, "deadline": FAR_FUTURE,
                "inventory_version": 1, "roster": []}
        self.ca.post("/authorizations", auth, 201)
        _, view = self.ca.post("/authorizations", auth, 200)
        self.assertEqual(view["state"], "open")
        # A conflicting redelivery is rejected.
        self.ca.post("/authorizations", dict(auth, member_id="bo"), 409)
        # Addressed to another counter entirely: rejected, no tombstone.
        self.ca.post("/authorizations", dict(auth, id="auth-other",
                                             counter_id="counter-B"), 409)
        self.ca.get("/authorizations/auth-other", 404)

    def test_offline_handover_then_reception_restart_reconciles(self):
        self.make_loan(items={"tt-drill": 1, "tt-battery": 1})
        self.authorize()
        aid = self.active_auth_id()
        # "Network down": the desk is stopped while the counter hands over.
        _, receipt = self.ca.post(f"/authorizations/{aid}/pickup",
                                  {"member_id": "mei"}, 201)
        self.srv.shutdown()
        self.srv.server_close()
        # The counter keeps serving reads while the desk is down.
        self.assertEqual(self.ca.get(f"/authorizations/{aid}", 200)[1]["state"],
                         "handed_over")
        # Desk restarts from its own state file and catches up via sync.
        self.__class__.srv = WorkshopServer(("127.0.0.1", free_port()), self.state)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        c2 = Client(f"http://127.0.0.1:{self.srv.server_address[1]}")
        loan = c2.get("/loans/L1", 200)[1]
        self.assertEqual(loan["state"], "authorized")  # not yet reconciled
        report = c2.post("/counters/counter-A/sync", {}, 200)[1]
        self.assertEqual(report["settled"][0]["outcome"], "handed_over")
        loan = c2.get("/loans/L1", 200)[1]
        self.assertEqual(loan["state"], "fulfilled")
        self.assertEqual(loan["receipt"], receipt)
        self.assertEqual(report["stock"]["tt-drill"]["on_loan"], 1)
        self.__class__.srv.shutdown()
        self.__class__.srv.server_close()
        # Restore the class server for the remaining tests.
        self.__class__.srv = WorkshopServer(("127.0.0.1", self.port), self.state)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def test_counter_restart_keeps_its_records(self):
        self.make_loan()
        self.authorize()
        aid = self.active_auth_id()
        _, receipt = self.ca.post(f"/authorizations/{aid}/pickup",
                                  {"member_id": "mei"}, 201)
        self.counter_a.stop()
        self.counter_a.start()  # reloads from its own state file
        status, again = self.ca.post(f"/authorizations/{aid}/pickup",
                                     {"member_id": "mei"}, 200)
        self.assertEqual(again, receipt)
        self.sync()
        self.assertEqual(self.c.get("/loans/L1", 200)[1]["state"], "fulfilled")


if __name__ == "__main__":
    unittest.main()

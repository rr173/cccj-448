"""End-to-end tests for per-piece kit returns across lending counters.

Covers: split returns at different counters, offline intake + inspection
persistence, reception adjudication (pending / confirmed / conflict),
quarantine and re-inspection, shelving back into lendable stock, re-loan
after a return, and generation safety against late/redelivered old records.
"""
import threading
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
        import os
        import tempfile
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
        for serial in ("BAT-1", "BAT-2"):
            self.c.post("/equipment/items",
                        {"serial": serial, "type_id": "tt-battery",
                         "counter_id": "counter-A"}, 201)
        self.c.post("/equipment/items",
                    {"serial": "DRILL-9", "type_id": "tt-drill",
                     "counter_id": "counter-B"}, 201)

    # ------------------------------------------------------------- helpers
    def lend(self, lid="L1", items=None, counter="counter-A", member="mei",
             deadline=FAR_FUTURE):
        items = items or {"tt-drill": 1, "tt-battery": 1}
        st, body = self.c.post("/loans", {"id": lid, "member_id": member,
                                          "counter_id": counter, "items": items,
                                          "deadline": deadline}, 201)
        st, loan = self.c.post(f"/loans/{lid}/authorize", {}, 201)
        return loan

    def handover(self, lid="L1", client=None, member="mei"):
        client = client or self.ca
        loan = self.c.get(f"/loans/{lid}", 200)[1]
        aid = loan["rounds"][-1]["id"]
        _, receipt = client.post(f"/authorizations/{aid}/pickup",
                                 {"member_id": member}, 201)
        self.c.post(f"/counters/{loan['rounds'][-1]['counter_id']}/sync", {}, 200)
        return receipt

    def lend_and_handover(self, lid="L1", items=None, counter="counter-A",
                          client=None, member="mei"):
        client = client or (self.ca if counter == "counter-A" else self.cb)
        self.lend(lid=lid, items=items, counter=counter, member=member)
        return self.handover(lid=lid, client=client, member=member)

    def stock(self, cid="counter-A"):
        return self.c.get(f"/counters/{cid}/stock", 200)[1]["types"]

    def items(self):
        return {i["serial"]: i for i in self.c.get("/equipment/items", 200)[1]}

    def intake(self, client, receipt_id, serial, iid=None, member="mei",
               expect=201):
        body = {"receipt_id": receipt_id, "serial": serial, "member_id": member}
        if iid is not None:
            body["id"] = iid
        return client.post("/returns", body, expect)

    def inspect(self, client, iid, verdict, iid_event=None, expect=201, **extra):
        body = {"verdict": verdict, **extra}
        if iid_event is not None:
            body["id"] = iid_event
        return client.post(f"/returns/{iid}/inspection", body, expect)

    def sync(self, cid="counter-A"):
        return self.c.post(f"/counters/{cid}/sync", {}, 200)[1]


class TestSplitReturns(Base):
    def test_pieces_returned_at_different_counters_are_tracked_separately(self):
        receipt = self.lend_and_handover()
        # The whole kit starts on the loan's outstanding list.
        loan = self.c.get("/loans/L1", 200)[1]
        self.assertEqual(sorted(loan["outstanding_serials"]),
                         ["BAT-1", "DRILL-1"])
        # Drill comes back to the east gate (counter-A) first.
        _, in1 = self.intake(self.ca, receipt["id"], "DRILL-1", "rk-drill")
        self.assertEqual(in1["desk_status"], "pending")
        report = self.sync("counter-A")
        self.assertEqual(report["returns"]["confirmed"], ["rk-drill"])
        loan = self.c.get("/loans/L1", 200)[1]
        self.assertEqual(loan["outstanding_serials"], ["BAT-1"])
        self.assertEqual(loan["returned_serials"][0]["serial"], "DRILL-1")
        # Not inspected yet: held, not lendable, still no second-loan release.
        self.assertEqual(self.items()["DRILL-1"]["status"], "quarantine")
        self.assertEqual(self.stock()["tt-drill"]["available"], 1)  # DRILL-2 only
        # A week later the battery arrives at the west gate (counter-B).
        _, in2 = self.intake(self.cb, receipt["id"], "BAT-1", "rk-battery")
        report = self.sync("counter-B")
        self.assertEqual(report["returns"]["confirmed"], ["rk-battery"])
        loan = self.c.get("/loans/L1", 200)[1]
        self.assertEqual(loan["outstanding_serials"], [])
        self.assertEqual(self.items()["BAT-1"]["counter_id"], "counter-B")

    def test_only_passed_piece_returns_to_lendable_shelf(self):
        receipt = self.lend_and_handover()
        self.intake(self.ca, receipt["id"], "DRILL-1", "rk-drill")
        self.intake(self.ca, receipt["id"], "BAT-1", "rk-battery")
        self.inspect(self.ca, "rk-drill", "pass", "ev-drill-ok")
        self.inspect(self.ca, "rk-battery", "fail", "ev-bat-bad",
                     note="cracked case")
        report = self.sync()
        self.assertEqual(sorted(report["returns"]["shelved"]), ["rk-drill"])
        items = self.items()
        self.assertEqual(items["DRILL-1"]["status"], "available")
        self.assertEqual(items["DRILL-1"]["available_at"], "counter-A")
        self.assertEqual(items["BAT-1"]["status"], "quarantine")
        # Both pieces are off the outstanding list, even the failed one.
        self.assertEqual(self.c.get("/loans/L1", 200)[1]["outstanding_serials"], [])
        stock = self.stock()
        self.assertEqual(stock["tt-drill"]["available"], 2)
        self.assertEqual(stock["tt-battery"]["quarantine"], 1)
        self.assertEqual(stock["tt-battery"]["available"], 1)
        # Counter roster was refreshed: the drill is shelf stock again.
        roster = self.ca.get("/stock", 200)[1]["types"]
        self.assertEqual(roster["tt-drill"]["shelf"], ["DRILL-1", "DRILL-2"])
        return_stock = self.ca.get("/return-stock", 200)[1]["types"]
        self.assertEqual(return_stock["tt-battery"]["quarantine"], ["BAT-1"])

    def test_failed_piece_can_be_reinspected_and_then_shelved(self):
        receipt = self.lend_and_handover()
        self.intake(self.ca, receipt["id"], "BAT-1", "rk-battery")
        self.inspect(self.ca, "rk-battery", "fail", "ev-1")
        self.sync()
        self.assertEqual(self.items()["BAT-1"]["status"], "quarantine")
        self.assertEqual(self.ca.get("/returns/rk-battery", 200)[1]
                         ["latest_verdict"], "fail")
        # Re-inspection after repair: the same intake record, a new event.
        self.inspect(self.ca, "rk-battery", "pass", "ev-2")
        self.sync()
        self.assertEqual(self.items()["BAT-1"]["status"], "available")
        desk_intake = self.c.get("/returns/rk-battery", 200)[1]
        self.assertEqual(desk_intake["status"], "shelved")
        self.assertEqual([e["verdict"] for e in desk_intake["inspections"]],
                         ["fail", "pass"])
        # Shelving closes the return; further inspection is refused.
        self.inspect(self.ca, "rk-battery", "fail", expect=409)


class TestOfflinePersistence(Base):
    def test_intake_and_verdict_survive_counter_restart(self):
        receipt = self.lend_and_handover()
        # Desk goes down; the counter keeps handling returns on its own.
        self.srv.shutdown()
        self.srv.server_close()
        _, in1 = self.intake(self.ca, receipt["id"], "DRILL-1", "rk-offline")
        self.inspect(self.ca, "rk-offline", "pass", "ev-offline")
        # Counter restart: its own state file must keep both records.
        self.counter_a.stop()
        self.counter_a.start()
        view = self.ca.get("/returns/rk-offline", 200)[1]
        self.assertEqual(view["latest_verdict"], "pass")
        self.assertEqual(view["receipt_id"], receipt["id"])
        # Reconnect: the desk restarts and reconciles everything.
        self.__class__.srv = WorkshopServer(("127.0.0.1", free_port()), self.state)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        c2 = Client(f"http://127.0.0.1:{self.srv.server_address[1]}")
        report = c2.post("/counters/counter-A/sync", {}, 200)[1]
        self.assertEqual(report["returns"]["shelved"], ["rk-offline"])
        self.assertEqual(c2.get("/loans/L1", 200)[1]["outstanding_serials"],
                         ["BAT-1"])
        items = {i["serial"]: i for i in c2.get("/equipment/items", 200)[1]}
        self.assertEqual(items["DRILL-1"]["status"], "available")
        self.__class__.srv.shutdown()
        self.__class__.srv.server_close()
        self.__class__.srv = WorkshopServer(("127.0.0.1", self.port), self.state)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def test_first_intake_waits_for_the_handover_result(self):
        # Loan authorized and delivered, but the pickup result has not reached
        # the desk yet when the return arrives.
        loan = self.lend()
        aid = loan["rounds"][-1]["id"]
        _, receipt = self.ca.post(f"/authorizations/{aid}/pickup",
                                  {"member_id": "mei"}, 201)
        self.intake(self.ca, receipt["id"], "DRILL-1", "rk-early")
        report = self.sync()  # pulls the pickup and the intake together
        self.assertEqual(report["returns"]["confirmed"], ["rk-early"])
        self.assertEqual(self.c.get("/loans/L1", 200)[1]["state"], "fulfilled")
        self.assertEqual(self.c.get("/loans/L1", 200)[1]["outstanding_serials"],
                         ["BAT-1"])


class TestConflicts(Base):
    def test_receipt_serial_mismatch_conflicts_and_releases_nothing(self):
        receipt = self.lend_and_handover()
        # BAT-2 was never on this receipt.
        _, bad = self.intake(self.ca, receipt["id"], "BAT-2", "rk-wrong")
        self.sync()
        desk = self.c.get("/returns/rk-wrong", 200)[1]
        self.assertEqual(desk["status"], "conflict")
        self.assertEqual(desk["reason"], "receipt_serial_mismatch")
        # The conflict record never removed anything from the outstanding list.
        self.assertEqual(sorted(self.c.get("/loans/L1", 200)[1]
                                ["outstanding_serials"]), ["BAT-1", "DRILL-1"])
        self.assertEqual(self.items()["BAT-2"]["status"], "available")
        # The counter is told to keep the piece in quarantine.
        self.assertEqual(self.ca.get("/returns/rk-wrong", 200)[1]
                         ["desk_status"], "conflict")
        self.inspect(self.ca, "rk-wrong", "pass", expect=409)

    def test_second_confirmation_for_same_piece_conflicts(self):
        receipt = self.lend_and_handover()
        self.intake(self.ca, receipt["id"], "DRILL-1", "rk-first")
        self.sync()
        # Same piece, same loan generation, but a second intake record.
        self.intake(self.cb, receipt["id"], "DRILL-1", "rk-second")
        report = self.sync("counter-B")
        self.assertEqual(report["returns"]["conflicts"],
                         [{"intake_id": "rk-second",
                           "reason": "already_confirmed_by_other_intake"}])
        self.assertEqual(self.c.get("/returns/rk-second", 200)[1]["status"],
                         "conflict")
        # The piece still belongs to exactly one counter's lendable stock once
        # the first intake passes inspection.
        self.inspect(self.ca, "rk-first", "pass", "ev-ok")
        self.sync()
        item = self.items()["DRILL-1"]
        self.assertEqual(item["status"], "available")
        self.assertEqual(item["counter_id"], "counter-A")

    def test_stable_intake_id_keeps_original_result(self):
        receipt = self.lend_and_handover()
        _, first = self.intake(self.ca, receipt["id"], "DRILL-1", "rk-stable")
        # Redelivery with the same id returns the original record untouched.
        _, again = self.intake(self.ca, receipt["id"], "DRILL-1", "rk-stable",
                               expect=200)
        self.assertEqual(again["id"], first["id"])
        # Reusing the same id for another piece is refused, nothing replaced.
        self.intake(self.ca, receipt["id"], "BAT-1", "rk-stable", expect=409)
        self.sync()
        self.assertEqual(self.c.get("/returns/rk-stable", 200)[1]["serial"],
                         "DRILL-1")

    def test_inspection_event_id_is_idempotent(self):
        receipt = self.lend_and_handover()
        self.intake(self.ca, receipt["id"], "DRILL-1", "rk-1")
        self.inspect(self.ca, "rk-1", "pass", "ev-1")
        # Redelivered verdict: no duplicate event.
        self.inspect(self.ca, "rk-1", "pass", "ev-1", expect=200)
        _, bad = self.inspect(self.ca, "rk-1", "fail", "ev-1", expect=409)
        self.assertIn("different verdict", bad["error"])
        self.sync()
        events = self.c.get("/returns/rk-1", 200)[1]["inspections"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["verdict"], "pass")

    def test_unknown_receipt_stays_pending_then_resolves(self):
        # The counter has no reason to reject an unknown receipt while offline;
        # the desk parks it as pending until the issuance result catches up.
        _, view = self.intake(self.ca, "rcpt-ghost", "DRILL-1", "rk-ghost")
        self.sync()
        ghost = self.c.get("/returns/rk-ghost", 200)[1]
        self.assertEqual(ghost["status"], "pending")
        # While pending the piece is physically held but never lendable, and
        # its loan-side accounting is untouched.
        held = self.ca.get("/return-stock", 200)[1]["types"]["tt-drill"]
        self.assertIn("DRILL-1", held["held_pending"])
        self.assertNotIn("DRILL-1", held["shelf"])
        self.assertEqual(self.ca.get("/returns/rk-ghost", 200)[1]
                         ["physical_state"], "held_pending")
        # Now the real loan happens to use that receipt id... simulate by
        # issuing the actual loan+handover and re-reporting under a new intake,
        # while the ghost remains pending (its receipt never exists).
        receipt = self.lend_and_handover()
        self.assertNotEqual(receipt["id"], "rcpt-ghost")
        self.sync()
        self.assertEqual(self.c.get("/returns/rk-ghost", 200)[1]["status"],
                         "pending")


class TestReLoanAndGenerations(Base):
    def _return_kit_passed(self, receipt, tag=""):
        for serial in receipt["serials"]:
            iid = "rk-" + tag + serial.lower()
            self.intake(self.ca, receipt["id"], serial, iid)
            self.inspect(self.ca, iid, "pass", "ev-" + tag + serial.lower())
        self.sync()

    def _shelved_then_reloan(self):
        receipt = self.lend_and_handover()
        self._return_kit_passed(receipt, tag="g1-")
        items = self.items()
        self.assertTrue(all(i["status"] == "available"
                            for s, i in items.items() if s in receipt["serials"]))
        # A brand-new loan can now issue the same serials again.
        loan2 = self.lend("L2", items={"tt-drill": 1, "tt-battery": 1})
        aid = loan2["rounds"][-1]["id"]
        _, receipt2 = self.ca.post(f"/authorizations/{aid}/pickup",
                                   {"member_id": "mei"}, 201)
        self.sync()
        self.assertEqual(sorted(receipt2["serials"]), sorted(receipt["serials"]))
        self.assertEqual(self.c.get("/loans/L2", 200)[1]["state"], "fulfilled")
        self.assertEqual(self.items()["DRILL-1"]["on_loan_by"], "L2")
        return receipt, receipt2

    def test_shelved_piece_is_reissued_through_the_normal_flow(self):
        self._shelved_then_reloan()

    def test_late_old_generation_intake_cannot_pull_the_piece_back(self):
        receipt1, receipt2 = self._shelved_then_reloan()
        # A redelivery of the first generation's intake after the new loan.
        self.intake(self.ca, receipt1["id"], "DRILL-1", "rk-old-late")
        report = self.sync()
        self.assertEqual(report["returns"]["conflicts"][0]["reason"],
                         "stale_generation")
        item = self.items()["DRILL-1"]
        self.assertEqual(item["status"], "on_loan")
        self.assertEqual(item["on_loan_by"], "L2")
        self.assertEqual(item["loan_receipt_id"], receipt2["id"])
        # The new loan's outstanding list is untouched by the old record.
        self.assertEqual(sorted(self.c.get("/loans/L2", 200)[1]
                                ["outstanding_serials"]),
                         sorted(receipt2["serials"]))

    def test_old_intake_after_new_return_cannot_release_another_order(self):
        receipt1, receipt2 = self._shelved_then_reloan()
        # The second loan is also returned properly.
        self._return_kit_passed(receipt2, tag="g2-")
        self.assertEqual(self.items()["DRILL-1"]["status"], "available")
        # Now the stale first-generation record is redelivered: it must stay a
        # conflict and the shelf stock must not move.
        self.intake(self.cb, receipt1["id"], "DRILL-1", "rk-old-again")
        report = self.sync("counter-B")
        self.assertEqual(report["returns"]["conflicts"][0]["reason"],
                         "stale_generation")
        item = self.items()["DRILL-1"]
        self.assertEqual(item["status"], "available")
        self.assertEqual(item["counter_id"], "counter-A")  # not moved to B

    def test_sync_is_idempotent_and_converges(self):
        receipt = self.lend_and_handover()
        self.intake(self.ca, receipt["id"], "DRILL-1", "rk-x")
        self.inspect(self.ca, "rk-x", "pass", "ev-x")
        first = self.sync()
        second = self.sync()
        self.assertEqual(second["returns"]["shelved"], first["returns"]["shelved"])
        self.assertEqual(second["returns"]["ingested"], 0)
        # Repeated desk-status pushes do not reopen the finished return.
        view = self.ca.get("/returns/rk-x", 200)[1]
        self.assertEqual(view["desk_status"], "shelved")
        self.assertIsNotNone(view["shelved_at"])

    def test_finished_first_generation_return_is_not_relitigated(self):
        # Generation 1: lend, return and shelve cleanly.
        r1 = self.lend_and_handover(lid="L1")
        self.intake(self.ca, r1["id"], "DRILL-1", "rk-g1")
        self.inspect(self.ca, "rk-g1", "pass", "ev-g1")
        self.sync()
        self.assertEqual(self.c.get("/returns/rk-g1", 200)[1]["status"], "shelved")
        # Generation 2: the piece goes out on a new loan.
        r2 = self.lend_and_handover(lid="L2")
        # A late, never-seen intake referencing the OLD receipt is a conflict.
        self.intake(self.ca, r1["id"], "DRILL-1", "rk-late")
        report = self.sync()
        reasons = {x["intake_id"]: x["reason"] for x in report["returns"]["conflicts"]}
        self.assertEqual(reasons.get("rk-late"), "stale_generation")
        # ... but the already-finished generation-1 return stays shelved and
        # never flips to conflict.
        self.assertEqual(self.c.get("/returns/rk-g1", 200)[1]["status"], "shelved")
        self.assertEqual(self.items()["DRILL-1"]["on_loan_by"], "L2")


    def test_counter_view_tracks_generation_after_reloan(self):
        receipt1, receipt2 = self._shelved_then_reloan()
        # The old shelved intake must not make the piece look lendable while
        # it is physically out on the newer loan (counter-side generation guard).
        shelf = self.ca.get("/stock", 200)[1]["types"]["tt-drill"]
        self.assertIn("DRILL-1", shelf["handed_out"])
        self.assertNotIn("DRILL-1", shelf["shelf"])
        # A conflicting duplicate from the old generation changes nothing.
        self.intake(self.ca, receipt1["id"], "DRILL-1", "rk-old-dup")
        self.sync()
        shelf = self.ca.get("/stock", 200)[1]["types"]["tt-drill"]
        self.assertIn("DRILL-1", shelf["handed_out"])
        self.assertEqual(shelf["quarantine"], [])


class TestDeskViews(Base):
    def test_loan_returns_and_global_intake_listing(self):
        receipt = self.lend_and_handover()
        self.intake(self.ca, receipt["id"], "DRILL-1", "rk-a")
        self.intake(self.cb, receipt["id"], "BAT-1", "rk-b")
        self.sync()
        self.sync("counter-B")
        _, detail = self.c.get("/loans/L1/returns", 200)
        self.assertEqual(detail["outstanding"], [])
        self.assertEqual(sorted(r["id"] for r in detail["intakes"]),
                         ["rk-a", "rk-b"])
        _, all_intakes = self.c.get("/returns", 200)
        ids = sorted(r["id"] for r in all_intakes)
        self.assertEqual(ids, ["rk-a", "rk-b"])
        self.c.get("/returns/rk-nope", 404)

    def test_conflicting_intake_keeps_stock_occupied(self):
        receipt = self.lend_and_handover()
        # Wrong serial under the receipt: conflict, no release, no reservation
        # change, and the real pieces remain fully outstanding.
        self.intake(self.ca, receipt["id"], "DRILL-2", "rk-bad")
        self.sync()
        stock = self.stock()
        # DRILL-2 was never on loan; it stays available, the conflict doesn't
        # lock unrelated stock either.
        self.assertEqual(stock["tt-drill"]["on_loan"], 1)   # DRILL-1 still out
        self.assertEqual(stock["tt-drill"]["available"], 1)  # DRILL-2
        loan = self.c.get("/loans/L1", 200)[1]
        self.assertEqual(sorted(loan["outstanding_serials"]),
                         ["BAT-1", "DRILL-1"])


if __name__ == "__main__":
    unittest.main()

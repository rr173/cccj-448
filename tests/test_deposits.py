"""End-to-end tests for deposit settlement and original-route refunds.

Covers:

* deposit confirmation rules (integer cents, cap-total == received total,
  one credential booked once, caps per loan type, entry before first auth,
  immutability after confirmation);
* the original loan flow keeps working for loans without a deposit;
* full retention before pickup and termination of a confirmed-never-issued
  loan (with the pending-verification / counter-confirmation gates);
* per-serial settlement driven only by desk-confirmed intakes: first pass
  releases, first fail forces one immutable clerk ruling (0..cap) that survives
  re-inspection/shelving and redelivery, plus generation safety across a
  re-loan of the same serial;
* the two refund ceilings (credential and order), application-id idempotency
  and immutability, unknown-occupies / failed-releases convergence via the
  mock payment service, concurrency under threads, and both-side restart.
"""
import os
import tempfile
import threading
import time
import unittest

from app.server import WorkshopServer
from app.store import Store
from tests.helpers import (Client, CounterRig, PaymentRig, free_port,
                           make_people, seed_root)

FAR_FUTURE = "2099-01-01T10:00:00Z"
ALICE = "WX-CRED-ALICE"
BOB = "ALI-CRED-BOB"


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
        cls.counter = CounterRig("counter-A")
        cls.pay = PaymentRig("pay-mock")

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.counter.stop()
        cls.pay.stop()

    def setUp(self):
        self.srv.store = Store()
        self.srv.store.path = self.srv.store_path
        self.counter.reset()
        self.pay.reset()
        self.c = Client(self.base)
        self.ca = Client(self.counter.base)
        self.pc = Client(self.pay.base)
        # World: qualified member, one counter, three equipment types/serials.
        self.c.post("/categories", {"id": "cat-A", "name": "Power tools"}, 201)
        make_people(self.c, "mei")
        seed_root(self.c, self.srv.store, "mei", "cat-A")
        self.c.post("/counters", {"id": "counter-A", "name": "East",
                                  "base_url": self.counter.base}, 201)
        self.c.post("/payment/services",
                    {"id": "pay-mock", "name": "Local mock payment",
                     "base_url": self.pay.base}, 201)
        self.c.post("/payment/services/pay-mock/enable", {"enabled": True}, 200)
        self.c.post("/equipment/types",
                    {"id": "tt-drill", "name": "Drill",
                     "required_category": "cat-A"}, 201)
        self.c.post("/equipment/types", {"id": "tt-bat", "name": "Battery"}, 201)
        self.c.post("/equipment/types", {"id": "tt-cord", "name": "Cord"}, 201)
        for serial, tid in (("DRILL-1", "tt-drill"), ("BAT-1", "tt-bat"),
                            ("CORD-1", "tt-cord")):
            self.c.post("/equipment/items",
                        {"serial": serial, "type_id": tid,
                         "counter_id": "counter-A"}, 201)

    # ------------------------------------------------------------- helpers
    def two_piece_deposit(self, caps=None, payments=None):
        return {"caps": caps or {"tt-drill": 40000, "tt-bat": 20000},
                "payments": payments or [
                    {"credential": ALICE, "source": "WeChat (Alice)",
                     "amount": 40000},
                    {"credential": BOB, "source": "Alipay (Bob)",
                     "amount": 20000}]}

    def three_piece_deposit(self):
        return {"caps": {"tt-drill": 40000, "tt-bat": 20000, "tt-cord": 20000},
                "payments": [
                    {"credential": ALICE, "source": "WeChat (Alice)", "amount": 50000},
                    {"credential": BOB, "source": "Alipay (Bob)", "amount": 30000}]}

    def create_loan(self, lid="L1", items=None, member="mei"):
        items = items or {"tt-drill": 1, "tt-bat": 1}
        return self.c.post("/loans", {"id": lid, "member_id": member,
                                      "counter_id": "counter-A", "items": items,
                                      "deadline": FAR_FUTURE}, 201)[1]

    def confirm_deposit(self, lid="L1", body=None, expect=201):
        return self.c.post(f"/loans/{lid}/deposit",
                           body if body is not None else self.two_piece_deposit(),
                           expect)

    def authorize_and_handover(self, lid="L1", client=None):
        loan = self.c.post(f"/loans/{lid}/authorize", {}, 201)[1]
        aid = loan["rounds"][-1]["id"]
        receipt = (client or self.ca).post(
            f"/authorizations/{aid}/pickup", {"member_id": "mei"}, 201)[1]
        self.c.post("/counters/counter-A/sync", {}, 200)
        return receipt

    def return_piece(self, serial, receipt, iid, verdict=None, note=None,
                     client=None, event_id=None):
        client = client or self.ca
        client.post("/returns",
                    {"id": f"rk-{iid}", "receipt_id": receipt["id"],
                     "serial": serial, "member_id": "mei"}, 201)
        if verdict is not None:
            body = {"verdict": verdict}
            if note is not None:
                body["note"] = note
            if event_id is not None:
                body["id"] = event_id
            client.post(f"/returns/rk-{iid}/inspection", body, 201)
        self.c.post("/counters/counter-A/sync", {}, 200)

    def deposit_view(self, lid="L1"):
        return self.c.get(f"/loans/{lid}/deposit", 200)[1]

    def refund(self, lid, app_id, credential, amount, expect=201):
        return self.c.post(f"/loans/{lid}/deposit/refunds",
                           {"application_id": app_id, "credential": credential,
                            "amount": amount}, expect)

    def drill_pass_bat_fail(self, lid="L1"):
        """Standard settled-by-return world: drill released, battery awaiting."""
        self.create_loan(lid)
        self.confirm_deposit(lid)
        receipt = self.authorize_and_handover(lid)
        self.return_piece("DRILL-1", receipt, "drill", "pass",
                          note="good", event_id="insp-drill")
        self.return_piece("BAT-1", receipt, "bat", "fail",
                          note="shell cracked", event_id="insp-bat")
        return receipt


class DepositConfirmationTests(Base):
    def test_confirm_and_query_full_settlement_document(self):
        self.create_loan()
        _, d = self.confirm_deposit()
        self.assertEqual(d["status"], "confirmed")
        self.assertEqual(d["total_amount"], 60000)
        self.assertEqual(d["unit"], "cent")
        self.assertEqual({c["type_id"]: c["cap_total"] for c in d["caps"]},
                         {"tt-drill": 40000, "tt-bat": 20000})
        self.assertEqual([p["credential"] for p in d["payments"]], [ALICE, BOB])
        # Before pickup the full deposit must remain held.
        self.assertEqual(d["accounting"]["unreleased_retention"], 60000)
        self.assertEqual(d["accounting"]["available_total"], 0)
        # The loan view links the deposit and still follows the original flow.
        loan = self.c.get("/loans/L1", 200)[1]
        self.assertEqual(loan["deposit_id"], d["deposit_id"])
        self.assertIsNone(loan.get("terminated"))

    def test_total_mismatch_rejected_with_breakdown(self):
        self.create_loan()
        body = self.two_piece_deposit(
            payments=[{"credential": ALICE, "source": "s", "amount": 39999},
                      {"credential": BOB, "source": "s", "amount": 20000}])
        st, err = self.confirm_deposit(body=body, expect=409)
        self.assertIn("cap", err["error"])
        self.assertEqual(err["details"][0]["received_total"], 59999)
        self.assertEqual(err["details"][0]["cap_total"], 60000)
        self.assertEqual(self.c.get("/deposits", 200)[1], [])

    def test_duplicate_credential_inside_one_confirmation(self):
        self.create_loan()
        body = self.two_piece_deposit(payments=[
            {"credential": ALICE, "source": "s", "amount": 40000},
            {"credential": ALICE, "source": "s", "amount": 20000}])
        self.confirm_deposit(body=body, expect=409)

    def test_credential_unique_across_deposits_and_deposit_once_per_loan(self):
        self.create_loan("L1")
        self.confirm_deposit("L1")
        # Second confirmation on the same loan is refused: fixed forever.
        self.confirm_deposit("L1", expect=409)
        # A second loan reusing an already-booked credential is refused.
        self.create_loan("L2")
        self.confirm_deposit("L2", body=self.two_piece_deposit(
            payments=[{"credential": ALICE, "source": "s", "amount": 40000},
                      {"credential": "NEW-BOB", "source": "s", "amount": 20000}]),
            expect=409)
        # The L2 deposit was not created.
        st, _ = self.c.get("/loans/L2/deposit")
        self.assertEqual(st, 404)

    def test_caps_must_match_loan_types_and_be_integer_cents(self):
        self.create_loan()
        self.confirm_deposit(body={"caps": {"tt-drill": 40000},
                                   "payments": self.two_piece_deposit()["payments"]},
                             expect=400)  # missing tt-bat cap
        self.confirm_deposit(body={"caps": {"tt-drill": 40000, "tt-bat": 20000,
                                            "tt-extra": 1},
                                   "payments": self.two_piece_deposit()["payments"]},
                             expect=400)  # unknown type
        bad = self.two_piece_deposit(caps={"tt-drill": 40000.5, "tt-bat": 20000})
        self.confirm_deposit(body=bad, expect=400)
        bad = self.two_piece_deposit(caps={"tt-drill": True, "tt-bat": 20000})
        self.confirm_deposit(body=bad, expect=400)
        bad = self.two_piece_deposit(payments=[
            {"credential": ALICE, "source": "s", "amount": 0},
            {"credential": BOB, "source": "s", "amount": 20000}])
        self.confirm_deposit(body=bad, expect=400)

    def test_deposit_after_first_authorization_rejected(self):
        self.create_loan()
        self.c.post("/loans/L1/authorize", {}, 201)
        self.confirm_deposit(expect=409)

    def test_loan_without_deposit_keeps_original_flow(self):
        self.create_loan("L0")
        receipt = self.authorize_and_handover("L0")
        loan = self.c.get("/loans/L0", 200)[1]
        self.assertEqual(loan["state"], "fulfilled")
        self.assertEqual(receipt["serials"], ["BAT-1", "DRILL-1"])
        self.c.get("/loans/L0/deposit", expect=404)
        # Original return/adjudication flow is unaffected.
        self.return_piece("DRILL-1", receipt, "d", "pass")
        self.assertEqual(self.c.get("/returns/rk-d", 200)[1]["status"], "shelved")

    def test_payment_service_must_be_enabled(self):
        self.c.post("/payment/services/pay-mock/enable", {"enabled": False}, 200)
        self.drill_pass_bat_fail()
        st, err = self.refund("L1", "RF-0", ALICE, 1000, expect=409)
        self.assertIn("payment service", err["error"])

    def test_root_path_aliases(self):
        self.create_loan()
        body = self.two_piece_deposit()
        body["loan_id"] = "L1"
        _, d = self.c.post("/deposits", body, 201)
        self.assertEqual(d["loan_id"], "L1")
        got = self.c.get(f"/deposits/{d['deposit_id']}", 200)[1]
        self.assertEqual(got["deposit_id"], d["deposit_id"])
        # Root refund alias reaches the same order-balance validation (the
        # loan is still unissued, so the full deposit is held -> 409).
        st, err = self.c.post("/deposits/refunds",
                              {"loan_id": "L1", "application_id": "RA",
                               "credential": ALICE, "amount": 1}, expect=409)
        self.assertIn("overall refundable balance", err["error"])


class TerminationTests(Base):
    def test_pre_pickup_refund_blocked_until_termination_opens_full_refund(self):
        self.create_loan()
        self.confirm_deposit()
        # Full retention before pickup: even a tiny refund is rejected.
        st, err = self.refund("L1", "RF-EARLY", ALICE, 1, expect=409)
        self.assertIn("overall refundable balance", err["error"])
        # No authorization rounds at all -> confirmed never issued -> terminate.
        _, d = self.c.post("/loans/L1/deposit/terminate", {"reason": "member gave up"}, 200)
        self.assertEqual(d["status"], "terminated")
        self.assertEqual(d["accounting"]["available_total"], 60000)
        loan = self.c.get("/loans/L1", 200)[1]
        self.assertEqual(loan["state"], "terminated")
        # The terminated loan can never be authorized again.
        self.c.post("/loans/L1/authorize", {}, expect=409)
        # Full refund path now works against the original credentials.
        self.refund("L1", "RF-ALICE", ALICE, 40000, expect=201)
        d = self.deposit_view()
        self.assertEqual(d["accounting"]["refunded_total"], 40000)
        self.assertEqual(d["accounting"]["available_total"], 20000)
        # Termination is idempotent.
        again = self.c.post("/loans/L1/deposit/terminate", {}, 200)[1]
        self.assertEqual(again["status"], "terminated")

    def test_terminate_blocked_while_authorization_pending_then_allowed(self):
        self.create_loan()
        self.confirm_deposit()
        self.c.post("/loans/L1/authorize", {}, 201)
        self.c.post("/loans/L1/deposit/terminate", {}, expect=409)
        # Cancel and reconcile: the counter confirms it never handed anything.
        _, loan_after_cancel = self.c.post("/loans/L1/cancel", {}, 200)
        self.assertEqual(loan_after_cancel["rounds"][-1]["settled"]["outcome"],
                         "not_handed_over")
        report = self.c.post("/counters/counter-A/sync", {}, 200)[1]
        # The cancel response already settled the round; sync stays convergent.
        self.assertTrue(report["ok"])
        d = self.c.post("/loans/L1/deposit/terminate", {}, 200)[1]
        self.assertEqual(d["status"], "terminated")
        self.c.post("/loans/L1/authorize", {}, expect=409)

    def test_terminate_rejected_after_handover(self):
        self.drill_pass_bat_fail()
        self.c.post("/loans/L1/deposit/terminate", {}, expect=409)


class PieceSettlementTests(Base):
    def test_first_pass_releases_first_fail_awaits_ruling(self):
        self.drill_pass_bat_fail()
        d = self.deposit_view()
        by_serial = {p["serial"]: p for p in d["pieces"]}
        drill, bat = by_serial["DRILL-1"], by_serial["BAT-1"]
        self.assertEqual(drill["state"], "released")
        self.assertEqual(drill["retention"], 0)
        self.assertEqual(drill["deduction"], 0)
        self.assertEqual(drill["first_verdict"], "pass")
        self.assertEqual(bat["state"], "awaiting_ruling")
        self.assertEqual(bat["retention"], 20000)
        self.assertEqual(bat["first_verdict"], "fail")
        self.assertIsNotNone(bat["basis"])
        self.assertEqual(bat["basis"]["inspections"][0]["verdict"], "fail")
        self.assertIn("cracked", bat["basis"]["inspections"][0]["note"])
        acct = d["accounting"]
        self.assertEqual(acct["unreleased_retention"], 20000)
        self.assertEqual(acct["final_deductions"], 0)
        self.assertEqual(acct["available_total"], 40000)

    def test_unreturned_and_uninspected_pieces_keep_full_cap(self):
        self.create_loan("L3", items={"tt-drill": 1, "tt-cord": 1})
        self.confirm_deposit("L3", body={"caps": {"tt-drill": 40000,
                                                  "tt-cord": 20000},
                                         "payments": [
                                             {"credential": ALICE, "source": "s",
                                              "amount": 40000},
                                             {"credential": "CRED-C", "source": "s",
                                              "amount": 20000}]})
        receipt = self.authorize_and_handover("L3")
        self.return_piece("DRILL-1", receipt, "d", "pass")
        # CORD-1 has no intake at all -> full cap stays retained.
        d = self.deposit_view("L3")
        cord = next(p for p in d["pieces"] if p["serial"] == "CORD-1")
        self.assertEqual(cord["state"], "outstanding")
        self.assertEqual(cord["retention"], 20000)
        self.assertEqual(d["accounting"]["unreleased_retention"], 20000)
        self.assertEqual(d["accounting"]["available_total"], 40000)
        # A confirmed intake without any inspection verdict also keeps holding.
        self.ca.post("/returns", {"id": "rk-cord", "receipt_id": receipt["id"],
                                  "serial": "CORD-1", "member_id": "mei"}, 201)
        self.c.post("/counters/counter-A/sync", {}, 200)
        d = self.deposit_view("L3")
        cord = next(p for p in d["pieces"] if p["serial"] == "CORD-1")
        self.assertEqual(cord["state"], "awaiting_result")
        self.assertEqual(cord["retention"], 20000)

    def test_ruling_bounds_single_and_survives_reinspection_and_redelivery(self):
        receipt = self.drill_pass_bat_fail()
        # Bounds and state gates.
        self.c.post("/loans/L1/deposit/pieces/DRILL-1/ruling",
                    {"deduction": 1}, expect=409)  # already released
        self.c.post("/loans/L1/deposit/pieces/BAT-1/ruling",
                    {"deduction": 20001}, expect=400)  # over cap
        self.c.post("/loans/L1/deposit/pieces/BAT-1/ruling",
                    {"deduction": -1}, expect=400)
        self.c.post("/loans/L1/deposit/pieces/NOPE/ruling",
                    {"deduction": 0}, expect=404)
        # The one final ruling: 8000 kept as compensation.
        _, d = self.c.post("/loans/L1/deposit/pieces/BAT-1/ruling",
                           {"deduction": 8000, "reason": "repair cost"}, 200)
        bat = next(p for p in d["pieces"] if p["serial"] == "BAT-1")
        self.assertEqual(bat["state"], "ruled")
        self.assertEqual(bat["retention"], 8000)
        self.assertEqual(bat["ruling"]["deduction"], 8000)
        self.assertEqual(d["accounting"]["final_deductions"], 8000)
        self.assertEqual(d["accounting"]["available_total"], 52000)
        # Exactly one final ruling: a second one is refused forever.
        self.c.post("/loans/L1/deposit/pieces/BAT-1/ruling",
                    {"deduction": 9000}, expect=409)
        # Even a later re-inspection pass that shelves the piece cannot change
        # the already determined amount.
        self.ca.post("/returns/rk-bat/inspection",
                     {"id": "insp-bat-repass", "verdict": "pass",
                      "note": "repaired, passes"}, 201)
        self.c.post("/counters/counter-A/sync", {}, 200)
        d = self.deposit_view()
        bat = next(p for p in d["pieces"] if p["serial"] == "BAT-1")
        self.assertEqual(bat["basis"]["desk_status"], "shelved")
        self.assertEqual([e["verdict"] for e in bat["basis"]["inspections"]],
                         ["fail", "pass"])
        self.assertEqual(bat["state"], "ruled")
        self.assertEqual(bat["retention"], 8000)
        self.assertEqual(bat["ruling"]["deduction"], 8000)
        # Redelivery of the original intake (same stable id) changes nothing.
        self.ca.post("/returns", {"id": "rk-bat", "receipt_id": receipt["id"],
                                  "serial": "BAT-1", "member_id": "mei"}, 200)
        self.c.post("/counters/counter-A/sync", {}, 200)
        d = self.deposit_view()
        bat = next(p for p in d["pieces"] if p["serial"] == "BAT-1")
        self.assertEqual(bat["state"], "ruled")
        self.assertEqual(bat["ruling"]["deduction"], 8000)

    def test_ruling_may_deduct_zero(self):
        self.drill_pass_bat_fail()
        _, d = self.c.post("/loans/L1/deposit/pieces/BAT-1/ruling",
                           {"deduction": 0, "reason": "waived"}, 200)
        bat = next(p for p in d["pieces"] if p["serial"] == "BAT-1")
        self.assertEqual(bat["state"], "ruled")
        self.assertEqual(bat["retention"], 0)
        # The whole cap becomes refundable: drill 40000 + battery 20000.
        self.assertEqual(d["accounting"]["final_deductions"], 0)
        self.assertEqual(d["accounting"]["unreleased_retention"], 0)
        self.assertEqual(d["accounting"]["available_total"], 60000)

    def test_generation_safety_old_deposit_fixed_and_new_loan_not_settled(self):
        receipt1 = self.drill_pass_bat_fail("L1")
        # Rule L1's battery, then let it pass re-inspection and shelf so the
        # serial can be issued again through the normal flow.
        self.c.post("/loans/L1/deposit/pieces/BAT-1/ruling",
                    {"deduction": 3000, "reason": "damage"}, 200)
        self.ca.post("/returns/rk-bat/inspection",
                     {"id": "insp-bat-repass", "verdict": "pass"}, 201)
        self.c.post("/counters/counter-A/sync", {}, 200)
        d1_before = self.deposit_view("L1")
        drill1 = next(p for p in d1_before["pieces"] if p["serial"] == "DRILL-1")
        bat1 = next(p for p in d1_before["pieces"] if p["serial"] == "BAT-1")
        self.assertEqual((drill1["state"], drill1["retention"]), ("released", 0))
        self.assertEqual((bat1["state"], bat1["retention"]), ("ruled", 3000))

        # New loan L2 uses the same serial DRILL-1 (shelved at counter-A).
        self.create_loan("L2", items={"tt-drill": 1})
        self.confirm_deposit("L2", body={
            "caps": {"tt-drill": 40000},
            "payments": [{"credential": "WX-CRED-E", "source": "s",
                          "amount": 40000}]})
        receipt2 = self.authorize_and_handover("L2")
        self.assertIn("DRILL-1", receipt2["serials"])

        # Old receipt's redelivery and a fresh stale claim for DRILL-1...
        self.ca.post("/returns", {"id": "rk-drill-old-redeliver",
                                  "receipt_id": receipt1["id"], "serial": "DRILL-1",
                                  "member_id": "mei"}, 201)
        self.ca.post("/returns", {"id": "rk-drill-stale",
                                  "receipt_id": receipt1["id"], "serial": "DRILL-1",
                                  "member_id": "mei"}, 201)
        self.c.post("/counters/counter-A/sync", {}, 200)

        # The old deposit's determined amounts are untouched...
        d1 = self.deposit_view("L1")
        drill1 = next(p for p in d1["pieces"] if p["serial"] == "DRILL-1")
        bat1 = next(p for p in d1["pieces"] if p["serial"] == "BAT-1")
        self.assertEqual((drill1["state"], drill1["retention"]), ("released", 0))
        self.assertEqual((bat1["state"], bat1["retention"]), ("ruled", 3000))
        # ...the stale new claim is a generation conflict...
        stale = self.c.get("/returns/rk-drill-stale", 200)[1]
        self.assertEqual(stale["status"], "conflict")
        self.assertEqual(stale["reason"], "stale_generation")
        # ...and the new loan's deposit is NOT settled by the old intakes.
        d2 = self.deposit_view("L2")
        drill2 = next(p for p in d2["pieces"] if p["serial"] == "DRILL-1")
        self.assertEqual(drill2["state"], "outstanding")
        self.assertEqual(drill2["retention"], 40000)
        self.assertEqual(d2["accounting"]["available_total"], 0)


class RefundQuotaTests(Base):
    def test_credential_and_order_ceilings(self):
        self.drill_pass_bat_fail()  # order available 40000; Alice 40000; Bob 20000
        self.refund("L1", "RF-A1", ALICE, 30000, expect=201)
        # Alice has 10000 left on her credential.
        self.refund("L1", "RF-A2", ALICE, 10001, expect=409)
        self.refund("L1", "RF-A2", ALICE, 10000, expect=201)
        # Alice is exhausted; the order also has 0 left (40000 released total).
        self.refund("L1", "RF-A3", ALICE, 1, expect=409)
        self.refund("L1", "RF-B1", BOB, 1, expect=409)
        # Unknown credential and malformed amounts.
        self.refund("L1", "RF-X", "NO-SUCH-CRED", 100, expect=400)
        self.c.post("/loans/L1/deposit/refunds",
                    {"application_id": "RF-Z", "credential": BOB, "amount": 0}, 400)

    def test_split_refunds_across_two_credentials_and_full_settlement(self):
        self.three_piece_world()
        # Drill released 40000; battery fail pending 20000; cord unreturned 20000.
        d = self.deposit_view()
        self.assertEqual(d["accounting"]["available_total"], 40000)
        self.refund("L1", "RF-1", ALICE, 25000, expect=201)
        self.refund("L1", "RF-2", BOB, 15000, expect=201)
        d = self.deposit_view()
        self.assertEqual(d["accounting"]["refunded_total"], 40000)
        self.assertEqual(d["accounting"]["available_total"], 0)
        alice = next(p for p in d["payments"] if p["credential"] == ALICE)
        bob = next(p for p in d["payments"] if p["credential"] == BOB)
        self.assertEqual((alice["refunded"], alice["available"]), (25000, 25000))
        self.assertEqual((bob["refunded"], bob["available"]), (15000, 15000))

    def three_piece_world(self):
        self.create_loan("L1", items={"tt-drill": 1, "tt-bat": 1, "tt-cord": 1})
        self.confirm_deposit("L1", body=self.three_piece_deposit())
        receipt = self.authorize_and_handover("L1")
        self.return_piece("DRILL-1", receipt, "d", "pass")
        self.return_piece("BAT-1", receipt, "b", "fail")
        return receipt

    def test_application_id_is_idempotent_and_cannot_change_refund(self):
        self.drill_pass_bat_fail()
        self.refund("L1", "R1", ALICE, 10000, expect=201)
        st, replay = self.c.post("/loans/L1/deposit/refunds",
                                 {"application_id": "R1", "credential": ALICE,
                                  "amount": 10000}, 200)
        self.assertTrue(replay["idempotent"])
        self.assertEqual(replay["refund"]["status"], "succeeded")
        # Same application number, different amount / credential -> 409.
        self.refund("L1", "R1", ALICE, 999, expect=409)
        self.c.post("/loans/L1/deposit/refunds",
                     {"application_id": "R1", "credential": BOB, "amount": 10000}, 409)
        # Exactly one refund on the desk and one payment record.
        d = self.deposit_view()
        self.assertEqual([r["application_id"] for r in d["refunds"]].count("R1"), 1)
        pres = self.pc.get("/refunds/R1", 200)[1]
        self.assertEqual(pres["amount"], 10000)
        self.assertEqual(pres["status"], "succeeded")
        # The payment service itself rejects a mutated replay too.
        st, err = self.pc.post("/refunds",
                               {"application_id": "R1", "credential": BOB,
                                "amount": 10000}, expect=409)

    def test_late_success_keeps_quota_occupied_until_requery_confirms(self):
        self.drill_pass_bat_fail()
        self.pc.post("/admin/behavior",
                     {"application_id": "RLATE", "behavior": "late_success"}, 200)
        t0 = time.time()
        _, created = self.refund("L1", "RLATE", ALICE, 10000, expect=201)
        self.assertGreaterEqual(time.time() - t0, 1.0)
        self.assertEqual(created["refund"]["status"], "unknown")
        d = self.deposit_view()
        acct = d["accounting"]
        self.assertEqual(acct["pending_occupied"], 10000)
        self.assertEqual(acct["available_total"], 30000)  # 40000 released - 10000
        alice = next(p for p in d["payments"] if p["credential"] == ALICE)
        self.assertEqual(alice["pending_or_unknown"], 10000)
        self.assertEqual(alice["available"], 30000)
        # The payment side already moved the money and recorded success.
        pres = self.pc.get("/refunds/RLATE", 200)[1]
        self.assertEqual(pres["status"], "succeeded")
        # Re-query converges the desk; occupation never dropped in between.
        q = self.c.post("/refunds/RLATE/query", {}, 200)[1]["refund"]
        self.assertEqual(q["status"], "succeeded")
        d = self.deposit_view()
        self.assertEqual(d["accounting"]["refunded_total"], 10000)
        self.assertEqual(d["accounting"]["pending_occupied"], 0)
        self.assertEqual(d["accounting"]["available_total"], 30000)

    def test_silent_then_confirmed_failure_releases_quota(self):
        self.drill_pass_bat_fail()  # Bob has 20000 fully available
        self.pc.post("/admin/behavior",
                     {"application_id": "RFNO", "behavior": "silent"}, 200)
        _, created = self.refund("L1", "RFNO", BOB, 20000, expect=201)
        self.assertEqual(created["refund"]["status"], "unknown")
        d = self.deposit_view()
        self.assertEqual(d["accounting"]["pending_occupied"], 20000)
        self.assertEqual(d["accounting"]["available_total"], 20000)
        # Requery while the channel still has no final result: stays occupied.
        q = self.c.post("/refunds/RFNO/query", {}, 200)[1]["refund"]
        self.assertEqual(q["status"], "unknown")
        # The channel then determines failure -> quota is released.
        self.pc.post("/admin/refunds/RFNO/resolve",
                     {"status": "failed", "reason": "account closed"}, 200)
        q = self.c.post("/refunds/RFNO/query", {}, 200)[1]["refund"]
        self.assertEqual(q["status"], "failed")
        d = self.deposit_view()
        self.assertEqual(d["accounting"]["failed_total"], 20000)
        self.assertEqual(d["accounting"]["pending_occupied"], 0)
        self.assertEqual(d["accounting"]["available_total"], 40000)
        bob = next(p for p in d["payments"] if p["credential"] == BOB)
        self.assertEqual(bob["available"], 20000)
        # The released quota can back a brand-new application.
        self.refund("L1", "RFNEW", BOB, 20000, expect=201)
        records = {r["application_id"]: r["status"]
                   for r in self.pc.get("/refunds", 200)[1]}
        self.assertEqual(records["RFNO"], "failed")
        self.assertEqual(records["RFNEW"], "succeeded")

    def test_concurrent_distinct_applications_cannot_over_refund(self):
        self.drill_pass_bat_fail()  # refundable order/Alice ceiling = 40000
        outcomes = []
        lock = threading.Lock()

        def worker(i):
            st, _ = self.c.post("/loans/L1/deposit/refunds",
                                {"application_id": f"RC-{i:02d}",
                                 "credential": ALICE, "amount": 7000})
            with lock:
                outcomes.append(st)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        accepted = [s for s in outcomes if s == 201]
        rejected = [s for s in outcomes if s == 409]
        # 5 * 7000 = 35000 fits; a sixth would exceed the 40000 ceiling.
        self.assertEqual(len(accepted), 5)
        self.assertEqual(len(rejected), 7)
        d = self.deposit_view()
        self.assertEqual(d["accounting"]["refund_used"], 35000)
        self.assertEqual(d["accounting"]["available_total"], 5000)
        self.assertEqual(len(self.pc.get("/refunds", 200)[1]), 5)

    def test_concurrent_same_application_id_refunds_once(self):
        self.drill_pass_bat_fail()
        responses = []
        lock = threading.Lock()

        def worker():
            st, payload = self.c.post(
                "/loans/L1/deposit/refunds",
                {"application_id": "RACE-SAME", "credential": ALICE,
                 "amount": 10000})
            with lock:
                responses.append((st, payload.get("idempotent", False)))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        created = [r for r in responses if r[0] == 201]
        replays = [r for r in responses if r[0] == 200 and r[1]]
        self.assertEqual(len(created), 1)
        self.assertEqual(len(replays), 7)
        d = self.deposit_view()
        same = [r for r in d["refunds"] if r["application_id"] == "RACE-SAME"]
        self.assertEqual(len(same), 1)
        self.assertEqual(same[0]["status"], "succeeded")
        pres = [r for r in self.pc.get("/refunds", 200)[1]
                if r["application_id"] == "RACE-SAME"]
        self.assertEqual(len(pres), 1)


class RestartTests(Base):
    def test_both_sides_restart_and_sync_converges_unknown_refund(self):
        self.drill_pass_bat_fail()
        self.pc.post("/admin/behavior",
                     {"application_id": "RR-RESTART", "behavior": "late_success"}, 200)
        _, created = self.refund("L1", "RR-RESTART", ALICE, 10000, expect=201)
        self.assertEqual(created["refund"]["status"], "unknown")

        # Restart the reception desk from its state file...
        self.srv.shutdown()
        self.srv.server_close()
        new_srv = WorkshopServer(("127.0.0.1", self.port), self.state)
        new_srv.store.path = self.state
        threading.Thread(target=new_srv.serve_forever, daemon=True).start()
        self.__class__.srv = new_srv
        self.srv = new_srv
        # ...and the payment service from its own state file.
        self.pay.stop()
        self.pay.start()
        self.c = Client(self.base)
        self.pc = Client(self.pay.base)

        d = self.deposit_view()
        rr = next(r for r in d["refunds"] if r["application_id"] == "RR-RESTART")
        self.assertEqual(rr["status"], "unknown")
        # The payment side durably kept the succeeded refund.
        pres = self.pc.get("/refunds/RR-RESTART", 200)[1]
        self.assertEqual(pres["status"], "succeeded")
        report = self.c.post("/deposits/refunds/sync", {}, 200)[1]
        self.assertIn("RR-RESTART", report["succeeded"])
        rr = next(r for r in self.deposit_view()["refunds"]
                  if r["application_id"] == "RR-RESTART")
        self.assertEqual(rr["status"], "succeeded")
        # A replay after restart is still the same single refund.
        st, rep = self.c.post("/loans/L1/deposit/refunds",
                              {"application_id": "RR-RESTART", "credential": ALICE,
                               "amount": 10000}, 200)
        self.assertTrue(rep["idempotent"])
        self.assertEqual(len(self.pc.get("/refunds", 200)[1]), 1)


if __name__ == "__main__":
    unittest.main()

import os
import tempfile
import unittest

from refund_agent.config import Settings
from refund_agent.reviewer_app import create_app
from refund_agent.runtime import build_runtime
from tests.helpers import ticket


class ReviewerAppTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp(prefix="refund_ui_")
        self.rt = build_runtime(Settings(db_path=os.path.join(d, "ui.sqlite")), engine_name="builtin", sleep=lambda s: None)
        self.client = create_app(self.rt).test_client()
        self.rt.engine.start(ticket("T-1"))

    def test_list_page_shows_required_columns(self):
        html = self.client.get("/").get_data(as_text=True)
        for col in ["Ticket", "Shopper", "Order", "Order total", "Requested", "Reason", "Agent recommendation",
                    "Approval", "Payment", "Previous attempts"]:
            self.assertIn(col, html)
        self.assertIn("T-1", html)

    def test_detail_page_has_approve_and_reject(self):
        html = self.client.get("/ticket/T-1").get_data(as_text=True)
        self.assertIn("Approve $100.00", html)
        self.assertIn("Reject", html)

    def test_approve_records_identity_decision_timestamp_and_pays_once(self):
        r = self.client.post("/ticket/T-1/decision", data={"decision": "approve", "reviewer": "dana"})
        self.assertEqual(r.status_code, 302)
        a = self.rt.store.active_approval("T-1")
        self.assertEqual((a["reviewer"], a["decision"]), ("dana", "approved"))
        self.assertTrue(a["decided_at"])
        s = self.rt.store.get_state("T-1")
        self.assertEqual((s["outcome"], s["payment_status"]), ("completed", "succeeded"))
        self.assertEqual(len(self.rt.store.conn.execute("SELECT * FROM provider_payments").fetchall()), 1)

    def test_reject_records_decision_and_does_not_pay(self):
        self.client.post("/ticket/T-1/decision", data={"decision": "reject", "reviewer": "dana"})
        self.assertEqual(self.rt.store.active_approval("T-1")["decision"], "rejected")
        self.assertEqual(self.rt.store.conn.execute("SELECT COUNT(*) FROM provider_payments").fetchone()[0], 0)

    def test_missing_reviewer_is_refused(self):
        r = self.client.post("/ticket/T-1/decision", data={"decision": "approve", "reviewer": "  "})
        self.assertEqual(r.status_code, 400)
        self.assertIsNone(self.rt.store.active_approval("T-1"))

    def test_invalid_decision_is_refused(self):
        r = self.client.post("/ticket/T-1/decision", data={"decision": "maybe", "reviewer": "dana"})
        self.assertEqual(r.status_code, 400)

    def test_payment_blocked_when_previous_status_unknown(self):
        self.rt.engine.start(ticket("T-2", attempted=True))          # paused: payment status unknown
        page = self.client.get("/ticket/T-2").get_data(as_text=True)
        self.assertIn("Payment blocked", page)
        self.assertNotIn("Approve $", page)
        r = self.client.post("/ticket/T-2/decision", data={"decision": "approve", "reviewer": "dana"})
        self.assertEqual(r.status_code, 409)
        self.assertIsNone(self.rt.store.active_approval("T-2"))
        self.assertEqual(self.rt.store.conn.execute("SELECT COUNT(*) FROM provider_payments").fetchone()[0], 0)

    def test_second_decision_after_completion_is_refused(self):
        self.client.post("/ticket/T-1/decision", data={"decision": "approve", "reviewer": "dana"})
        r = self.client.post("/ticket/T-1/decision", data={"decision": "approve", "reviewer": "eve"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.rt.store.conn.execute("SELECT COUNT(*) FROM provider_payments").fetchone()[0], 1)

    def test_unknown_ticket_is_404(self):
        self.assertEqual(self.client.get("/ticket/NOPE").status_code, 404)

    def test_html_is_escaped(self):
        t = ticket("T-3"); t["ticket_message"] = "<script>alert(1)</script>"
        self.rt.engine.start(t)
        self.assertNotIn("<script>alert(1)</script>", self.client.get("/ticket/T-3").get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()

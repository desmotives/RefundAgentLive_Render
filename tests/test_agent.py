"""Core behaviour tests for the built-in engine (the LangGraph wiring has its own test module)."""
import unittest

from refund_agent import nodes
from refund_agent.errors import SimulatedCrash
from refund_agent.faults import FaultInjector
from refund_agent.store import idempotency_key
from tests.helpers import Env, ticket


class HappyPathAndApproval(unittest.TestCase):
    def test_stops_at_approval_and_pays_nothing_before_it(self):
        e = Env()
        s = e.engine.start(ticket())
        self.assertEqual(s["outcome"], "waiting_for_approval")
        self.assertEqual(s["approval_status"], "pending")
        self.assertEqual(s["ticket_category"], "product_issue")
        self.assertEqual(s["order_status"], "valid")
        self.assertEqual(s["refund_amount"], "100.00")
        self.assertEqual(e.payments(), [])

    def test_approval_then_exactly_one_payment_and_notification(self):
        e = Env()
        e.engine.start(ticket())
        rec = e.approve("T-1", "alice")
        s = e.engine.resume("T-1")
        self.assertEqual((s["outcome"], s["payment_status"], s["notification_status"]), ("completed", "succeeded", "sent"))
        self.assertEqual(s["approval_ref"], rec["approval_ref"])
        self.assertEqual(len(e.payments("T-1")), 1)
        self.assertEqual(e.payments("T-1")[0]["idempotency_key"], idempotency_key("T-1"))

    def test_every_ticket_needs_approval_even_when_dataset_says_otherwise(self):
        e = Env()
        t = ticket(reason="changed_mind")
        t["needs_human_approval"] = False
        s = e.engine.start(t)
        self.assertEqual(s["outcome"], "waiting_for_approval")
        self.assertEqual(e.payments(), [])

    def test_reject_means_no_payment(self):
        e = Env()
        e.engine.start(ticket())
        e.approve("T-1", "alice", decision="rejected")
        s = e.engine.resume("T-1")
        self.assertEqual((s["outcome"], s["payment_status"]), ("completed", "not_required"))
        self.assertEqual(e.payments(), [])
        self.assertEqual(e.store.conn.execute("SELECT kind FROM notifications").fetchone()[0], "refund_declined")

    def test_reviewer_identity_decision_and_timestamp_recorded(self):
        e = Env()
        e.engine.start(ticket())
        rec = e.approve("T-1", "  bob  ")
        self.assertEqual(rec["reviewer"], "bob")
        self.assertEqual(rec["decision"], "approved")
        self.assertTrue(rec["decided_at"])
        with self.assertRaises(ValueError):
            e.store.record_approval(e.store.get_state("T-1"), "approved", "  ")


class CheckpointRecovery(unittest.TestCase):
    def test_state_saved_after_every_completed_node(self):
        e = Env()
        e.engine.start(ticket())
        e.approve("T-1")
        e.engine.resume("T-1")
        nodes_logged = [r[0] for r in e.store.conn.execute(
            "SELECT node FROM checkpoint_log WHERE ticket_id='T-1' ORDER BY id")]
        for n in nodes.NODE_ORDER:
            self.assertIn(n, nodes_logged)

    def test_restart_while_waiting_then_complete(self):
        e = Env()
        e.engine.start(ticket())
        e.restart()                                         # new process objects, same database
        self.assertEqual(e.store.load_checkpoint("T-1")["next_node"], "approval_gate")
        e.approve("T-1")
        s = e.engine.resume("T-1")
        self.assertEqual(s["outcome"], "completed")
        self.assertEqual(len(e.payments()), 1)

    def test_approval_survives_restart(self):
        e = Env()
        e.engine.start(ticket())
        ref = e.approve("T-1")["approval_ref"]
        e.restart()
        self.assertEqual(e.store.active_approval("T-1")["approval_ref"], ref)

    def test_start_on_existing_ticket_resumes_not_restarts(self):
        e = Env()
        e.engine.start(ticket())
        e.approve("T-1")
        e.engine.resume("T-1")
        e.engine.start(ticket())                            # same ticket again
        self.assertEqual(e.committed_calls("T-1"), 1)

    def test_crash_immediately_after_approval(self):
        e = Env()
        e.engine.start(ticket())
        e.approve("T-1")
        e.faults.add_crash_before("T-1", "issue_refund")
        with self.assertRaises(SimulatedCrash):
            e.engine.resume("T-1")
        self.assertEqual(e.payments(), [])                  # died before paying
        self.assertEqual(e.store.load_checkpoint("T-1")["next_node"], "issue_refund")
        e.restart()
        s = e.engine.resume("T-1")
        self.assertEqual((s["outcome"], s["payment_status"]), ("completed", "succeeded"))
        self.assertEqual(len(e.payments("T-1")), 1)

    def test_crash_during_payment_recovers_without_second_payment(self):
        e = Env()
        e.engine.start(ticket())
        e.approve("T-1")
        e.faults.add_payment_fault("T-1", "crash_during")
        with self.assertRaises(SimulatedCrash):
            e.engine.resume("T-1")
        self.assertEqual(len(e.payments("T-1")), 1)        # the money did move
        self.assertEqual(e.store.ledger_get(idempotency_key("T-1"))["status"], "submitted")
        e.restart()
        s = e.engine.resume("T-1")
        self.assertEqual(s["payment_status"], "already_paid")
        self.assertIn("recovered after crash", s["payment_note"])
        self.assertEqual(s["outcome"], "completed")
        self.assertEqual(e.committed_calls("T-1"), 1)       # still exactly one commit
        self.assertEqual(e.store.ledger_get(idempotency_key("T-1"))["status"], "succeeded")


class DuplicatePaymentPrevention(unittest.TestCase):
    def test_provider_returns_same_payment_for_same_key(self):
        e = Env()
        a = e.provider.refund("refund:X", "X", "5.00")
        b = e.provider.refund("refund:X", "X", "5.00")
        self.assertEqual(a["reference"], b["reference"])
        self.assertTrue(b["idempotent_replay"])
        self.assertEqual(len(e.payments("X")), 1)

    def test_provider_rejects_key_reuse_with_different_amount(self):
        from refund_agent.errors import ApiError
        e = Env()
        e.provider.refund("refund:X", "X", "5.00")
        with self.assertRaises(ApiError) as cm:
            e.provider.refund("refund:X", "X", "6.00")
        self.assertEqual(cm.exception.status, 409)

    def test_rerunning_issue_refund_on_a_paid_ticket_does_not_pay_again(self):
        e = Env()
        e.engine.start(ticket())
        e.approve("T-1")
        s = e.engine.resume("T-1")
        again = nodes.issue_refund(s, e.deps)
        self.assertEqual(again["payment_status"], "already_paid")
        self.assertEqual(e.committed_calls("T-1"), 1)

    def test_resuming_a_completed_ticket_is_a_noop(self):
        e = Env()
        e.engine.start(ticket())
        e.approve("T-1")
        e.engine.resume("T-1")
        e.engine.resume("T-1"); e.engine.resume("T-1")
        self.assertEqual(e.committed_calls("T-1"), 1)
        self.assertEqual(e.store.conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0], 1)

    def test_idempotency_key_is_stable_and_derived_only_from_ticket_id(self):
        self.assertEqual(idempotency_key("RT-1001"), "refund:RT-1001")
        e = Env()
        e.engine.start(ticket()); e.approve("T-1")
        e.faults.add_crash_before("T-1", "issue_refund")
        with self.assertRaises(SimulatedCrash):
            e.engine.resume("T-1")
        e.restart(); e.engine.resume("T-1")
        keys = {r[0] for r in e.store.conn.execute("SELECT idempotency_key FROM provider_calls")}
        self.assertEqual(keys, {"refund:T-1"})

    def test_lost_response_after_commit_is_not_resent(self):
        e = Env()
        e.engine.start(ticket()); e.approve("T-1")
        e.faults.add_payment_fault("T-1", "error_after_commit")
        s = e.engine.resume("T-1")
        self.assertEqual(s["payment_status"], "already_paid")
        self.assertIn("found via status check", s["payment_note"])
        self.assertEqual(e.committed_calls("T-1"), 1)
        self.assertEqual(len(e.payments("T-1")), 1)

    def test_attempted_in_original_run_with_no_provider_record_pauses_without_paying(self):
        e = Env()
        s = e.engine.start(ticket(attempted=True))
        self.assertEqual(s["outcome"], "paused_for_investigation")
        self.assertEqual(s["payment_status"], "unknown")
        self.assertEqual(s["previous_payment_attempts"], 1)
        self.assertEqual(e.store.conn.execute("SELECT COUNT(*) FROM provider_calls").fetchone()[0], 0)
        self.assertEqual(e.payments(), [])
        self.assertIsNone(e.store.active_approval("T-1"))   # no approval is even requested

    def test_provider_processing_status_pauses(self):
        e = Env()
        e.provider.seed("refund:T-1", "T-1", "100.00", "processing")
        s = e.engine.start(ticket(attempted=True))
        self.assertEqual(s["outcome"], "paused_for_investigation")
        self.assertEqual(e.committed_calls("T-1"), 0)

    def test_existing_succeeded_refund_is_recorded_not_repaid(self):
        e = Env()
        e.provider.seed("refund:T-1", "T-1", "100.00", "succeeded")
        e.engine.start(ticket(attempted=True))
        e.approve("T-1")
        s = e.engine.resume("T-1")
        self.assertEqual((s["outcome"], s["payment_status"]), ("completed", "already_paid"))
        self.assertEqual(e.committed_calls("T-1"), 0)
        self.assertEqual(len(e.payments("T-1")), 1)

    def test_rejecting_a_ticket_that_already_has_a_refund_pauses_for_investigation(self):
        e = Env()
        e.provider.seed("refund:T-1", "T-1", "100.00", "succeeded")
        e.engine.start(ticket(attempted=True))
        e.approve("T-1", decision="rejected")
        s = e.engine.resume("T-1")
        self.assertEqual(s["outcome"], "paused_for_investigation")

    def test_status_check_failure_at_payment_time_pauses(self):
        e = Env()
        e.engine.start(ticket()); e.approve("T-1")
        e.faults.add_lookup_fault("T-1", count=3)           # lookup fails on every attempt in issue_refund
        s = e.engine.resume("T-1")
        self.assertEqual(s["outcome"], "paused_for_investigation")
        self.assertEqual(e.payments(), [])


class ApprovalValidation(unittest.TestCase):
    def test_payment_blocked_without_any_approval(self):
        e = Env()
        s = e.engine.start(ticket())
        out = nodes.issue_refund(s, e.deps)
        self.assertEqual(out["payment_status"], "blocked")
        self.assertEqual(out["outcome"], "waiting_for_approval")
        self.assertEqual(e.payments(), [])

    def test_rejected_decision_cannot_be_used_to_pay(self):
        e = Env()
        s = e.engine.start(ticket()); e.approve("T-1", decision="rejected")
        out = nodes.issue_refund(s, e.deps)
        self.assertEqual(out["payment_status"], "blocked")
        self.assertEqual(e.payments(), [])

    def test_approval_for_a_different_amount_is_invalid(self):
        e = Env()
        s = e.engine.start(ticket()); e.approve("T-1")
        changed = {**s, "refund_amount": "90.00"}
        out = nodes.issue_refund(changed, e.deps)
        self.assertEqual(out["payment_status"], "blocked")
        self.assertEqual(e.payments(), [])
        self.assertEqual(e.store.conn.execute("SELECT superseded_reason FROM approvals").fetchone()[0], "amount_mismatch")

    def test_approval_bound_to_order_and_shopper(self):
        e = Env()
        s = e.engine.start(ticket()); e.approve("T-1")
        for field in ("order_id", "shopper_id"):
            out = nodes.issue_refund({**s, field: "OTHER"}, e.deps)
            self.assertEqual(out["payment_status"], "blocked", field)
            e.approve("T-1")                                # re-approve for the next loop
        self.assertEqual(e.payments(), [])

    def test_invalidated_approval_sends_ticket_back_to_the_gate(self):
        e = Env()
        e.engine.start(ticket()); e.approve("T-1")
        # approval gets recorded against an amount that no longer matches the ticket state
        e.store.conn.execute("UPDATE approvals SET refund_amount='1.00' WHERE ticket_id='T-1'")
        s = e.engine.resume("T-1")
        self.assertEqual(s["outcome"], "waiting_for_approval")
        self.assertEqual(s["approval_status"], "invalid")
        self.assertEqual(e.payments(), [])
        e.approve("T-1")                                    # fresh, matching approval
        self.assertEqual(e.engine.resume("T-1")["outcome"], "completed")


class AmountsAboveOrderTotal(unittest.TestCase):
    def test_flagged_for_manual_review_and_capped(self):
        e = Env()
        s = e.engine.start(ticket("RT-1038", total="42.50", requested="48.00"))
        self.assertEqual(s["refund_amount"], "42.50")
        self.assertIn("requested_exceeds_order_total", s["flags"])
        self.assertEqual(s["recommendation"], "manual_review")
        self.assertEqual(s["outcome"], "waiting_for_approval")
        e.approve("RT-1038")
        s = e.engine.resume("RT-1038")
        self.assertEqual(e.payments("RT-1038")[0]["amount"], "42.50")

    def test_payment_node_refuses_amount_above_total_even_if_upstream_is_wrong(self):
        e = Env()
        s = e.engine.start(ticket(total="50.00", requested="50.00"))
        bad = {**s, "refund_amount": "60.00"}
        e.store.record_approval(bad, "approved", "alice")   # approval even matches the bad amount
        out = nodes.issue_refund(bad, e.deps)
        self.assertEqual(out["outcome"], "paused_for_investigation")
        self.assertEqual(e.payments(), [])


class ApiRetryBehaviour(unittest.TestCase):
    def test_two_529s_then_success_uses_2s_and_4s_waits_with_jitter(self):
        e = Env()
        e.faults.add_api_fault("T-1", "classify_ticket", count=2, status=529, error_type="overloaded_error")
        s = e.engine.start(ticket())
        self.assertEqual(s["ticket_category"], "product_issue")
        self.assertEqual(len(e.sleeps), 2)
        self.assertTrue(2.0 <= e.sleeps[0] < 2.5 + 1e-9, e.sleeps)
        self.assertTrue(4.0 <= e.sleeps[1] < 4.5 + 1e-9, e.sleeps)

    def test_three_failures_stop_after_three_attempts_and_ticket_is_resumable(self):
        e = Env()
        e.faults.add_api_fault("T-1", "check_order", count=4, status=500, error_type="api_error")
        s = e.engine.start(ticket())
        self.assertEqual((s["outcome"], s["failed_node"]), ("failed", "check_order"))
        self.assertEqual(len(e.sleeps), 2)                  # 3 attempts = 2 waits
        self.assertEqual(e.store.load_checkpoint("T-1")["next_node"], "check_order")
        s = e.engine.resume("T-1")                          # 1 fault left: fails once, then succeeds
        self.assertEqual(s["outcome"], "waiting_for_approval")

    def test_retry_after_header_is_respected(self):
        e = Env()
        e.faults.add_api_fault("T-1", "classify_ticket", count=1, retry_after=30)
        e.engine.start(ticket())
        self.assertGreaterEqual(e.sleeps[0], 30)

    def test_x_should_retry_false_stops_immediately(self):
        e = Env()
        e.faults.add_api_fault("T-1", "classify_ticket", count=1, should_retry=False)
        s = e.engine.start(ticket())
        self.assertEqual(s["outcome"], "failed")
        self.assertEqual(e.sleeps, [])

    def test_x_should_retry_true_allows_retry_of_other_status(self):
        e = Env()
        e.faults.add_api_fault("T-1", "classify_ticket", count=1, status=503, error_type="x", should_retry=True)
        s = e.engine.start(ticket())
        self.assertEqual(s["outcome"], "waiting_for_approval")
        self.assertEqual(len(e.sleeps), 1)

    def test_unlisted_status_without_header_is_not_retried(self):
        e = Env()
        e.faults.add_api_fault("T-1", "classify_ticket", count=1, status=401, error_type="authentication_error")
        s = e.engine.start(ticket())
        self.assertEqual(s["outcome"], "failed")
        self.assertEqual(e.sleeps, [])

    def test_payment_error_before_commit_retries_with_same_key_after_status_check(self):
        e = Env()
        e.engine.start(ticket()); e.approve("T-1")
        e.faults.add_payment_fault("T-1", "error_before_commit", count=2, status=529, error_type="overloaded_error")
        s = e.engine.resume("T-1")
        self.assertEqual((s["outcome"], s["payment_status"]), ("completed", "succeeded"))
        self.assertEqual(e.committed_calls("T-1"), 1)
        self.assertEqual(len(e.sleeps), 2)

    def test_payment_that_keeps_failing_fails_the_node_without_paying_and_can_resume(self):
        e = Env()
        e.engine.start(ticket()); e.approve("T-1")
        e.faults.add_payment_fault("T-1", "error_before_commit", count=3)
        s = e.engine.resume("T-1")
        self.assertEqual((s["outcome"], s["failed_node"]), ("failed", "issue_refund"))
        self.assertEqual(e.payments(), [])
        s = e.engine.resume("T-1")
        self.assertEqual(s["outcome"], "completed")
        self.assertEqual(len(e.payments()), 1)

    def test_payment_error_with_non_final_provider_status_pauses_instead_of_retrying(self):
        e = Env()
        e.engine.start(ticket()); e.approve("T-1")
        e.provider.seed("refund:T-1", "T-1", "100.00", "processing")
        e.faults.add_payment_fault("T-1", "error_before_commit", count=1)
        s = e.engine.resume("T-1")
        self.assertEqual(s["outcome"], "paused_for_investigation")
        self.assertEqual(e.committed_calls("T-1"), 0)


class ResumeWithoutPriorPaymentAttempts(unittest.TestCase):
    def test_failed_ticket_with_no_previous_attempt_resumes_and_completes(self):
        e = Env()
        e.faults.add_api_fault("T-1", "decide_refund", count=3)
        s = e.engine.start(ticket())
        self.assertEqual(s["outcome"], "failed")
        self.assertEqual(s["previous_payment_attempts"], 0)
        e.restart()
        s = e.engine.resume("T-1")
        self.assertEqual(s["outcome"], "waiting_for_approval")
        self.assertEqual(s["previous_payment_attempts"], 0)
        e.approve("T-1")
        self.assertEqual(e.engine.resume("T-1")["outcome"], "completed")

    def test_notification_failure_after_payment_never_repays(self):
        e = Env()
        e.faults.add_api_fault("T-1", "notify_shopper", count=3)
        e.engine.start(ticket()); e.approve("T-1")
        s = e.engine.resume("T-1")
        self.assertEqual((s["outcome"], s["failed_node"]), ("failed", "notify_shopper"))
        self.assertEqual(len(e.payments()), 1)
        s = e.engine.resume("T-1")
        self.assertEqual(s["outcome"], "completed")
        self.assertEqual(e.committed_calls("T-1"), 1)


if __name__ == "__main__":
    unittest.main()

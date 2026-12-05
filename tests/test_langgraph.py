"""LangGraph wiring tests. They skip automatically when langgraph is not installed.

    pip install -r requirements.txt && python -m unittest tests.test_langgraph -v
"""
import os
import random
import tempfile
import unittest

from refund_agent.config import Settings
from refund_agent.errors import SimulatedCrash
from refund_agent.faults import FaultInjector
from refund_agent.interrupt import HAVE_LANGGRAPH
from refund_agent.runtime import build_runtime
from tests.helpers import ticket


@unittest.skipUnless(HAVE_LANGGRAPH, "langgraph is not installed")
class LangGraphEngineTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp(prefix="refund_lg_")
        self.settings = Settings(db_path=os.path.join(d, "app.sqlite"),
                                 checkpoint_path=os.path.join(d, "ckpt.sqlite"), engine="langgraph")
        self.faults = FaultInjector()
        self.rt = self._runtime()

    def _runtime(self):
        return build_runtime(self.settings, self.faults, "langgraph", sleep=lambda s: None, rng=random.Random(1))

    def _approve(self, rt, tid, decision="approved"):
        return rt.store.record_approval(rt.store.get_state(tid), decision, "alice")

    def test_interrupts_for_approval_then_completes(self):
        self.assertEqual(self.rt.engine.name, "langgraph")
        s = self.rt.engine.start(ticket())
        self.assertEqual(s["outcome"], "waiting_for_approval")
        self.assertEqual(self.rt.store.conn.execute("SELECT COUNT(*) FROM provider_payments").fetchone()[0], 0)
        self._approve(self.rt, "T-1")
        s = self.rt.engine.resume("T-1")
        self.assertEqual((s["outcome"], s["payment_status"]), ("completed", "succeeded"))

    def test_restart_resumes_from_sqlite_checkpoint(self):
        self.rt.engine.start(ticket())
        self.rt.close()
        rt2 = self._runtime()                                   # new process objects, same files
        self._approve(rt2, "T-1")
        self.assertEqual(rt2.engine.resume("T-1")["outcome"], "completed")

    def test_crash_after_approval_then_resume(self):
        self.rt.engine.start(ticket()); self._approve(self.rt, "T-1")
        self.faults.add_crash_before("T-1", "issue_refund")
        with self.assertRaises(SimulatedCrash):
            self.rt.engine.resume("T-1")
        self.rt.close()
        rt2 = self._runtime()
        self.assertEqual(rt2.engine.resume("T-1")["outcome"], "completed")
        self.assertEqual(rt2.store.conn.execute("SELECT COUNT(*) FROM provider_payments").fetchone()[0], 1)

    def test_crash_during_payment_never_double_pays(self):
        self.rt.engine.start(ticket()); self._approve(self.rt, "T-1")
        self.faults.add_payment_fault("T-1", "crash_during")
        with self.assertRaises(SimulatedCrash):
            self.rt.engine.resume("T-1")
        self.rt.close()
        rt2 = self._runtime()
        s = rt2.engine.resume("T-1")
        self.assertEqual(s["payment_status"], "already_paid")
        self.assertEqual(rt2.store.conn.execute(
            "SELECT COUNT(*) FROM provider_calls WHERE result='committed'").fetchone()[0], 1)

    def test_failed_node_is_resumable(self):
        self.faults.add_api_fault("T-1", "check_order", count=3)
        s = self.rt.engine.start(ticket())
        self.assertEqual(s["outcome"], "failed")
        s = self.rt.engine.resume("T-1")
        self.assertEqual(s["outcome"], "waiting_for_approval")


if __name__ == "__main__":
    unittest.main()

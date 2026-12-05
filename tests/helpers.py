import os
import random
import tempfile

from refund_agent.config import Settings
from refund_agent.faults import FaultInjector
from refund_agent.nodes import Deps
from refund_agent.payments import SimulatedPaymentProvider
from refund_agent.runner import BuiltinEngine
from refund_agent.store import Store


class Env:
    """A throwaway environment. `restart()` builds fresh process objects over the same DB file."""

    def __init__(self, faults=None, settings=None):
        self.dir = tempfile.mkdtemp(prefix="refund_test_")
        self.db = os.path.join(self.dir, "t.sqlite")
        self.faults = faults or FaultInjector()
        self.settings = settings or Settings(db_path=self.db)
        self.sleeps = []
        self._build()

    def _build(self):
        self.store = Store(self.db)
        self.provider = SimulatedPaymentProvider(self.store, self.faults)
        self.deps = Deps(self.store, self.provider, self.faults, self.settings,
                         sleep=self.sleeps.append, rng=random.Random(7))
        self.engine = BuiltinEngine(self.deps)

    def restart(self):
        self.store.close()
        self._build()

    # helpers
    def approve(self, tid, reviewer="alice", decision="approved"):
        return self.store.record_approval(self.store.get_state(tid), decision, reviewer)

    def payments(self, tid=None):
        q = "SELECT * FROM provider_payments" + (" WHERE ticket_id=?" if tid else "")
        return [dict(r) for r in self.store.conn.execute(q, (tid,) if tid else ())]

    def committed_calls(self, tid):
        return self.store.conn.execute(
            "SELECT COUNT(*) FROM provider_calls WHERE ticket_id=? AND result='committed'", (tid,)).fetchone()[0]


def ticket(tid="T-1", total="100.00", requested="100.00", reason="damaged_item", attempted=False,
           order="ORD-1", shopper="SH-1"):
    return {"ticket_id": tid, "order_id": order, "shopper_id": shopper, "order_total": total,
            "refund_amount_requested": requested, "refund_reason": reason, "ticket_message": "msg",
            "payment_attempted_in_original_run": attempted}

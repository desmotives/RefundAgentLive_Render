"""Simulated payment provider. No real money moves.

Behaves like a provider with idempotency keys: the same key always returns the same
payment, and reusing a key with a different amount is rejected.
"""
from .errors import ApiError, SimulatedCrash
from .store import now_iso


class SimulatedPaymentProvider:
    def __init__(self, store, faults):
        self.store, self.faults = store, faults

    def _row(self, key):
        r = self.store.conn.execute("SELECT * FROM provider_payments WHERE idempotency_key=?", (key,)).fetchone()
        return dict(r) if r else None

    def _call(self, key, ticket_id, amount, result):
        self.store.conn.execute(
            "INSERT INTO provider_calls(idempotency_key,ticket_id,amount,result,at) VALUES(?,?,?,?,?)",
            (key, ticket_id, amount, result, now_iso()))

    def seed(self, key, ticket_id, amount, status, source="seed"):
        """Pre-existing provider history (e.g. what an earlier run left behind)."""
        n = self.store.conn.execute("SELECT COUNT(*) FROM provider_payments").fetchone()[0] + 1
        self.store.conn.execute(
            "INSERT OR REPLACE INTO provider_payments VALUES(?,?,?,?,?,?,?)",
            (key, ticket_id, amount, status, f"PAY-{n:06d}", source, now_iso()))

    def lookup(self, key, ticket_id=None):
        """Read-only status check. Returns a dict or None (provider has no such payment)."""
        if ticket_id:
            self.faults.lookup_fault(ticket_id)
        return self._row(key)

    def refund(self, key, ticket_id, amount):
        fault = self.faults.next_payment_fault(ticket_id)
        if fault and fault.kind == "error_before_commit":
            self._call(key, ticket_id, amount, "error_before_commit")
            raise ApiError(fault.status, fault.error_type, "injected: request not processed")
        existing = self._row(key)
        if existing:
            if existing["amount"] != amount:
                self._call(key, ticket_id, amount, "rejected_key_reuse")
                raise ApiError(409, "idempotency_conflict", "key reused with a different amount",
                               should_retry=False)
            self._call(key, ticket_id, amount, "replayed")
            return dict(existing, idempotent_replay=True)
        n = self.store.conn.execute("SELECT COUNT(*) FROM provider_payments").fetchone()[0] + 1
        ref = f"PAY-{n:06d}"
        self.store.conn.execute(
            "INSERT INTO provider_payments VALUES(?,?,?,?,?,?,?)",
            (key, ticket_id, amount, "succeeded", ref, "agent", now_iso()))
        self._call(key, ticket_id, amount, "committed")
        if fault and fault.kind == "error_after_commit":      # payment done, response lost
            raise ApiError(fault.status, fault.error_type, "injected: response lost after commit")
        if fault and fault.kind == "crash_during":            # payment done, process dies
            raise SimulatedCrash(f"simulated crash during payment for {ticket_id}")
        return dict(self._row(key), idempotent_replay=False)

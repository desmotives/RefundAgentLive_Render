"""Fault injection for tests and replay. Faults model the outside world, not the process,
so a fresh engine instance (a "restart") keeps the same pending faults."""
from dataclasses import dataclass

from .errors import ApiError, SimulatedCrash


@dataclass
class _Api:
    remaining: int
    status: int
    error_type: str
    retry_after: float = None
    should_retry: bool = None


@dataclass
class PaymentFault:
    kind: str            # error_before_commit | error_after_commit | crash_during
    status: int = 500
    error_type: str = "api_error"


class FaultInjector:
    def __init__(self):
        self._api, self._lookup, self._crash_before = {}, {}, {}
        self._payment = {}          # ticket -> list[[remaining, PaymentFault]]

    # --- API errors raised at the start of a node attempt ---
    def add_api_fault(self, ticket_id, node, count=1, status=529, error_type="overloaded_error",
                      retry_after=None, should_retry=None):
        self._api[(ticket_id, node)] = _Api(count, status, error_type, retry_after, should_retry)

    def api_fault(self, ticket_id, node):
        f = self._api.get((ticket_id, node))
        if f and f.remaining > 0:
            f.remaining -= 1
            raise ApiError(f.status, f.error_type, "injected", f.retry_after, f.should_retry)

    # --- payment provider faults ---
    def add_payment_fault(self, ticket_id, kind, count=1, status=500, error_type="api_error"):
        self._payment.setdefault(ticket_id, []).append([count, PaymentFault(kind, status, error_type)])

    def next_payment_fault(self, ticket_id):
        for slot in self._payment.get(ticket_id, []):
            if slot[0] > 0:
                slot[0] -= 1
                return slot[1]
        return None

    # --- provider lookup failures ---
    def add_lookup_fault(self, ticket_id, count=1, status=500, error_type="api_error"):
        self._lookup[ticket_id] = _Api(count, status, error_type)

    def lookup_fault(self, ticket_id):
        f = self._lookup.get(ticket_id)
        if f and f.remaining > 0:
            f.remaining -= 1
            raise ApiError(f.status, f.error_type, "injected lookup failure")

    # --- process crash right before a node runs (after the previous node was checkpointed) ---
    def add_crash_before(self, ticket_id, node):
        self._crash_before[(ticket_id, node)] = 1

    def crash_point(self, ticket_id, node):
        if self._crash_before.get((ticket_id, node), 0) > 0:
            self._crash_before[(ticket_id, node)] -= 1
            raise SimulatedCrash(f"simulated crash before {node} for {ticket_id}")

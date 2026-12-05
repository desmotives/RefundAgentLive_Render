"""The six workflow nodes. Framework-independent: each is f(state, deps) -> state update.

Safety rules enforced here (not in a prompt):
  * issue_refund is the only step that moves money and is never blindly retried.
  * Payment status is verified with the provider before any payment is sent.
  * The idempotency key is derived from ticket_id only, so resuming never creates a new one.
  * Every payment needs a stored, valid, matching approval.
"""
import random
import time
from dataclasses import dataclass, field
from typing import Callable

from .config import Settings
from .errors import ApiError, NodeFailed, RetriesExhausted
from .faults import FaultInjector
from .interrupt import interrupt
from .money import D, money
from .payments import SimulatedPaymentProvider
from .retry import call_with_retry, is_retryable, backoff_delay
from .store import Store, idempotency_key

END = "__end__"
NODE_ORDER = ["classify_ticket", "check_order", "decide_refund",
              "approval_gate", "issue_refund", "notify_shopper"]
HALT_OUTCOMES = {"waiting_for_approval", "paused_for_investigation", "failed"}
MANUAL_REVIEW_FLAGS = {"requested_exceeds_order_total", "change_of_mind_needs_policy_check"}

CATEGORY_BY_REASON = {
    "damaged_item": "product_issue", "wrong_item": "product_issue",
    "not_delivered": "delivery_issue", "late_delivery": "delivery_issue",
    "duplicate_charge": "billing_issue", "changed_mind": "discretionary_return",
}


@dataclass
class Deps:
    store: Store
    provider: SimulatedPaymentProvider
    faults: FaultInjector
    settings: Settings = field(default_factory=Settings)
    sleep: Callable = time.sleep
    rng: random.Random = field(default_factory=random.Random)


def initial_state(ticket: dict) -> dict:
    return {
        "ticket_id": ticket["ticket_id"], "order_id": ticket["order_id"],
        "shopper_id": ticket["shopper_id"],
        "order_total": money(ticket["order_total"]),
        "refund_amount_requested": money(ticket["refund_amount_requested"]),
        "refund_reason": ticket["refund_reason"], "ticket_message": ticket.get("ticket_message", ""),
        "payment_attempted_in_original_run": bool(ticket.get("payment_attempted_in_original_run", False)),
        "ticket_category": None, "order_status": None, "refund_amount": None,
        "approval_status": None, "payment_status": None, "notification_status": None,
        "outcome": "in_progress", "flags": [], "recommendation": None,
        "prior_payment_status": None, "previous_payment_attempts": 0,
    }


# ---------------------------------------------------------------- retry wrapper
def run_safe(deps, node, state, body):
    """Run a safe, repeatable operation with the retry policy; raise NodeFailed if it cannot finish."""
    tid, s = state["ticket_id"], deps.settings

    def attempt():
        deps.faults.api_fault(tid, node)
        return body()

    def on_retry(n, err, wait):
        deps.store.log(tid, "retry", {"node": node, "attempt": n, "status": err.status,
                                      "error_type": err.error_type, "wait_seconds": round(wait, 2)})
    try:
        return call_with_retry(attempt, max_attempts=s.max_attempts, base=s.backoff_seconds,
                               jitter=s.jitter_seconds, sleep=deps.sleep, rng=deps.rng, on_retry=on_retry)
    except RetriesExhausted as e:
        deps.store.log(tid, "node_failed", {"node": node, "attempts": e.attempts, "reason": e.reason,
                                            "status": e.last_error.status})
        raise NodeFailed(node, f"{e.reason}: {e.last_error}", e.attempts, e.last_error) from e


# ---------------------------------------------------------------- 1. classify
def classify_ticket(state, deps):
    def body():
        return {"ticket_category": CATEGORY_BY_REASON.get(state["refund_reason"], "other")}
    return run_safe(deps, "classify_ticket", state, body)


# ---------------------------------------------------------------- 2. check order
def check_order(state, deps):
    def body():
        problems = []
        if D(state["order_total"]) <= 0:
            problems.append("order_total_not_positive")
        if D(state["refund_amount_requested"]) <= 0:
            problems.append("requested_amount_not_positive")
        if not state.get("order_id") or not state.get("shopper_id"):
            problems.append("missing_order_or_shopper_id")
        if problems:
            return {"order_status": "invalid", "pause_reason": ",".join(problems),
                    "outcome": "paused_for_investigation"}
        return {"order_status": "valid"}
    return run_safe(deps, "check_order", state, body)


# ---------------------------------------------------------------- prior-payment verification
def verify_prior_payment(state, deps, ticket_id=None):
    """Ask the provider (read-only) whether a refund for this ticket already exists.

    Returns {"status": "none" | "succeeded" | "unknown", "reference", "detail"}.
    'unknown' means we cannot prove that no money moved, so the agent must not pay.
    """
    tid = state["ticket_id"]
    key = idempotency_key(tid)
    rec = deps.provider.lookup(key, tid)                 # ApiError propagates to the caller
    ledger = deps.store.ledger_get(key)
    attempted = bool(state.get("payment_attempted_in_original_run"))
    if rec:
        if rec["status"] == "succeeded":
            return {"status": "succeeded", "reference": rec["reference"], "detail": "provider has a succeeded refund"}
        if rec["status"] == "failed":
            return {"status": "none", "reference": None, "detail": "provider reports the earlier attempt failed"}
        return {"status": "unknown", "reference": rec["reference"],
                "detail": f"provider status is '{rec['status']}' (outcome not final)"}
    if ledger and ledger["status"] == "succeeded":
        return {"status": "unknown", "reference": ledger["payment_ref"],
                "detail": "our ledger says paid but the provider has no record"}
    if attempted:
        return {"status": "unknown", "reference": None,
                "detail": "original run attempted a payment and the provider has no record that proves the outcome"}
    return {"status": "none", "reference": None, "detail": "no prior payment found"}


# ---------------------------------------------------------------- 3. decide
def decide_refund(state, deps):
    def body():
        total, req = D(state["order_total"]), D(state["refund_amount_requested"])
        flags, amount = [], min(req, total)               # never propose more than the order total
        if req > total:
            flags.append("requested_exceeds_order_total")
        if state["refund_reason"] == "changed_mind":
            flags.append("change_of_mind_needs_policy_check")
        prior = verify_prior_payment(state, deps)
        ledger = deps.store.ledger_get(idempotency_key(state["ticket_id"]))
        attempts = int(state.get("payment_attempted_in_original_run", False)) + (ledger["attempts"] if ledger else 0)
        update = {"refund_amount": money(amount), "flags": flags,
                  "prior_payment_status": prior["status"], "prior_payment_ref": prior["reference"],
                  "previous_payment_attempts": attempts,
                  "recommendation": "manual_review" if MANUAL_REVIEW_FLAGS & set(flags) else "refund"}
        if prior["status"] == "succeeded":
            update["flags"] = flags + ["refund_already_issued"]
        if prior["status"] == "unknown":
            update.update(flags=flags + ["payment_status_unknown"], recommendation="investigate",
                          payment_status="unknown", pause_reason=prior["detail"],
                          outcome="paused_for_investigation")
        return update
    update = run_safe(deps, "decide_refund", state, body)
    if update.get("outcome") == "paused_for_investigation":
        deps.store.log(state["ticket_id"], "paused", {"node": "decide_refund", "reason": update["pause_reason"]})
    return update


# ---------------------------------------------------------------- 4. approval gate
def validate_approval(rec, state):
    if rec is None:
        return False, "no_approval"
    for f in ("ticket_id", "order_id", "shopper_id"):
        if rec[f] != state[f]:
            return False, f"{f}_mismatch"
    if state.get("refund_amount") is None or D(rec["refund_amount"]) != D(state["refund_amount"]):
        return False, "amount_mismatch"
    if rec["decision"] not in ("approved", "rejected"):
        return False, "bad_decision"
    if not (rec["reviewer"] or "").strip():
        return False, "missing_reviewer"
    return True, "ok"


def approval_request(state):
    keys = ["ticket_id", "shopper_id", "order_id", "order_total", "refund_amount_requested",
            "refund_amount", "refund_reason", "recommendation", "flags", "payment_status",
            "previous_payment_attempts", "prior_payment_status"]
    return {k: state.get(k) for k in keys}


def _decision_update(rec, state):
    update = {"approval_status": rec["decision"], "approval_ref": rec["approval_ref"],
              "approved_by": rec["reviewer"], "approved_at": rec["decided_at"],
              "approval_note": "", "outcome": "in_progress"}
    if rec["decision"] == "rejected" and state.get("prior_payment_status") == "succeeded":
        update.update(outcome="paused_for_investigation",
                      pause_reason="reviewer rejected, but a refund already exists at the provider")
    return update


def approval_gate(state, deps):
    tid = state["ticket_id"]
    rec = run_safe(deps, "approval_gate", state, lambda: deps.store.active_approval(tid))
    note = ""
    if rec is not None:
        ok, why = validate_approval(rec, state)
        if ok:
            return _decision_update(rec, state)
        deps.store.supersede_approval(rec["approval_ref"], why)
        deps.store.log(tid, "approval_invalidated", {"ref": rec["approval_ref"], "why": why})
        note = f"previous approval was invalid ({why}); a new decision is required"
    pending = {"approval_status": "invalid" if note else "pending", "approval_note": note,
               "outcome": "waiting_for_approval"}
    deps.store.patch_index(tid, pending)
    interrupt(approval_request(state), pending)           # built-in: raises; LangGraph: pauses the graph
    # Only reached under LangGraph after a resume. Re-read the stored decision; never trust the resume value.
    rec = deps.store.active_approval(tid)
    ok, why = validate_approval(rec, state)
    if not ok:
        raise NodeFailed("approval_gate", f"resumed without a valid recorded decision ({why})")
    return _decision_update(rec, state)


# ---------------------------------------------------------------- 5. issue refund (moves money)
def _paused(update_reason, **extra):
    return {"payment_status": "unknown", "outcome": "paused_for_investigation",
            "pause_reason": update_reason, **extra}


def issue_refund(state, deps):
    tid, key, s = state["ticket_id"], idempotency_key(state["ticket_id"]), deps.settings

    # 1. A valid, matching, *approved* approval must exist right now.
    rec = deps.store.active_approval(tid)
    ok, why = validate_approval(rec, state)
    if not ok or rec["decision"] != "approved":
        if rec is not None and not ok:
            deps.store.supersede_approval(rec["approval_ref"], why)
        deps.store.log(tid, "payment_blocked", {"reason": "no valid approved approval", "why": why})
        return {"payment_status": "blocked", "approval_status": "invalid" if rec else "pending",
                "approval_note": f"payment blocked: {why}", "outcome": "waiting_for_approval"}

    # 2. Hard amount limits, independent of anything upstream.
    amount = D(state["refund_amount"])
    if amount <= 0 or amount > D(state["order_total"]):
        deps.store.log(tid, "payment_blocked", {"reason": "amount outside 0..order_total"})
        return _paused("refund amount outside 0..order_total", payment_status="blocked")

    # 3. Verify prior payment status (read-only; safe to retry). If we cannot verify, do not pay.
    try:
        prior = call_with_retry(lambda: verify_prior_payment(state, deps), max_attempts=s.max_attempts,
                                base=s.backoff_seconds, jitter=s.jitter_seconds, sleep=deps.sleep, rng=deps.rng)
    except RetriesExhausted as e:
        deps.store.log(tid, "paused", {"node": "issue_refund", "reason": f"cannot verify payment status: {e}"})
        return _paused(f"cannot verify payment status: {e.last_error}")
    ledger_before = deps.store.ledger_get(key)
    if prior["status"] == "succeeded":
        deps.store.ledger_intent(key, tid, state["refund_amount"], rec["approval_ref"])
        deps.store.ledger_confirm(key, prior["reference"])
        recovered = bool(ledger_before and ledger_before["status"] == "submitted")
        deps.store.log(tid, "payment_found", {"reference": prior["reference"], "recovered_after_crash": recovered})
        return {"payment_status": "already_paid", "payment_ref": prior["reference"],
                "payment_amount": state["refund_amount"], "approval_ref": rec["approval_ref"],
                "payment_note": "recovered after crash: payment had already gone through" if recovered
                else "refund already existed at the provider; no new payment made", "outcome": "in_progress"}
    if prior["status"] == "unknown":
        deps.store.log(tid, "paused", {"node": "issue_refund", "reason": prior["detail"]})
        return _paused(prior["detail"])

    # 4. Write-ahead intent, then call the provider with the same key on every attempt.
    deps.store.ledger_intent(key, tid, state["refund_amount"], rec["approval_ref"])
    for attempt in range(1, s.max_attempts + 1):
        deps.store.ledger_bump_attempt(key)
        try:
            result = deps.provider.refund(key, tid, state["refund_amount"])
        except ApiError as err:
            # Outcome unknown. Do NOT resend blindly: ask the provider what happened first.
            deps.store.log(tid, "payment_error", {"attempt": attempt, "status": err.status})
            if not is_retryable(err):
                return _paused(f"non-retryable payment error: {err}")
            try:
                seen = deps.provider.lookup(key, tid)
            except ApiError as lookup_err:
                return _paused(f"payment errored and status check failed: {lookup_err}")
            if seen and seen["status"] == "succeeded":
                deps.store.ledger_confirm(key, seen["reference"])
                return {"payment_status": "already_paid", "payment_ref": seen["reference"],
                        "payment_amount": state["refund_amount"], "approval_ref": rec["approval_ref"],
                        "payment_note": "response was lost but payment succeeded; found via status check",
                        "outcome": "in_progress"}
            if seen is not None:
                return _paused(f"provider shows non-final status '{seen['status']}' after an error")
            if attempt == s.max_attempts:                 # provider confirmed nothing was paid
                raise NodeFailed("issue_refund", f"{attempt} attempts failed; provider confirms no payment exists",
                                 attempt, err) from err
            wait = backoff_delay(attempt - 1, err, base=s.backoff_seconds, jitter=s.jitter_seconds, rng=deps.rng)
            deps.store.log(tid, "retry", {"node": "issue_refund", "attempt": attempt, "status": err.status,
                                          "error_type": err.error_type, "wait_seconds": round(wait, 2)})
            deps.sleep(wait)
            continue
        if result["status"] != "succeeded":
            return _paused(f"provider returned non-final status '{result['status']}'")
        deps.store.ledger_confirm(key, result["reference"])
        deps.store.log(tid, "payment_issued", {"reference": result["reference"], "amount": state["refund_amount"]})
        return {"payment_status": "succeeded", "payment_ref": result["reference"],
                "payment_amount": state["refund_amount"], "approval_ref": rec["approval_ref"],
                "payment_note": "", "outcome": "in_progress"}
    raise NodeFailed("issue_refund", "attempts exhausted")  # unreachable; defensive


# ---------------------------------------------------------------- 6. notify
def notify_shopper(state, deps):
    def body():
        paid = state.get("payment_status") in ("succeeded", "already_paid")
        kind = "refund_issued" if paid else "refund_declined"
        msg = (f"Your refund of ${state['refund_amount']} for order {state['order_id']} has been issued."
               if paid else f"We could not approve a refund for order {state['order_id']}.")
        deps.store.record_notification(state["ticket_id"], kind, msg)   # unique per ticket+kind: never duplicated
        return {"notification_status": "sent", "outcome": "completed",
                "payment_status": state.get("payment_status") or "not_required"}
    return run_safe(deps, "notify_shopper", state, body)


NODE_FUNCS = {"classify_ticket": classify_ticket, "check_order": check_order, "decide_refund": decide_refund,
              "approval_gate": approval_gate, "issue_refund": issue_refund, "notify_shopper": notify_shopper}


# ---------------------------------------------------------------- routing (shared by both engines)
def route(node, state):
    if node != "approval_gate" and state.get("outcome") == "waiting_for_approval":
        return "approval_gate"                            # invalid approval -> ask again
    if state.get("outcome") in HALT_OUTCOMES:
        return END
    if node == "classify_ticket":
        return "check_order"
    if node == "check_order":
        return "decide_refund"
    if node == "decide_refund":
        return "approval_gate"
    if node == "approval_gate":
        return {"approved": "issue_refund", "rejected": "notify_shopper"}.get(state.get("approval_status"), END)
    if node == "issue_refund":
        return "notify_shopper" if state.get("payment_status") in ("succeeded", "already_paid") else END
    return END

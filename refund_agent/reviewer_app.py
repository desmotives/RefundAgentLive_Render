"""Minimal human-reviewer web UI (Flask). Approve / Reject per ticket.

Identity note: the reviewer name is typed into the form and recorded with the decision and a
timestamp. For production, put this behind your SSO / auth proxy and take the identity from it.
"""
from flask import Flask, abort, redirect, render_template_string, request, url_for

PAGE = """<!doctype html><title>Refund review</title>
<style>body{font:14px system-ui;margin:24px}table{border-collapse:collapse}td,th{border:1px solid #ccc;padding:4px 8px;text-align:left}
.warn{background:#fff3cd;padding:8px;margin:8px 0}.block{background:#f8d7da;padding:8px;margin:8px 0}.ok{background:#d1e7dd;padding:8px;margin:8px 0}
button{padding:6px 14px;margin-right:8px}</style>
{% if ticket is none %}
<h1>Refund tickets</h1>
<table><tr><th>Ticket</th><th>Shopper</th><th>Order</th><th>Order total</th><th>Requested</th><th>Reason</th>
<th>Agent recommendation</th><th>Approval</th><th>Payment</th><th>Previous attempts</th><th>Outcome</th></tr>
{% for s in tickets %}<tr><td><a href="{{ url_for('detail', tid=s.ticket_id) }}">{{ s.ticket_id }}</a></td>
<td>{{ s.shopper_id }}</td><td>{{ s.order_id }}</td><td>${{ s.order_total }}</td><td>${{ s.refund_amount_requested }}</td>
<td>{{ s.refund_reason }}</td><td>{{ s.recommendation or '-' }}</td><td>{{ s.approval_status or '-' }}</td>
<td>{{ s.payment_status or '-' }}</td><td>{{ s.previous_payment_attempts or 0 }}</td><td>{{ s.outcome }}</td></tr>{% endfor %}</table>
{% else %}
<p><a href="{{ url_for('index') }}">&larr; all tickets</a></p><h1>{{ ticket.ticket_id }}</h1>
<table>{% for label, val in rows %}<tr><th>{{ label }}</th><td>{{ val }}</td></tr>{% endfor %}</table>
{% if guard.blocked %}<div class="block"><b>Payment blocked:</b> {{ guard.reason }}</div>
{% elif guard.warning %}<div class="warn">{{ guard.warning }}</div>{% endif %}
{% if message %}<div class="ok">{{ message }}</div>{% endif %}
{% if can_decide %}
<form method="post" action="{{ url_for('decide', tid=ticket.ticket_id) }}">
<p><label>Your name / ID (recorded with the decision): <input name="reviewer" required></label></p>
<p><label>Note: <input name="note" size="50"></label></p>
<button name="decision" value="approve">Approve ${{ ticket.refund_amount }}</button>
<button name="decision" value="reject">Reject</button></form>
{% else %}<p><i>This ticket is not awaiting a decision.</i></p>{% endif %}
{% endif %}"""


def payment_guard(state):
    """Why a payment must not go ahead, or what the reviewer should know."""
    if state.get("outcome") == "paused_for_investigation" or state.get("prior_payment_status") == "unknown" \
            or state.get("payment_status") == "unknown":
        return {"blocked": True, "warning": "",
                "reason": state.get("pause_reason") or "previous payment status is unknown or may already have succeeded"}
    if state.get("prior_payment_status") == "succeeded":
        return {"blocked": False, "reason": "",
                "warning": "A refund already exists for this ticket. Approving records it; no new payment will be made."}
    return {"blocked": False, "reason": "", "warning": ""}


def create_app(runtime):
    app = Flask(__name__)
    store, engine = runtime.store, runtime.engine

    @app.get("/")
    def index():
        return render_template_string(PAGE, ticket=None, tickets=_Rows(store.list_states()))

    def _view(tid, message=""):
        state = store.get_state(tid)
        if state is None:
            abort(404)
        appr = store.active_approval(tid)
        rows = [("Ticket ID", state["ticket_id"]), ("Shopper ID", state["shopper_id"]), ("Order ID", state["order_id"]),
                ("Order total", f"${state['order_total']}"), ("Requested refund", f"${state['refund_amount_requested']}"),
                ("Proposed refund", f"${state.get('refund_amount') or '-'}"), ("Refund reason", state["refund_reason"]),
                ("Customer message", state.get("ticket_message", "")),
                ("Agent recommendation", state.get("recommendation") or "-"),
                ("Flags", ", ".join(state.get("flags") or []) or "-"),
                ("Approval status", state.get("approval_status") or "-"),
                ("Approved/rejected by", f"{appr['reviewer']} at {appr['decided_at']}" if appr else "-"),
                ("Payment status", state.get("payment_status") or "-"),
                ("Previous payment attempts", state.get("previous_payment_attempts", 0)),
                ("Provider status check", state.get("prior_payment_status") or "-"),
                ("Outcome", state["outcome"])]
        guard = payment_guard(state)
        can = state["outcome"] == "waiting_for_approval" and not guard["blocked"]
        return render_template_string(PAGE, ticket=_Obj(state), rows=rows, guard=_Obj(guard), can_decide=can, message=message)

    @app.get("/ticket/<tid>")
    def detail(tid):
        return _view(tid)

    @app.post("/ticket/<tid>/decision")
    def decide(tid):
        state = store.get_state(tid)
        if state is None:
            abort(404)
        decision = request.form.get("decision")
        reviewer = (request.form.get("reviewer") or "").strip()
        if decision not in ("approve", "reject"):
            return "decision must be approve or reject", 400
        if not reviewer:
            return "reviewer identity is required", 400
        guard = payment_guard(state)
        if guard["blocked"]:
            return f"Payment blocked: {guard['reason']}", 409
        if state["outcome"] != "waiting_for_approval":
            return "ticket is not awaiting approval", 409
        store.record_approval(state, "approved" if decision == "approve" else "rejected", reviewer,
                              note=request.form.get("note", ""))
        engine.resume(tid)
        return redirect(url_for("detail", tid=tid))

    return app


class _Obj(dict):
    __getattr__ = dict.get


def _Rows(states):
    return [_Obj(s) for s in states]

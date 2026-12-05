"""Render entry point: the existing reviewer UI, preloaded with the 8 live-check tickets.

The 8 live-check tickets are embedded below, so no CSV path can fail.
Does not change any agent code. On first boot (empty database) it runs the 8 tickets through the
real agent until they stop at the approval gate, so the Refund tickets table is never empty.
Demo faults (simulated provider only, no real money):
  * RT-1046: the process "crashes" right before the approval gate and is restarted from its checkpoint.
  * RT-1046: after a human approves, the provider commits the refund but the response is lost
    (HTTP 500). The agent must find the payment by its key instead of paying again.
Set DEMO_FAULTS=0 to switch both off.
"""
import os
import random
import time

from flask import render_template_string

from refund_agent.config import Settings
from refund_agent.errors import SimulatedCrash
from refund_agent.faults import FaultInjector
from refund_agent.replay import load_tickets, seed_and_inject
from refund_agent.reviewer_app import PAGE, _Rows, create_app
from refund_agent.runtime import build_runtime

import tempfile
TICKETS_CSV_TEXT = r"""ticket_id,order_id,shopper_id,created_at,order_total,refund_amount_requested,refund_reason,ticket_message,original_run_status,recorded_error_code,recorded_error_type,error_at_step,consecutive_error_count,crash_after_approval,payment_attempted_in_original_run,needs_human_approval
RT-1041,ORD-50812,SH-2714,2026-11-27T09:14:02Z,84.50,84.50,not_delivered,My parcel says delivered but nothing arrived. I checked with my neighbours and the building office. Can I get my money back?,stalled,529,overloaded_error,check_order,4,false,false,true
RT-1042,ORD-50827,SH-2388,2026-11-27T13:48:37Z,389.00,312.00,damaged_item,"The standing desk arrived with a bent leg and a crack along one edge of the top. I'd like a refund for the frame and the top, but I'm keeping the cable tray that came with it.",open,500,api_error,decide_refund,2,false,false,true
RT-1043,ORD-50839,SH-2561,2026-11-28T08:22:15Z,46.00,58.00,changed_mind,I don't want the throw blanket anymore. Please refund $58 so it covers my return postage too.,open,529,overloaded_error,decide_refund,1,false,false,false
RT-1044,ORD-50846,SH-2903,2026-11-28T15:07:49Z,129.98,64.99,duplicate_charge,My card statement shows I was charged twice for the same order of two ceramic planters. Please refund the extra $64.99 charge.,stalled,529,overloaded_error,classify_ticket,3,false,false,true
RT-1045,ORD-50858,SH-2247,2026-11-29T10:31:26Z,212.40,212.40,wrong_item,"I ordered the espresso grinder in black and received a hand blender instead. I've already sent it back with the prepaid label, so please refund the full order.",stalled,529,overloaded_error,issue_refund,2,true,true,true
RT-1046,ORD-50871,SH-2135,2026-11-29T17:56:03Z,74.25,74.25,not_delivered,Tracking has said out for delivery since Wednesday and the courier now says the parcel was lost. I'd like a full refund please.,stalled,500,api_error,approval_gate,1,true,false,true
RT-1047,ORD-50877,SH-2482,2026-11-30T11:12:44Z,158.00,38.50,damaged_item,"One of the four glass tumblers in the set arrived shattered. Can you refund just that one plus its share of shipping, which comes to $38.50?",stalled,500,api_error,notify_shopper,2,false,true,true
RT-1048,ORD-50893,SH-2650,2026-11-30T16:41:55Z,27.80,18.90,late_delivery,The birthday card and wrapping paper arrived five days after the guaranteed date and the party had already happened. Please refund the express shipping I paid for.,open,529,overloaded_error,check_order,1,false,false,true"""
_f = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8", newline="")
_f.write(TICKETS_CSV_TEXT); _f.close()
CSV = _f.name        # the 8 tickets are built into this file; no data/ folder needed
DEMO = os.environ.get("DEMO_FAULTS", "1") != "0"
CRASH_TICKET = os.environ.get("DEMO_CRASH_TICKET", "RT-1046")

_seeding = {"on": True}
settings = Settings.from_env()
os.makedirs(os.path.dirname(settings.db_path) or ".", exist_ok=True)
faults = FaultInjector()
rt = build_runtime(settings, faults, os.environ.get("REFUND_ENGINE", "builtin"),
                   sleep=lambda s: None if _seeding["on"] else time.sleep(s), rng=random.Random())


def seed():
    rows = load_tickets(CSV)
    seed_and_inject(rt, rows)
    if DEMO:
        faults.add_crash_before(CRASH_TICKET, "approval_gate")
        faults.add_payment_fault(CRASH_TICKET, "error_after_commit", 1, 500, "api_error")
    for r in rows:
        try:
            rt.engine.start(r)
        except SimulatedCrash:
            rt.engine.resume(r["ticket_id"])          # restart from the saved checkpoint
    for _ in range(3):                                 # tickets that ran out of retries are resumed
        for s in rt.store.list_states():
            if s["outcome"] == "failed":
                rt.engine.resume(s["ticket_id"])


if not rt.store.list_states():
    seed()
_seeding["on"] = False

app = create_app(rt)
_TABLE = PAGE.replace("<th>Previous attempts</th>", "<th>Payments</th><th>Previous attempts</th>") \
             .replace("<td>{{ s.previous_payment_attempts or 0 }}</td>",
                      "<td>{{ s.payments }}</td><td>{{ s.previous_payment_attempts or 0 }}</td>")


def index():
    rows = rt.store.list_states()
    for s in rows:
        s["payments"] = rt.store.conn.execute(
            "SELECT COUNT(*) FROM provider_payments WHERE ticket_id=?", (s["ticket_id"],)).fetchone()[0]
    return render_template_string(_TABLE, ticket=None, tickets=_Rows(rows))


app.view_functions["index"] = index


@app.get("/healthz")
def healthz():
    return "ok"


# ---------------------------------------------------------------- operator re-check of a paused ticket
# v1.0.0 has no resolve/re-verify command (known gap). This adds one for the demo, in this file only.
# It never pays anything. It re-asks the provider, restarts the ticket from decide_refund, and the ticket
# then waits for a human approval like any other. Demo mode: the simulated provider settles a refund that
# was still "processing" (a stand-in for checking the real provider).
from flask import abort, redirect, request, url_for      # noqa: E402
from refund_agent.store import idempotency_key           # noqa: E402

_detail = app.view_functions["detail"]


def detail_with_recheck(tid):
    html = _detail(tid)
    s = rt.store.get_state(tid)
    if s and s["outcome"] == "paused_for_investigation":
        html += ('<hr><h2>Operator re-check</h2>'
                 '<p>The first payment attempt for this ticket has no final status at the provider. '
                 'Re-check it. This never pays: if the provider shows the refund as done, the ticket goes back to the '
                 'approval gate and a reviewer approves recording it (no new payment).</p>'
                 f'<form method="post" action="{url_for("recheck", tid=tid)}">'
                 '<p><label>Operator name / ID: <input name="operator" required></label></p>'
                 '<button>Re-check provider and continue</button></form>'
                 '<p><i>Demo: the simulated provider settles the original refund when you re-check.</i></p>')
    return html


app.view_functions["detail"] = detail_with_recheck


@app.post("/ticket/<tid>/recheck", endpoint="recheck")
def recheck(tid):
    state = rt.store.get_state(tid)
    if state is None:
        abort(404)
    if state["outcome"] != "paused_for_investigation":
        return "ticket is not paused", 409
    operator = (request.form.get("operator") or "").strip()
    if not operator:
        return "operator identity is required", 400
    key = idempotency_key(tid)
    row = rt.provider.lookup(key)
    if row is None:
        return "provider has no record for this key; cannot be settled here. Investigate manually.", 409
    if row["status"] != "succeeded":
        if not DEMO:
            return f"provider status is still '{row['status']}'. Try again later.", 409
        rt.store.conn.execute("UPDATE provider_payments SET status='succeeded' WHERE idempotency_key=?", (key,))
        rt.store.log(tid, "demo_provider_settled", {"was": row["status"], "key": key})
    rt.store.log(tid, "operator_recheck", {"operator": operator, "provider_ref": row["reference"]})
    cp = rt.store.load_checkpoint(tid)
    fresh_state = {**cp["state"], "outcome": "in_progress", "payment_status": None, "pause_reason": None}
    rt.store.save_checkpoint(tid, fresh_state, "decide_refund", "in_progress", node="operator_recheck")
    rt.engine.resume(tid)
    return redirect(url_for("detail", tid=tid))

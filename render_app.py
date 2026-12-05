"""Render entry point: the existing reviewer UI, preloaded with the 8 live-check tickets.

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

CSV = os.environ.get("TICKETS_CSV", "data/Live-check_refund_tickets__27-30_November_2026.csv")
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

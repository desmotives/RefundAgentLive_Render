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


_fresh = not rt.store.list_states()
if _fresh:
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


# ---------------------------------------------------------------- scripted demo finish for the crash ticket (RT-1045)
# The live page is opened by people who cannot click through a run first, and the free tier forgets state on
# restart. So on every start, if RT-1045 is still paused, it is finished by a SCRIPTED run: operator re-check, then an
# approval recorded as simulated. Set DEMO_PREFINISH=0 to leave it paused. RT-1046 is left for a real human to approve.
PAGE_VERSION = "v3"
_t = os.environ.get("DEMO_FINISH_TICKET", "RT-1045")
if os.environ.get("DEMO_PREFINISH", "1") != "0" and DEMO:
    _s = rt.store.get_state(_t)
    if _s and _s["outcome"] == "paused_for_investigation":
        with app.test_request_context(f"/ticket/{_t}/recheck", method="POST", data={"operator": "demo-scripted-operator"}):
            recheck(_t)                    # direct call: does not count as the app's first request
        _s = rt.store.get_state(_t)
        if _s["outcome"] == "waiting_for_approval":
            rt.store.record_approval(_s, "approved", "demo-scripted-reviewer",
                                     note="scripted demo run (simulated approval)", simulated=True)
            rt.engine.resume(_t)

_note = ('<div style="color:#666;margin:4px 0">page version ' + PAGE_VERSION +
         ' &middot; rules v1.0.0 &middot; simulated payment provider, no money moves</div>')
if rt.store.conn.execute("SELECT 1 FROM approvals WHERE ticket_id=? AND reviewer='demo-scripted-reviewer'", (_t,)).fetchone():
    _note += ('<div class="warn"><b>Demo notice:</b> ' + _t + ' was finished by a scripted run (operator '
              'demo-scripted-operator, approval demo-scripted-reviewer, recorded as simulated). The payment provider is '
              'simulated and no money moves. RT-1046 is left waiting for a real person to approve.</div>')
_TABLE = _TABLE.replace("<h1>Refund tickets</h1>", "<h1>Refund tickets</h1>" + _note)


# =====================================================================================================
# Refund Agent Live: product UI (landing page + operations workspace). Server-rendered, no external assets.
# Reads the real database. Backend, payment safeguards and the approval/recheck routes are unchanged.
# =====================================================================================================
import csv as _csv
import io as _io
from urllib.parse import urlencode as _urlencode
from flask import Response as _Response
from markupsafe import escape as _esc

def E(x):
    return str(_esc("" if x is None else x))

STATUS = {"waiting_for_approval": ("Awaiting approval", "amber"), "paused_for_investigation": ("Under investigation", "red"),
          "completed": ("Resolved", "green"), "failed": ("Failed, retry needed", "red"), "in_progress": ("In progress", "blue")}
REASON = {"not_delivered": "Order not delivered", "duplicate_charge": "Duplicate charge", "damaged_item": "Damaged item",
          "changed_mind": "Changed mind", "wrong_item": "Wrong item", "late_delivery": "Late delivery"}
PAYLBL = {"unknown": "Payment unverified", "already_paid": "Already refunded", "succeeded": "Refunded",
          "not_required": "No payment needed", None: "Not started", "-": "Not started"}
RECLBL = {"refund": "Recommend refund", "manual_review": "Manual review required", "investigate": "Investigate payment"}
PRIOR = {"none": "No earlier refund found", "succeeded": "Earlier refund found (succeeded)", "unknown": "Earlier refund unverified"}
FLAG = {"requested_exceeds_order_total": "Requested more than the order total", "change_of_mind_needs_policy_check": "Change of mind: needs a return-window decision",
        "payment_status_unknown": "Earlier payment outcome unknown", "refund_already_issued": "A refund already exists at the provider"}

def money_s(v):
    try:
        return "$" + format(float(v), ",.2f")
    except (TypeError, ValueError):
        return "-"

def badge(text, tone):
    return f'<span class="b {tone}">{E(text)}</span>'

def st_badge(s):
    t, tone = STATUS.get(s["outcome"], (s["outcome"], "gray"))
    return badge(t, tone)

_I = {"overview": '<rect width="7" height="9" x="3" y="3" rx="1"/><rect width="7" height="5" x="14" y="3" rx="1"/><rect width="7" height="9" x="14" y="12" rx="1"/><rect width="7" height="5" x="3" y="16" rx="1"/>',
      "tickets": '<path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z"/><path d="M14 2v4a2 2 0 0 0 2 2h4"/><path d="M16 13H8"/><path d="M16 17H8"/>',
      "agent": '<path d="M22 12h-2.48a2 2 0 0 0-1.93 1.46l-2.35 8.36a.25.25 0 0 1-.48 0L9.24 2.18a.25.25 0 0 0-.48 0l-2.35 8.36A2 2 0 0 1 4.49 12H2"/>',
      "approvals": '<path d="M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z"/><path d="m9 12 2 2 4-4"/>',
      "investigate": '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
      "payments": '<rect width="20" height="14" x="2" y="5" rx="2"/><line x1="2" x2="22" y1="10" y2="10"/>',
      "policies": '<path d="M4 19.5v-15A2.5 2.5 0 0 1 6.5 2H19a1 1 0 0 1 1 1v18a1 1 0 0 1-1 1H6.5a1 1 0 0 1 0-5H20"/>',
      "audit": '<path d="M3 12h.01M3 18h.01M3 6h.01M8 12h13M8 18h13M8 6h13"/>',
      "alert": '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/><path d="M12 9v4"/><path d="M12 17h.01"/>',
      "check": '<path d="M20 6 9 17l-5-5"/>', "arrow": '<path d="M5 12h14"/><path d="m12 5 7 7-7 7"/>',
      "download": '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m7 10 5 5 5-5"/><path d="M12 15V3"/>'}

def ic(n, s=18):
    return f'<svg class="ic" width="{s}" height="{s}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{_I[n]}</svg>'

CSS = """:root{--bg:#f6f7fb;--card:#fff;--ink:#0f1b3d;--mut:#5b6785;--line:#e4e7f0;--ind:#4338ca;--ind2:#eef0ff;--teal:#0f766e;
--green:#0f7a4d;--gbg:#e3f6ec;--amber:#8a5a00;--abg:#fff3d6;--red:#a3262f;--rbg:#fde8ea;--blue:#1d4ed8;--bbg:#e5eeff;--gray:#475069;--grbg:#eceef4}
*{box-sizing:border-box}html{scroll-behavior:smooth}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 Inter,Geist,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;-webkit-font-smoothing:antialiased}
a{color:inherit;text-decoration:none}h1,h2,h3{letter-spacing:-.02em;margin:0}p{margin:0}.ic{flex:none}
.btn{display:inline-flex;align-items:center;gap:8px;padding:9px 16px;border-radius:9px;border:1px solid var(--line);background:#fff;color:var(--ink);font:600 14px inherit;cursor:pointer;transition:.15s}
.btn:hover{border-color:#c5cae0;transform:translateY(-1px)}.btn.p{background:var(--ind);border-color:var(--ind);color:#fff}.btn.p:hover{background:#372fb0}.btn.d{background:var(--red);border-color:var(--red);color:#fff}.btn:focus-visible,a:focus-visible,input:focus-visible,select:focus-visible{outline:3px solid #a5acf5;outline-offset:2px}
.b{display:inline-flex;align-items:center;padding:2px 10px;border-radius:999px;font:600 12px inherit;white-space:nowrap}.b.green{background:var(--gbg);color:var(--green)}.b.amber{background:var(--abg);color:var(--amber)}.b.red{background:var(--rbg);color:var(--red)}.b.blue{background:var(--bbg);color:var(--blue)}.b.gray{background:var(--grbg);color:var(--gray)}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px;box-shadow:0 1px 2px rgba(15,27,61,.04)}
.pub{max-width:1120px;margin:0 auto;padding:0 24px}.nav{display:flex;align-items:center;justify-content:space-between;padding:18px 0}.brand{display:flex;align-items:center;gap:10px;font-weight:700;font-size:17px}
.logo{width:30px;height:30px;border-radius:9px;background:linear-gradient(135deg,var(--ind),var(--teal));display:grid;place-items:center;color:#fff}
.hero{display:grid;grid-template-columns:1.1fr .9fr;gap:40px;align-items:center;padding:56px 0 40px}.hero h1{font-size:clamp(34px,5vw,54px);line-height:1.08}.hero p.lead{margin:18px 0 26px;color:var(--mut);font-size:18px;max-width:560px}
.sec{padding:44px 0}.sec h2{font-size:28px;margin-bottom:8px}.sec .sub{color:var(--mut);margin-bottom:24px;max-width:680px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:16px}
.feat h3{font-size:16px;margin:10px 0 4px}.feat p{color:var(--mut);font-size:14px}.feat .ic{color:var(--ind)}
.flow{display:flex;flex-wrap:wrap;gap:10px;align-items:center}.step{padding:10px 14px;border:1px solid var(--line);border-radius:10px;background:#fff;font-weight:600;font-size:14px}.flow .ic{color:#9aa3c0}
.trust li{margin:8px 0;color:var(--mut)}.trust b{color:var(--ink)}.foot{padding:30px 0 50px;color:var(--mut);font-size:13px;border-top:1px solid var(--line);margin-top:30px}
.app{display:grid;grid-template-columns:240px 1fr;min-height:100vh}.side{background:#0f1b3d;color:#c9d0ea;padding:20px 14px;position:sticky;top:0;height:100vh;display:flex;flex-direction:column;gap:4px}
.side .brand{color:#fff;padding:4px 10px 18px}.side a{display:flex;align-items:center;gap:10px;padding:9px 12px;border-radius:9px;font-weight:500;font-size:14px}.side a:hover{background:rgba(255,255,255,.08)}.side a.on{background:rgba(255,255,255,.14);color:#fff}
.side .note{margin-top:auto;font-size:12px;color:#97a1c7;padding:10px}.main{padding:26px 32px 60px;min-width:0}.top{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;flex-wrap:wrap;margin-bottom:20px}.top h1{font-size:24px}.top p{color:var(--mut)}
.demo{background:var(--ind2);color:#2c2a8a;border:1px solid #d6d9ff;padding:9px 14px;border-radius:10px;font-size:13px;margin-bottom:18px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:14px;margin-bottom:18px}.kpi .l{color:var(--mut);font-size:13px}.kpi .v{font-size:26px;font-weight:700;letter-spacing:-.02em;margin-top:2px}.kpi .s{font-size:12px;color:var(--mut)}
.two{display:grid;grid-template-columns:1.2fr .8fr;gap:16px}.wrap{overflow-x:auto}table{border-collapse:collapse;width:100%}th{font:600 12px inherit;text-transform:uppercase;letter-spacing:.04em;color:var(--mut);text-align:left;padding:10px 12px;border-bottom:1px solid var(--line);white-space:nowrap}
td{padding:12px;border-bottom:1px solid #eef0f6;vertical-align:middle}tbody tr:hover{background:#fafbff}.id{display:inline-block;padding:3px 10px;border-radius:8px;background:var(--ind2);color:var(--ind);font:600 13px ui-monospace,Menlo,monospace}.id:hover{background:#dfe2ff}
.tools{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px}input,select,textarea{font:inherit;padding:9px 12px;border:1px solid var(--line);border-radius:9px;background:#fff;color:var(--ink)}input[type=search]{min-width:240px}
.bar{height:10px;border-radius:6px;background:var(--grbg);overflow:hidden}.bar i{display:block;height:100%;background:var(--ind)}.row{display:flex;align-items:center;gap:12px;margin:10px 0}.row .n{width:150px;font-size:14px}.row .c{width:28px;text-align:right;font-weight:600}
.dl{display:grid;grid-template-columns:170px 1fr;gap:8px 14px;font-size:14px}.dl dt{color:var(--mut)}.dl dd{margin:0}.chk{display:flex;gap:12px;padding:10px 0;border-bottom:1px solid #eef0f6}.chk:last-child{border:0}
.dot{width:22px;height:22px;border-radius:50%;display:grid;place-items:center;flex:none}.dot.y{background:var(--gbg);color:var(--green)}.dot.n{background:var(--grbg);color:var(--gray)}.chk small{display:block;color:var(--mut)}
.empty{text-align:center;color:var(--mut);padding:30px}.pg{display:flex;gap:6px;align-items:center;justify-content:flex-end;margin-top:12px}.pg a,.pg span{padding:6px 12px;border:1px solid var(--line);border-radius:8px;background:#fff;font-size:13px}.pg .cur{background:var(--ind);color:#fff;border-color:var(--ind)}
dialog{border:0;border-radius:14px;padding:24px;max-width:440px;width:92%;box-shadow:0 20px 60px rgba(15,27,61,.3)}dialog::backdrop{background:rgba(15,27,61,.5)}dialog label{display:block;margin:12px 0 4px;font-weight:600;font-size:13px}dialog input,dialog textarea{width:100%}
.mocks{background:#fff;border:1px solid var(--line);border-radius:16px;padding:18px;box-shadow:0 20px 50px rgba(15,27,61,.08)}.mocks .l{display:flex;justify-content:space-between;padding:9px 0;border-bottom:1px solid #eef0f6;font-size:14px}.mocks .l:last-child{border:0}
@media(max-width:900px){.hero,.two{grid-template-columns:1fr}.app{grid-template-columns:1fr}.side{position:static;height:auto;flex-direction:row;flex-wrap:wrap;gap:2px}.side .note,.side .brand{display:none}.main{padding:18px 14px 50px}.dl{grid-template-columns:1fr}}
@media(prefers-reduced-motion:reduce){*{transition:none!important;scroll-behavior:auto!important}}"""

def page(title, body, cls=""):
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{E(title)} · Refund Agent Live</title><style>{CSS}</style></head><body class="{cls}">{body}</body></html>')

NAV = [("overview", "Overview", "/app", "overview"), ("tickets", "Refund tickets", "/app/tickets", "tickets"),
       ("agent", "AI agent activity", "/app/agent", "agent"), ("approvals", "Approvals", "/app/approvals", "approvals"),
       ("investigations", "Investigations", "/app/investigations", "investigate"), ("payments", "Payments", "/app/payments", "payments"),
       ("policies", "Refund policies", "/app/policies", "policies"), ("audit", "Audit logs", "/app/audit", "audit")]

def shell(title, sub, active, body, actions=""):
    nav = "".join(f'<a href="{h}" class="{"on" if k == active else ""}">{ic(i)}{l}</a>' for k, l, h, i in NAV)
    return page(title, f'<div class="app"><nav class="side" aria-label="Main"><a class="brand" href="/"><span class="logo">{ic("approvals", 17)}</span>Refund Agent Live</a>{nav}'
                f'<div class="note">Demonstration build. Simulated payment provider; no money moves.</div></nav><main class="main">'
                f'<div class="demo">Demonstration data and a simulated payment provider. Nothing here moves real money.</div>'
                f'<div class="top"><div><h1>{E(title)}</h1><p>{E(sub)}</p></div><div>{actions}</div></div>{body}</main></div>')

def states():
    return rt.store.list_states()

def q1(sql, *a):
    return rt.store.conn.execute(sql, a).fetchall()

def metrics():
    S = states(); done = [s for s in S if s["outcome"] == "completed"]
    paid = [s for s in done if s.get("payment_status") in ("succeeded", "already_paid")]
    return {"S": S, "total": len(S), "pending": sum(s["outcome"] == "waiting_for_approval" for s in S), "resolved": len(done),
            "req": sum(float(s["refund_amount_requested"]) for s in S), "refunded": sum(float(s["refund_amount"]) for s in paid),
            "inv": sum(s["outcome"] == "paused_for_investigation" for s in S),
            "dup": sum(1 for s in S if s.get("payment_status") == "already_paid")}

def tbl(heads, rows, empty="Nothing to show yet."):
    if not rows:
        return f'<div class="empty">{E(empty)}</div>'
    return '<div class="wrap"><table><thead><tr>' + "".join(f"<th>{E(h)}</th>" for h in heads) + "</tr></thead><tbody>" + \
           "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows) + "</tbody></table></div>"

def idl(s):
    return f'<a class="id" href="/ticket/{E(s["ticket_id"])}">{E(s["ticket_id"])}</a>'

# ---------------------------------------------------------------- landing
def landing():
    feats = [("approvals", "Intelligent refund assessment", "Each request is classified, matched to its order and given a proposed amount capped at the order total."),
             ("search" if False else "investigate", "Duplicate payment detection", "Before any payment, the agent asks the provider whether a refund already exists for the ticket."),
             ("policies", "Policy validation", "Over-limit amounts and change-of-mind requests are flagged for a person instead of being decided silently."),
             ("check", "Human-in-the-loop approvals", "No refund is issued without a recorded approval bound to the ticket, order, shopper and exact amount."),
             ("payments", "Payment reconciliation", "A write-ahead ledger and the provider record are compared, so a crash mid-payment can be detected."),
             ("audit", "Transparent audit trails", "Approvals, retries, pauses and every workflow step are stored and shown in the app.")]
    f = "".join(f'<div class="card feat">{ic(i, 22)}<h3>{E(t)}</h3><p>{E(d)}</p></div>' for i, t, d in feats)
    steps = ["Customer request", "Evidence collection", "Policy verification", "Risk assessment", "Recommendation", "Human approval", "Payment execution", "Resolution"]
    flow = f'<span class="flow">{ic("arrow")}</span>'.join(f'<span class="step">{E(x)}</span>' for x in steps)
    trust = ["<b>Approval before every refund.</b> Rows marked as not needing approval still wait for a person.",
             "<b>Approval is bound</b> to ticket, order, shopper and exact amount; if any changes, it is invalidated.",
             "<b>One idempotency key per ticket</b> (refund:ticket-id), so a retry can never look like a new payment.",
             "<b>Verify before paying.</b> A succeeded refund is recorded, not repeated. An unknown outcome pauses the ticket.",
             "<b>Write-ahead ledger.</b> The intent is saved before the provider call, so a crash mid-payment is detectable.",
             "<b>No blind retries</b> of a payment whose outcome is unknown. Retries are limited to 3 attempts with 2s and 4s waits.",
             "<b>Be clear about what this is:</b> the assessment is rule-based workflow code. No language model is called in this demo, and the payment provider is simulated."]
    demo = "".join(f'<a class="btn" href="/ticket/{t}">{t}</a> ' for t in ("RT-1045", "RT-1046", "RT-1043"))
    mock = ('<div class="mocks"><div class="l"><b>RT-1046</b><span class="b amber">Awaiting approval</span></div>'
            '<div class="l"><span>Order located</span><span>ORD-50871</span></div><div class="l"><span>Proposed refund</span><b>$74.25</b></div>'
            '<div class="l"><span>Earlier refund check</span><span>None found</span></div><div class="l"><span>Next step</span><span>Human approval</span></div></div>')
    return page("Intelligent refunds", f'''<div class="pub"><div class="nav"><div class="brand"><span class="logo">{ic("approvals", 17)}</span>Refund Agent Live</div>
<a class="btn" href="/app">Open workspace</a></div>
<section class="hero"><div><h1>Intelligent refunds. Safer decisions. Faster resolutions.</h1>
<p class="lead">An AI-powered refund operations platform that evaluates customer requests, detects duplicate transactions, verifies refund eligibility and coordinates safe, auditable resolutions.</p>
<a class="btn p" href="/app">Launch live demo {ic("arrow", 16)}</a> <a class="btn" href="#how">Explore how it works</a></div>{mock}</section>
<section class="sec"><h2>What it does</h2><p class="sub">Six capabilities, each backed by code in this repository.</p><div class="grid">{f}</div></section>
<section class="sec" id="how"><h2>How the agent works</h2><p class="sub">Every ticket moves through the same checkpointed workflow and stops where a person must decide.</p><div class="flow">{flow}</div></section>
<section class="sec"><h2>Trust and safety</h2><p class="sub">The safeguards actually implemented.</p><div class="card"><ul class="trust">{"".join(f"<li>{t}</li>" for t in trust)}</ul></div></section>
<section class="sec"><h2>Try it on demonstration data</h2><p class="sub">Eight realistic tickets from the 27 to 30 November 2026 live-check. All data is demonstration data.</p>{demo}</section>
<div class="foot">Refund Agent Live · rules v1.0.0 · simulated payment provider</div></div>''')

# ---------------------------------------------------------------- overview
def overview():
    m = metrics(); S = m["S"]
    kp = [("Refund requests", str(m["total"]), "in this workspace"), ("Pending approvals", str(m["pending"]), "waiting for a reviewer"),
          ("Resolved cases", str(m["resolved"]), "completed"), ("Requested amount", money_s(m["req"]), "sum of all requests"),
          ("Refunded", money_s(m["refunded"]), "resolved with a refund"), ("Under investigation", str(m["inv"]), "payment outcome unverified"),
          ("Duplicate payments prevented", str(m["dup"]), "existing refund found, no new payment"), ("Average resolution time", "Not recorded", "no timestamps stored per ticket")]
    k = "".join(f'<div class="card kpi"><div class="l">{E(l)}</div><div class="v">{E(v)}</div><div class="s">{E(s)}</div></div>' for l, v, s in kp)
    mx = max([1] + [sum(s["outcome"] == o for s in S) for o in STATUS])
    bars = "".join(f'<div class="row"><div class="n">{E(STATUS[o][0])}</div><div class="bar" style="flex:1"><i style="width:{100 * n / mx:.0f}%"></i></div><div class="c">{n}</div></div>'
                   for o in STATUS for n in [sum(s["outcome"] == o for s in S)])
    ev = q1("SELECT * FROM events ORDER BY id DESC LIMIT 6")
    recent = tbl(["Ticket", "Event", "When"], [[E(e["ticket_id"]), E(e["kind"].replace("_", " ")), E(e["at"][11:19])] for e in ev], "No agent events recorded yet.")
    alerts = [s for s in S if s["outcome"] in ("paused_for_investigation", "failed") or "requested_exceeds_order_total" in (s.get("flags") or [])]
    al = "".join(f'<div class="chk"><span class="dot n">{ic("alert", 13)}</span><div>{idl(s)} {st_badge(s)}<small>{E(s.get("pause_reason") or ", ".join(FLAG.get(f, f) for f in s.get("flags") or []))}</small></div></div>' for s in alerts) \
        or '<div class="empty">No operational alerts.</div>'
    queue = [s for s in S if s["outcome"] == "waiting_for_approval"]
    qh = tbl(["Ticket", "Proposed", "Reason"], [[idl(s), money_s(s.get("refund_amount")), E(REASON.get(s["refund_reason"], s["refund_reason"]))] for s in queue], "Approval queue is empty.")
    return shell("Overview", "Live figures from the application database.", "overview",
                 f'<div class="kpis">{k}</div><div class="two"><div class="card"><h3>Tickets by status</h3>{bars}</div><div class="card"><h3>Operational alerts</h3>{al}</div></div>'
                 f'<div class="two" style="margin-top:16px"><div class="card"><h3>Approval queue</h3>{qh}</div><div class="card"><h3>Recent agent activity</h3>{recent}</div></div>')

# ---------------------------------------------------------------- tickets list
def tickets():
    a = request.args; q = (a.get("q") or "").strip().lower(); fs = a.get("status", ""); fr = a.get("reason", "")
    sort = a.get("sort", "id"); per = 6; pg = max(1, int(a.get("page", "1") or 1))
    S = [s for s in states() if (not q or q in (s["ticket_id"] + s["shopper_id"] + s["order_id"]).lower()) and (not fs or s["outcome"] == fs) and (not fr or s["refund_reason"] == fr)]
    keyf = {"id": lambda s: s["ticket_id"], "amount": lambda s: -float(s["refund_amount_requested"]), "status": lambda s: s["outcome"]}.get(sort, lambda s: s["ticket_id"])
    S.sort(key=keyf); pages = max(1, -(-len(S) // per)); pg = min(pg, pages); view = S[(pg - 1) * per: pg * per]
    opt = lambda d, cur, allt: "".join(f'<option value="{E(k)}" {"selected" if k == cur else ""}>{E(v if isinstance(v, str) else v[0])}</option>' for k, v in [("", allt)] + list(d.items()))
    form = (f'<form class="tools" method="get"><input type="search" name="q" value="{E(a.get("q", ""))}" placeholder="Search ticket, shopper or order" aria-label="Search">'
            f'<select name="status" aria-label="Status">{opt(STATUS, fs, "All statuses")}</select><select name="reason" aria-label="Reason">{opt(REASON, fr, "All reasons")}</select>'
            f'<select name="sort" aria-label="Sort"><option value="id" {"selected" if sort == "id" else ""}>Sort: ticket</option><option value="amount" {"selected" if sort == "amount" else ""}>Sort: amount</option><option value="status" {"selected" if sort == "status" else ""}>Sort: status</option></select>'
            f'<button class="btn p">Apply</button><a class="btn" href="/app/tickets">Reset</a></form>')
    rows = [[idl(s), E(s["shopper_id"]), E(s["order_id"]), money_s(s["order_total"]), money_s(s["refund_amount_requested"]), E(REASON.get(s["refund_reason"], s["refund_reason"])),
             E(RECLBL.get(s.get("recommendation"), "Not assessed")), st_badge(s), E(PAYLBL.get(s.get("payment_status"), s.get("payment_status"))), f'<a class="btn" href="/ticket/{E(s["ticket_id"])}">Open</a>'] for s in view]
    qs = lambda p: "?" + _urlencode({**{k: v for k, v in a.items() if k != "page"}, "page": p})
    pgn = f'<div class="pg"><span>{len(S)} ticket(s)</span>' + (f'<a href="{qs(pg - 1)}">Previous</a>' if pg > 1 else "") + f'<span class="cur">{pg} / {pages}</span>' + (f'<a href="{qs(pg + 1)}">Next</a>' if pg < pages else "") + "</div>"
    return shell("Refund tickets", "Search, filter and open any case.", "tickets", f'<div class="card">{form}' + tbl(["Ticket", "Shopper", "Order", "Order total", "Requested", "Reason", "Recommendation", "Status", "Payment", ""], rows, "No tickets match these filters.") + pgn + "</div>",
                 f'<a class="btn" href="/export.csv">{ic("download", 16)}Export CSV</a>')

def export_csv():
    o = _io.StringIO(); w = _csv.writer(o)
    w.writerow(["Ticket", "Shopper", "Order", "Order total", "Requested", "Proposed", "Reason", "Status", "Payment", "Approval"])
    for s in states():
        w.writerow([s["ticket_id"], s["shopper_id"], s["order_id"], s["order_total"], s["refund_amount_requested"], s.get("refund_amount") or "",
                    REASON.get(s["refund_reason"], s["refund_reason"]), STATUS.get(s["outcome"], (s["outcome"],))[0], PAYLBL.get(s.get("payment_status"), ""), s.get("approval_status") or ""])
    return _Response(o.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=refund_tickets.csv"})

# ---------------------------------------------------------------- ticket workspace
def workspace(tid):
    s = rt.store.get_state(tid)
    if s is None:
        abort(404)
    appr = rt.store.active_approval(tid); flags = s.get("flags") or []
    def chk(done, label, detail):
        return f'<div class="chk"><span class="dot {"y" if done else "n"}">{ic("check", 13) if done else ""}</span><div><b>{E(label)}</b><small>{E(detail)}</small></div></div>'
    prior = s.get("prior_payment_status")
    checks = "".join([
        chk(bool(s.get("ticket_category")), "Request classified", s.get("ticket_category") or "Not yet performed"),
        chk(bool(s.get("order_status")), "Order located", s.get("order_status") or "Not yet performed"),
        chk(s.get("refund_amount") is not None, "Refund amount validated", f"Proposed {money_s(s.get('refund_amount'))} of {money_s(s['order_total'])}; never above the order total" if s.get("refund_amount") is not None else "Not yet performed"),
        chk(prior is not None, "Duplicate payment check", PRIOR.get(prior, "Not yet performed")),
        chk(s.get("refund_amount") is not None, "Refund policy evaluated", "; ".join(FLAG.get(f, f) for f in flags) or "No policy flags raised"),
        chk(s.get("approval_status") in ("approved", "rejected"), "Human approval", (f'{s.get("approval_status").title()} by {s.get("approved_by")}' if s.get("approval_status") in ("approved", "rejected") else "Required, still pending")),
        chk(s.get("payment_status") in ("succeeded", "already_paid", "not_required"), "Payment", PAYLBL.get(s.get("payment_status"), "Not started"))])
    pay = q1("SELECT * FROM provider_payments WHERE ticket_id=?", tid); led = q1("SELECT * FROM ledger WHERE ticket_id=?", tid)
    phist = tbl(["Reference", "Amount", "Provider status", "Source"], [[E(p["reference"]), money_s(p["amount"]), E(p["status"]), E(p["source"])] for p in pay], "No payment recorded at the provider.")
    lh = tbl(["Ledger status", "Attempts", "Approval"], [[E(l["status"]), E(l["attempts"]), E(l["approval_ref"])] for l in led], "No ledger entry yet.")
    tl = [(e["at"], e["kind"].replace("_", " "), e["detail"]) for e in rt.store.events(tid)] + [(r["saved_at"], "workflow step: " + r["node"], {}) for r in q1("SELECT node,saved_at FROM checkpoint_log WHERE ticket_id=? ORDER BY id", tid)]
    tl.sort(key=lambda x: x[0])
    tlh = tbl(["Time (UTC)", "Recorded event", "Detail"], [[E(t[0][11:19]), E(t[1]), E(", ".join(f"{k}: {v}" for k, v in t[2].items()))] for t in tl], "No events yet.")
    scripted = appr and appr.get("reviewer") == "demo-scripted-reviewer"
    note = '<div class="demo">The approval on this ticket was recorded by a scripted demonstration reviewer (simulated), not by a person.</div>' if scripted else ""
    act = ""
    if s["outcome"] == "waiting_for_approval":
        act = (f'<div class="card" style="margin-top:16px"><h3>Reviewer decision</h3><p style="color:var(--mut);margin:6px 0 12px">Approving records the decision against {money_s(s.get("refund_amount"))}. '
               + ("A refund already exists, so approving records it and makes no new payment." if prior == "succeeded" else "The agent then pays once, using this ticket\u2019s idempotency key.")
               + '</p><button class="btn p" onclick="dlg(\'approve\')">Approve refund</button> <button class="btn d" onclick="dlg(\'reject\')">Reject with reason</button></div>')
    elif s["outcome"] == "paused_for_investigation":
        act = (f'<div class="card" style="margin-top:16px"><h3>Investigation</h3><p style="color:var(--mut);margin:6px 0 12px">{E(s.get("pause_reason"))}. Re-check asks the provider again and never pays. '
               f'If the refund is confirmed, the ticket returns to the approval queue.</p><form method="post" action="/ticket/{E(tid)}/recheck"><input name="operator" placeholder="Operator name" required aria-label="Operator name"> <button class="btn p">Re-check provider</button></form>'
               '<p style="color:var(--mut);font-size:13px;margin-top:8px">Demonstration: the simulated provider settles the original refund when re-checked.</p></div>')
    dlgh = (f'<dialog id="dlg"><form method="post" action="/ticket/{E(tid)}/decision"><h3 id="dt"></h3><input type="hidden" name="decision" id="dd">'
            '<label for="rv">Your name</label><input id="rv" name="reviewer" required><label for="nt">Reason (required to reject)</label><textarea id="nt" name="note" rows="3"></textarea>'
            '<label for="pc">Reviewer passcode (if your administrator set one)</label><input id="pc" name="passcode" type="password">'
            '<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:18px"><button type="button" class="btn" onclick="dlg()">Cancel</button><button class="btn p" id="ok">Confirm</button></div></form></dialog>'
            '<script>function dlg(k){var d=document.getElementById("dlg");if(!k){d.close();return}document.getElementById("dd").value=k;document.getElementById("dt").textContent=k=="approve"?"Confirm approval":"Confirm rejection";'
            'document.getElementById("nt").required=(k=="reject");d.showModal()}</script>')
    dl = lambda pairs: '<dl class="dl">' + "".join(f"<dt>{E(k)}</dt><dd>{v}</dd>" for k, v in pairs) + "</dl>"
    cust = dl([("Shopper", E(s["shopper_id"])), ("Message", E(s.get("ticket_message"))), ("Reason", E(REASON.get(s["refund_reason"], s["refund_reason"])))])
    order = dl([("Order", E(s["order_id"])), ("Order amount", money_s(s["order_total"])), ("Requested", money_s(s["refund_amount_requested"])), ("Proposed", money_s(s.get("refund_amount"))),
                ("Earlier attempts", E(s.get("previous_payment_attempts", 0)))])
    rec = f'<p><b>{E(RECLBL.get(s.get("recommendation"), "Not assessed"))}</b></p>' + (f'<p style="color:var(--mut);margin-top:6px">{E("; ".join(FLAG.get(f, f) for f in flags))}</p>' if flags else '<p style="color:var(--mut);margin-top:6px">No risks or exceptions were recorded.</p>')
    body = (f'{note}<div class="two"><div class="card"><h3>Customer</h3>{cust}<h3 style="margin-top:18px">Order</h3>{order}</div><div class="card"><h3>Agent decision summary</h3>{rec}<div style="margin-top:8px">{checks}</div></div></div>'
            f'{act}<div class="two" style="margin-top:16px"><div class="card"><h3>Payment history</h3>{phist}<div style="margin-top:12px">{lh}</div></div><div class="card"><h3>Final outcome</h3>{st_badge(s)}<p style="color:var(--mut);margin-top:8px">Payment: {E(PAYLBL.get(s.get("payment_status"), "Not started"))}. Provider payments recorded: {len(pay)}.</p></div></div>'
            f'<div class="card" style="margin-top:16px"><h3>Audit timeline</h3>{tlh}</div>{dlgh}')
    return shell(tid, f'{REASON.get(s["refund_reason"], s["refund_reason"])} · {s["shopper_id"]}', "tickets", body, st_badge(s))

# ---------------------------------------------------------------- other pages
def approvals_page():
    S = [s for s in states() if s["outcome"] == "waiting_for_approval"]
    qh = tbl(["Ticket", "Proposed", "Recommendation", "Earlier refund check", ""], [[idl(s), money_s(s.get("refund_amount")), E(RECLBL.get(s.get("recommendation"), "")), E(PRIOR.get(s.get("prior_payment_status"), "")), f'<a class="btn p" href="/ticket/{E(s["ticket_id"])}">Review</a>'] for s in S], "No tickets are waiting for approval.")
    d = q1("SELECT * FROM approvals ORDER BY rowid DESC")
    dh = tbl(["Ticket", "Decision", "Reviewer", "Amount", "When (UTC)", "Type"], [[E(x["ticket_id"]), badge(x["decision"].title(), "green" if x["decision"] == "approved" else "red"), E(x["reviewer"]), money_s(x["refund_amount"]), E(x["decided_at"][:19].replace("T", " ")), "Simulated" if x["simulated"] else "Reviewer"] for x in d], "No decisions recorded yet.")
    return shell("Approvals", "The agent cannot pay until a decision is recorded here.", "approvals", f'<div class="card"><h3>Awaiting decision</h3>{qh}</div><div class="card" style="margin-top:16px"><h3>Decision history</h3>{dh}</div>')

def investigations_page():
    S = [s for s in states() if s["outcome"] in ("paused_for_investigation", "failed")]
    rows = [[idl(s), st_badge(s), E(PAYLBL.get(s.get("payment_status"), "")), E(s.get("pause_reason") or s.get("failure_reason") or ""), f'<a class="btn" href="/ticket/{E(s["ticket_id"])}">Investigate</a>'] for s in S]
    return shell("Investigations", "Cases where a payment outcome could not be verified.", "investigations", f'<div class="card">{tbl(["Ticket", "Status", "Payment", "Why", ""], rows, "No cases need investigation.")}</div>')

def payments_page():
    P = q1("SELECT * FROM provider_payments ORDER BY created_at"); C = q1("SELECT ticket_id, result, COUNT(*) n FROM provider_calls GROUP BY ticket_id, result")
    ph = tbl(["Ticket", "Reference", "Amount", "Provider status", "Source"], [[f'<a class="id" href="/ticket/{E(p["ticket_id"])}">{E(p["ticket_id"])}</a>', E(p["reference"]), money_s(p["amount"]), E(p["status"]), E(p["source"])] for p in P], "No provider payments recorded.")
    ch = tbl(["Ticket", "Provider call result", "Count"], [[E(c["ticket_id"]), E(c["result"].replace("_", " ")), E(c["n"])] for c in C], "The agent has made no payment calls yet.")
    return shell("Payments", "Provider records and the agent\u2019s own payment calls.", "payments", f'<div class="card"><h3>Provider payments</h3>{ph}</div><div class="card" style="margin-top:16px"><h3>Agent payment calls</h3>{ch}</div>')

def agent_page():
    ev = [(e["at"], e["ticket_id"], e["kind"].replace("_", " "), ", ".join(f"{k}: {v}" for k, v in e["detail"].items())) for e in rt.store.events()]
    st = [(r["saved_at"], r["ticket_id"], "workflow step: " + r["node"].replace(":", " "), "") for r in q1("SELECT ticket_id,node,saved_at FROM checkpoint_log WHERE node!='__init__'")]
    A = sorted(ev + st, reverse=True)[:60]
    cur = [s for s in states() if s["outcome"] in ("in_progress", "failed")]
    status = f'<p>{"Running: " + ", ".join(s["ticket_id"] for s in cur) if cur else "Idle. No ticket is currently being assessed."}</p>'
    return shell("AI agent activity", "Recorded workflow steps and events, newest first. Nothing here is simulated for display.", "agent",
                 f'<div class="card" style="margin-bottom:16px"><h3>Agent status</h3>{status}</div><div class="card">{tbl(["Time (UTC)", "Ticket", "Recorded activity", "Detail"], [[E(a[0][:19].replace("T", " ")), E(a[1]), E(a[2]), E(a[3])] for a in A], "No agent activity recorded.")}</div>')

def policies_page():
    R = [("Every refund needs human approval", "Rows marked as not needing approval still wait for a reviewer."), ("Approval is bound to the case", "Ticket, order, shopper and exact amount must match, or the approval is invalidated."),
         ("Refund cap", "The amount must be above zero and no more than the order total, checked again at payment time. Requests above the total are capped and sent to manual review."),
         ("Change of mind", "Needs a person. No return-window policy is defined in this release."), ("One idempotency key per ticket", "refund:ticket-id, so a resume can never create a second payment."),
         ("Verify before paying", "A succeeded refund is recorded without a new payment. A non-final or unprovable outcome pauses the ticket."), ("Errors during payment", "Never retried blindly: the provider is checked first."),
         ("Retries", "At most 3 attempts for safe steps, waiting 2s then 4s, honouring Retry-After and x-should-retry."), ("Paused tickets", "Stay paused until a person re-checks them. The agent never pays them by itself.")]
    return shell("Refund policies", "The rules enforced in code, version 1.0.0.", "policies", '<div class="card">' + "".join(f'<div class="chk"><span class="dot y">{ic("check", 13)}</span><div><b>{E(a)}</b><small>{E(b)}</small></div></div>' for a, b in R) + "</div>")

def audit_page():
    ev = rt.store.events(); rows = [[E(e["at"][:19].replace("T", " ")), E(e["ticket_id"]), E(e["kind"].replace("_", " ")), E(", ".join(f"{k}: {v}" for k, v in e["detail"].items()))] for e in reversed(ev)]
    return shell("Audit logs", "Every recorded event, newest first.", "audit", f'<div class="card">{tbl(["Time (UTC)", "Ticket", "Event", "Detail"], rows, "No events recorded.")}</div>')

# ---------------------------------------------------------------- wire up (existing backend routes are kept)
_decide_orig = app.view_functions["decide"]

def decide_guarded(tid):
    if request.form.get("decision") == "reject" and not (request.form.get("note") or "").strip():
        return "A documented reason is required to reject.", 400
    pc = os.environ.get("REVIEWER_PASSCODE")
    if pc and request.form.get("passcode", "") != pc:
        return "Reviewer passcode is incorrect.", 403
    return _decide_orig(tid)

app.view_functions["decide"] = decide_guarded
for _ep, _fn in {"index": landing, "detail": workspace}.items():
    app.view_functions[_ep] = _fn
for _rule, _fn in [("/app", overview), ("/app/tickets", tickets), ("/app/agent", agent_page), ("/app/approvals", approvals_page), ("/app/investigations", investigations_page),
                   ("/app/payments", payments_page), ("/app/policies", policies_page), ("/app/audit", audit_page), ("/export.csv", export_csv)]:
    app.add_url_rule(_rule, endpoint="ui_" + _fn.__name__, view_func=_fn)

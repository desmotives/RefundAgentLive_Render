"""Render entry point: Refund Agent Live.

Runs the 8 live-check tickets through the real agent (simulated payment provider, no real money) and serves
a small review app. It changes no agent code and imports only stable parts of the refund_agent package.

Demo behaviour (set DEMO_FAULTS=0 to switch it off):
  * RT-1046 crashes just before the approval gate and restarts from its checkpoint. After a person approves it,
    the provider takes the payment but the reply is lost (HTTP 500); the agent finds the payment instead of paying again.
  * RT-1045 (crash ticket) is finished at start-up by a SCRIPTED operator re-check and a simulated approval, then a
    repeat-run check is recorded. Set DEMO_PREFINISH=0 to leave it paused.
Optional: REVIEWER_PASSCODE protects approve, reject, re-check and reset. Without it those buttons are open.
"""
import csv
import hmac
import io
import os
import random
import tempfile
import threading
import time
from functools import wraps

from flask import Flask, Response, abort, redirect, request
from markupsafe import escape

from refund_agent.config import Settings
from refund_agent.errors import SimulatedCrash
from refund_agent.faults import FaultInjector
from refund_agent.replay import load_tickets, seed_and_inject
from refund_agent.runtime import build_runtime
from refund_agent.store import idempotency_key

TICKETS = r"""ticket_id,order_id,shopper_id,created_at,order_total,refund_amount_requested,refund_reason,ticket_message,original_run_status,recorded_error_code,recorded_error_type,error_at_step,consecutive_error_count,crash_after_approval,payment_attempted_in_original_run,needs_human_approval
RT-1041,ORD-50812,SH-2714,2026-11-27T09:14:02Z,84.50,84.50,not_delivered,My parcel says delivered but nothing arrived. I checked with my neighbours and the building office. Can I get my money back?,stalled,529,overloaded_error,check_order,4,false,false,true
RT-1042,ORD-50827,SH-2388,2026-11-27T13:48:37Z,389.00,312.00,damaged_item,"The standing desk arrived with a bent leg and a crack along one edge of the top. I'd like a refund for the frame and the top, but I'm keeping the cable tray that came with it.",open,500,api_error,decide_refund,2,false,false,true
RT-1043,ORD-50839,SH-2561,2026-11-28T08:22:15Z,46.00,58.00,changed_mind,I don't want the throw blanket anymore. Please refund $58 so it covers my return postage too.,open,529,overloaded_error,decide_refund,1,false,false,false
RT-1044,ORD-50846,SH-2903,2026-11-28T15:07:49Z,129.98,64.99,duplicate_charge,My card statement shows I was charged twice for the same order of two ceramic planters. Please refund the extra $64.99 charge.,stalled,529,overloaded_error,classify_ticket,3,false,false,true
RT-1045,ORD-50858,SH-2247,2026-11-29T10:31:26Z,212.40,212.40,wrong_item,"I ordered the espresso grinder in black and received a hand blender instead. I've already sent it back with the prepaid label, so please refund the full order.",stalled,529,overloaded_error,issue_refund,2,true,true,true
RT-1046,ORD-50871,SH-2135,2026-11-29T17:56:03Z,74.25,74.25,not_delivered,Tracking has said out for delivery since Wednesday and the courier now says the parcel was lost. I'd like a full refund please.,stalled,500,api_error,approval_gate,1,true,false,true
RT-1047,ORD-50877,SH-2482,2026-11-30T11:12:44Z,158.00,38.50,damaged_item,"One of the four glass tumblers in the set arrived shattered. Can you refund just that one plus its share of shipping, which comes to $38.50?",stalled,500,api_error,notify_shopper,2,false,true,true
RT-1048,ORD-50893,SH-2650,2026-11-30T16:41:55Z,27.80,18.90,late_delivery,The birthday card and wrapping paper arrived five days after the guaranteed date and the party had already happened. Please refund the express shipping I paid for.,open,529,overloaded_error,check_order,1,false,false,true
"""
_f = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8", newline="")
_f.write(TICKETS)
_f.close()

DEMO = os.environ.get("DEMO_FAULTS", "1") != "0"
CRASH_TICKET = os.environ.get("DEMO_CRASH_TICKET", "RT-1046")
FINISH_TICKET = os.environ.get("DEMO_FINISH_TICKET", "RT-1045")
SCRIPTED_OP, SCRIPTED_REV = "demo-scripted-operator", "demo-scripted-reviewer"
TABLES = ("checkpoints", "checkpoint_log", "ticket_index", "approvals", "ledger", "events",
          "notifications", "provider_payments", "provider_calls")

LOCK = threading.RLock()          # one sqlite connection: serve one request at a time
_seeding = {"on": True}
settings = Settings.from_env()
os.makedirs(os.path.dirname(settings.db_path) or ".", exist_ok=True)
faults = FaultInjector()
rt = build_runtime(settings, faults, os.environ.get("REFUND_ENGINE", "builtin"),
                   sleep=lambda s: None if _seeding["on"] else time.sleep(s), rng=random.Random())


def q(sql, *a):
    return rt.store.conn.execute(sql, a).fetchall()


# ---------------------------------------------------------------- agent actions
def seed():
    rows = load_tickets(_f.name)
    seed_and_inject(rt, rows)
    if DEMO:
        faults.add_crash_before(CRASH_TICKET, "approval_gate")
        faults.add_payment_fault(CRASH_TICKET, "error_after_commit", 1, 500, "api_error")
    for r in rows:
        try:
            rt.engine.start(r)
        except SimulatedCrash:
            rt.engine.resume(r["ticket_id"])                  # restart from the saved checkpoint
    for _ in range(3):                                        # tickets that ran out of retries are resumed
        for s in rt.store.list_states():
            if s["outcome"] == "failed":
                rt.engine.resume(s["ticket_id"])


def recheck(tid, operator):
    """Re-ask the provider about a paused ticket. Never pays: the ticket returns to the approval gate."""
    state = rt.store.get_state(tid)
    if state is None or state["outcome"] != "paused_for_investigation":
        return 409, "Ticket is not paused."
    if rt.engine.name != "builtin":
        return 501, "Re-check is only available with the built-in engine."
    key = idempotency_key(tid)
    row = rt.provider.lookup(key)
    if row is None:
        return 409, "The provider has no record for this ticket. Investigate manually."
    if row["status"] != "succeeded":
        if not DEMO:
            return 409, f"Provider status is still '{row['status']}'. Try again later."
        rt.store.conn.execute("UPDATE provider_payments SET status='succeeded' WHERE idempotency_key=?", (key,))
        rt.store.log(tid, "demo_provider_settled", {"was": row["status"]})
    rt.store.log(tid, "operator_recheck", {"operator": operator, "provider_ref": row["reference"]})
    cp = rt.store.load_checkpoint(tid)
    rt.store.save_checkpoint(tid, {**cp["state"], "outcome": "in_progress", "payment_status": None, "pause_reason": None},
                             "decide_refund", "in_progress", node="operator_recheck")
    rt.engine.resume(tid)
    return 200, "ok"


def snapshot(tid):
    refs = [r[0] for r in q("SELECT reference FROM provider_payments WHERE ticket_id=? ORDER BY reference", tid)]
    return {"ref": ", ".join(refs) or "none", "count": len(refs),
            "calls": q("SELECT COUNT(*) FROM provider_calls WHERE ticket_id=? AND result='committed'", tid)[0][0]}


def repeat_check(tid, by):
    """Retry the payment step of a ticket that is already paid, and compare payments before and after. Never pays."""
    s = rt.store.get_state(tid)
    if s is None or s["outcome"] != "completed" or s.get("payment_status") not in ("succeeded", "already_paid"):
        return 409, "Only a refunded ticket can be re-checked."
    if rt.engine.name != "builtin":
        return 501, "Repeat check is only available with the built-in engine."
    before = snapshot(tid)
    if before["count"] < 1:
        return 409, "No payment is recorded at the provider for this ticket."
    cp = rt.store.load_checkpoint(tid)
    rt.store.save_checkpoint(tid, {**cp["state"], "outcome": "in_progress", "payment_status": None},
                             "issue_refund", "in_progress", node="repeat_check")
    rt.engine.resume(tid)                                     # the real payment step: it must find the payment, not pay
    after = snapshot(tid)
    rt.store.log(tid, "repeat_check", {"by": by, "before": before, "after": after, "same": before == after})
    return 200, "ok"


def prefinish():
    if not (DEMO and os.environ.get("DEMO_PREFINISH", "1") != "0"):
        return
    s = rt.store.get_state(FINISH_TICKET)
    if s and s["outcome"] == "paused_for_investigation" and recheck(FINISH_TICKET, SCRIPTED_OP)[0] == 200:
        s = rt.store.get_state(FINISH_TICKET)
        if s["outcome"] == "waiting_for_approval":
            rt.store.record_approval(s, "approved", SCRIPTED_REV, note="scripted demo run (simulated approval)", simulated=True)
            rt.engine.resume(FINISH_TICKET)
    if rt.store.events(FINISH_TICKET, "repeat_check") == []:
        repeat_check(FINISH_TICKET, "start-up (scripted)")


def reset_demo():
    for t in TABLES:
        rt.store.conn.execute(f"DELETE FROM {t}")
    faults.__init__()
    _seeding["on"] = True
    seed()
    prefinish()
    _seeding["on"] = False


if not rt.store.list_states():
    seed()
prefinish()
_seeding["on"] = False

# ---------------------------------------------------------------- labels and small helpers
STATUS = {"waiting_for_approval": ("Awaiting approval", "amber"), "paused_for_investigation": ("Under investigation", "red"),
          "completed": ("Resolved", "green"), "failed": ("Failed, can resume", "red"), "in_progress": ("In progress", "blue")}
REASON = {"not_delivered": "Not delivered", "duplicate_charge": "Duplicate charge", "damaged_item": "Damaged item",
          "changed_mind": "Changed mind", "wrong_item": "Wrong item", "late_delivery": "Late delivery"}
PAY = {"unknown": "Payment unverified", "already_paid": "Already refunded", "succeeded": "Refunded",
       "not_required": "No payment needed", None: "Not started"}
REC = {"refund": "Recommend refund", "manual_review": "Manual review", "investigate": "Investigate payment"}
PRIOR = {"none": "No earlier refund found", "succeeded": "Earlier refund found", "unknown": "Earlier refund unverified"}
FLAG = {"requested_exceeds_order_total": "Requested more than the order total",
        "change_of_mind_needs_policy_check": "Change of mind: needs a return-window decision",
        "payment_status_unknown": "Earlier payment outcome unknown", "refund_already_issued": "A refund already exists"}


def E(x):
    return str(escape("" if x is None else x))


def usd(v):
    try:
        return "$" + format(float(v), ",.2f")
    except (TypeError, ValueError):
        return "-"


def badge(text, tone):
    return f'<span class="b {tone}">{E(text)}</span>'


def st_badge(s):
    return badge(*STATUS.get(s["outcome"], (s["outcome"], "gray")))


def idl(tid):
    return f'<a class="id" href="/ticket/{E(tid)}">{E(tid)}</a>'


def tbl(heads, rows, empty="Nothing to show yet."):
    if not rows:
        return f'<div class="empty">{E(empty)}</div>'
    return ('<div class="wrap"><table><thead><tr>' + "".join(f"<th>{E(h)}</th>" for h in heads) + "</tr></thead><tbody>"
            + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows) + "</tbody></table></div>")


def detail_str(d):
    return ", ".join(f"{k}: {v}" for k, v in d.items() if not isinstance(v, dict))


def authorized():
    pc = os.environ.get("REVIEWER_PASSCODE")
    return not pc or hmac.compare_digest(request.form.get("passcode", "").encode(), pc.encode())


def blocked(s):
    return s["outcome"] == "paused_for_investigation" or s.get("prior_payment_status") == "unknown" \
        or s.get("payment_status") == "unknown"


def last_check(tid):
    ev = rt.store.events(tid, "repeat_check")
    return (ev[-1], len(ev), sum(1 for e in ev if e["detail"].get("same"))) if ev else None


def check_table(tid):
    lc = last_check(tid)
    if not lc:
        return '<p class="mut">No repeat-run check has been run for this ticket yet.</p>'
    e, n, ok = lc
    b, a = e["detail"]["before"], e["detail"]["after"]
    row = lambda name, x, y: [E(name), E(x), E(y), badge("Same", "green") if x == y else badge("Changed", "red")]
    t = tbl(["Measure", "Before retry", "After retry", "Result"],
            [row("Payment reference", b["ref"], a["ref"]), row("Payments at the provider", b["count"], a["count"]),
             row("New payment calls made by the agent", b["calls"], a["calls"])])
    verdict = ("No second payment: the reference and the count stayed the same." if e["detail"]["same"]
               else "A payment changed. Investigate this ticket.")
    return (f'{t}<p style="margin-top:10px"><b>{E(verdict)}</b></p><p class="mut">Last run {E(e["at"][:19].replace("T", " "))} UTC '
            f'({E(e["detail"].get("by"))}). Run {n} time(s), unchanged in {ok} of {n}.</p>')


# ---------------------------------------------------------------- layout
CSS = """:root{--bg:#f6f7fb;--ink:#0f1b3d;--mut:#5b6785;--line:#e4e7f0;--ind:#4338ca;--green:#0f7a4d;--gbg:#e3f6ec;--amber:#8a5a00;--abg:#fff3d6;--red:#a3262f;--rbg:#fde8ea;--blue:#1d4ed8;--bbg:#e5eeff;--gray:#475069;--grbg:#eceef4}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}a{color:inherit;text-decoration:none}h1,h2,h3,p{margin:0}h3{margin-bottom:8px}
.btn{display:inline-flex;align-items:center;padding:9px 16px;border-radius:9px;border:1px solid var(--line);background:#fff;font:600 14px inherit;cursor:pointer}.btn:hover{border-color:#b9bfd8}.btn.p{background:var(--ind);border-color:var(--ind);color:#fff}.btn.d{background:var(--red);border-color:var(--red);color:#fff}
.btn:focus-visible,input:focus-visible,select:focus-visible,a:focus-visible{outline:3px solid #a5acf5;outline-offset:2px}
.b{display:inline-block;padding:2px 10px;border-radius:99px;font:600 12px inherit;white-space:nowrap}.b.green{background:var(--gbg);color:var(--green)}.b.amber{background:var(--abg);color:var(--amber)}.b.red{background:var(--rbg);color:var(--red)}.b.blue{background:var(--bbg);color:var(--blue)}.b.gray{background:var(--grbg);color:var(--gray)}
.card{background:#fff;border:1px solid var(--line);border-radius:14px;padding:20px}.mut{color:var(--mut)}.app{display:grid;grid-template-columns:220px 1fr;min-height:100vh}
.side{background:#0f1b3d;padding:20px 12px;position:sticky;top:0;height:100vh;display:flex;flex-direction:column;gap:3px}.side a{padding:9px 12px;border-radius:9px;color:#c9d0ea;font-size:14px}.side a:hover{background:rgba(255,255,255,.08)}.side a.on{background:rgba(255,255,255,.15);color:#fff}.side .brand{color:#fff;font-weight:700;font-size:16px;padding:4px 12px 16px}
.main{padding:26px 32px 60px;min-width:0}.note{background:#eef0ff;border:1px solid #d6d9ff;color:#2c2a8a;padding:9px 14px;border-radius:10px;font-size:13px;margin-bottom:16px}.top{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;flex-wrap:wrap;margin-bottom:18px}.top h1{font-size:24px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:14px;margin-bottom:16px}.kpi .l{color:var(--mut);font-size:13px}.kpi .v{font-size:26px;font-weight:700}
.two{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-bottom:16px}.wrap{overflow-x:auto}table{border-collapse:collapse;width:100%}th{font:600 12px inherit;text-transform:uppercase;letter-spacing:.04em;color:var(--mut);text-align:left;padding:9px 12px;border-bottom:1px solid var(--line);white-space:nowrap}td{padding:11px 12px;border-bottom:1px solid #eef0f6}
.id{display:inline-block;padding:3px 10px;border-radius:8px;background:#eef0ff;color:var(--ind);font:600 13px ui-monospace,Menlo,monospace}.tools{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px}input,select,textarea{font:inherit;padding:9px 12px;border:1px solid var(--line);border-radius:9px;background:#fff;color:var(--ink)}
.dl{display:grid;grid-template-columns:150px 1fr;gap:6px 14px;font-size:14px}.dl dt{color:var(--mut)}.dl dd{margin:0}.chk{padding:8px 0;border-bottom:1px solid #eef0f6}.chk:last-child{border:0}.chk small{display:block;color:var(--mut)}.empty{text-align:center;color:var(--mut);padding:24px}
dialog{border:0;border-radius:14px;padding:24px;max-width:440px;width:92%;box-shadow:0 20px 60px rgba(15,27,61,.3)}dialog::backdrop{background:rgba(15,27,61,.5)}dialog label{display:block;margin:12px 0 4px;font-weight:600;font-size:13px}dialog input,dialog textarea{width:100%}
.pub{max-width:1000px;margin:0 auto;padding:0 24px 40px}.hero{padding:56px 0 28px}.hero h1{font-size:clamp(32px,5vw,48px);line-height:1.1;max-width:700px}.hero p{font-size:18px;color:var(--mut);max-width:640px;margin:16px 0 24px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px;margin:12px 0 28px}.grid h3{font-size:16px}.grid p{color:var(--mut);font-size:14px}
@media(max-width:900px){.app,.two{grid-template-columns:1fr}.side{position:static;height:auto;flex-direction:row;flex-wrap:wrap}.side .brand{display:none}.main{padding:18px 14px 50px}.dl{grid-template-columns:1fr}}"""

NAV = [("Overview", "/app"), ("Refund tickets", "/app/tickets"), ("AI agent activity", "/app/agent"), ("Approvals", "/app/approvals"),
       ("Investigations", "/app/investigations"), ("Payments", "/app/payments"), ("Refund policies", "/app/policies")]


def page(title, body):
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{E(title)} · Refund Agent Live</title><style>{CSS}</style></head><body>{body}</body></html>')


def shell(title, sub, active, body, actions=""):
    nav = "".join(f'<a href="{h}" class="{"on" if l == active else ""}">{l}</a>' for l, h in NAV)
    scripted = q("SELECT 1 FROM approvals WHERE reviewer=? LIMIT 1", SCRIPTED_REV)
    extra = f" {E(FINISH_TICKET)} was finished by a scripted operator and a simulated approval." if scripted else ""
    return page(title, f'<div class="app"><nav class="side"><a class="brand" href="/">Refund Agent Live</a>{nav}</nav><main class="main">'
                f'<div class="note">Demonstration data. Simulated payment provider: no real money moves.{extra}</div>'
                f'<div class="top"><div><h1>{E(title)}</h1><p class="mut">{E(sub)}</p></div><div>{actions}</div></div>{body}</main></div>')


def view(rule, **kw):
    def deco(f):
        @wraps(f)
        def locked(*a, **k):
            with LOCK:
                return f(*a, **k)
        app.add_url_rule(rule, endpoint=f.__name__, view_func=locked, **kw)
        return f
    return deco


app = Flask(__name__)


@app.get("/healthz")
def healthz():
    return "ok"


# ---------------------------------------------------------------- public landing
@view("/")
def landing():
    cards = [("Approval first", "No refund is paid until a person approves it. The approval must match the ticket, order, shopper and amount."),
             ("Pay once", "One key per ticket. Before paying, the agent asks the provider whether a refund already exists."),
             ("Resumes after a crash", "State is saved after every step, so a crashed ticket continues where it stopped."),
             ("Every step recorded", "Retries, pauses, approvals and payments are stored and shown in the app.")]
    c = "".join(f'<div class="card"><h3>{E(t)}</h3><p>{E(d)}</p></div>' for t, d in cards)
    tries = [("RT-1045", "Crash ticket: repeat-run check"), ("RT-1046", "Approve it and watch a lost payment reply recover"),
             ("RT-1043", "Asks for more than the order total")]
    t = "".join(f'<p style="margin:8px 0"><a class="btn" href="/ticket/{i}">{i}</a> <span class="mut">{E(d)}</span></p>' for i, d in tries)
    return page("Refund agent", f'<div class="pub"><section class="hero"><h1>Refund agent: waits for a person, pays once</h1>'
                f'<p>Eight stalled refund tickets from the 27 to 30 November live-check. The agent checks each one, waits for approval, '
                f'and never pays the same refund twice. The assessment is rule-based workflow code (no language model), and payments are simulated.</p>'
                f'<a class="btn p" href="/app/tickets">Open refund tickets</a> <a class="btn" href="/ticket/RT-1045#repeat">RT-1045 repeat-run check</a></section>'
                f'<div class="grid">{c}</div><h2 style="font-size:22px">Try these tickets</h2>{t}</div>')


# ---------------------------------------------------------------- workspace pages
@view("/app")
def overview():
    S = rt.store.list_states()
    n = lambda o: sum(s["outcome"] == o for s in S)
    paid = q("SELECT COUNT(*), COALESCE(SUM(CAST(amount AS REAL)),0) FROM provider_payments WHERE status='succeeded'")[0]
    kp = [("Refund tickets", len(S)), ("Awaiting approval", n("waiting_for_approval")), ("Resolved", n("completed")),
          ("Under investigation", n("paused_for_investigation")), ("Payments at provider", paid[0]), ("Refunded (simulated)", usd(paid[1]))]
    k = "".join(f'<div class="card kpi"><div class="l">{E(l)}</div><div class="v">{E(v)}</div></div>' for l, v in kp)
    queue = tbl(["Ticket", "Proposed", "Reason"], [[idl(s["ticket_id"]), usd(s.get("refund_amount")), E(REASON.get(s["refund_reason"], ""))]
                                                   for s in S if s["outcome"] == "waiting_for_approval"], "Nothing is waiting for approval.")
    reset = ('<form method="post" action="/reset" onsubmit="return confirm(\'Reset all tickets to the start?\')" style="display:flex;gap:8px">'
             + ('<input type="password" name="passcode" placeholder="Passcode" aria-label="Passcode">' if os.environ.get("REVIEWER_PASSCODE") else "")
             + '<button class="btn">Reset demo</button></form>')
    return shell("Overview", "Live figures from the application database.", "Overview",
                 f'<div class="kpis">{k}</div><div class="two"><div class="card"><h3>Approval queue</h3>{queue}</div>'
                 f'<div class="card"><h3>RT-1045 repeat-run check</h3>{check_table("RT-1045")}'
                 f'<p style="margin-top:10px"><a class="btn" href="/ticket/RT-1045#repeat">Open RT-1045</a></p></div></div>', reset)


@view("/app/tickets")
def tickets():
    a = request.args
    qs, fs = (a.get("q") or "").strip().lower(), a.get("status", "")
    S = [s for s in rt.store.list_states() if (not qs or qs in (s["ticket_id"] + s["shopper_id"] + s["order_id"]).lower())
         and (not fs or s["outcome"] == fs)]
    opts = '<option value="">All statuses</option>' + "".join(
        f'<option value="{k}" {"selected" if k == fs else ""}>{v[0]}</option>' for k, v in STATUS.items())
    form = (f'<form class="tools" method="get"><input type="search" name="q" value="{E(a.get("q", ""))}" placeholder="Search ticket, shopper or order" aria-label="Search">'
            f'<select name="status" aria-label="Status">{opts}</select><button class="btn p">Filter</button><a class="btn" href="/app/tickets">Reset</a></form>')
    rows = [[idl(s["ticket_id"]), E(s["shopper_id"]), E(s["order_id"]), usd(s["order_total"]), usd(s["refund_amount_requested"]),
             E(REASON.get(s["refund_reason"], s["refund_reason"])), E(REC.get(s.get("recommendation"), "Not assessed")), st_badge(s),
             E(PAY.get(s.get("payment_status"), s.get("payment_status"))), f'<a class="btn" href="/ticket/{E(s["ticket_id"])}">Open</a>'] for s in S]
    return shell("Refund tickets", "Search, filter and open any case.", "Refund tickets",
                 f'<div class="card">{form}' + tbl(["Ticket", "Shopper", "Order", "Order total", "Requested", "Reason", "Recommendation", "Status", "Payment", ""],
                                                   rows, "No tickets match.") + "</div>", '<a class="btn" href="/export.csv">Export CSV</a>')


@view("/export.csv")
def export_csv():
    o = io.StringIO()
    w = csv.writer(o)
    w.writerow(["Ticket", "Shopper", "Order", "Order total", "Requested", "Proposed", "Reason", "Status", "Payment", "Approval"])
    for s in rt.store.list_states():
        w.writerow([s["ticket_id"], s["shopper_id"], s["order_id"], s["order_total"], s["refund_amount_requested"], s.get("refund_amount") or "",
                    REASON.get(s["refund_reason"], s["refund_reason"]), STATUS.get(s["outcome"], (s["outcome"],))[0],
                    PAY.get(s.get("payment_status"), ""), s.get("approval_status") or ""])
    return Response(o.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=refund_tickets.csv"})


@view("/ticket/<tid>")
def ticket(tid):
    s = rt.store.get_state(tid)
    if s is None:
        abort(404)
    appr, prior, flags = rt.store.active_approval(tid), s.get("prior_payment_status"), s.get("flags") or []

    def step(done, label, text):
        return f'<div class="chk">{"✔" if done else "○"} <b>{E(label)}</b><small>{E(text)}</small></div>'
    ap = s.get("approval_status")
    steps = "".join([
        step(bool(s.get("ticket_category")), "Request classified", s.get("ticket_category") or "Not yet"),
        step(bool(s.get("order_status")), "Order checked", s.get("order_status") or "Not yet"),
        step(s.get("refund_amount") is not None, "Refund amount set",
             f"{usd(s.get('refund_amount'))} of {usd(s['order_total'])}, never above the order total" if s.get("refund_amount") is not None else "Not yet"),
        step(prior is not None, "Earlier payment check", PRIOR.get(prior, "Not yet")),
        step(ap in ("approved", "rejected"), "Human approval", f"{ap.title()} by {s.get('approved_by')}" if ap in ("approved", "rejected") else "Required, pending"),
        step(s.get("payment_status") in ("succeeded", "already_paid", "not_required"), "Payment", PAY.get(s.get("payment_status"), "Not started"))])
    pays = q("SELECT * FROM provider_payments WHERE ticket_id=?", tid)
    ptab = tbl(["Reference", "Amount", "Provider status", "Source"], [[E(p["reference"]), usd(p["amount"]), E(p["status"]), E(p["source"])] for p in pays],
               "No payment recorded at the provider.")
    act = ""
    if s["outcome"] == "waiting_for_approval" and not blocked(s):
        act = (f'<div class="card" style="margin-bottom:16px"><h3>Reviewer decision</h3><p class="mut" style="margin-bottom:12px">Approving records the decision for '
               f'{usd(s.get("refund_amount"))}. ' + ("A refund already exists, so approving records it and pays nothing new." if prior == "succeeded"
                                                    else "The agent then pays once, using this ticket\u2019s key.") +
               '</p><button class="btn p" onclick="dlg(\'approve\')">Approve refund</button> <button class="btn d" onclick="dlg(\'reject\')">Reject with reason</button></div>')
    elif s["outcome"] == "paused_for_investigation":
        act = (f'<div class="card" style="margin-bottom:16px"><h3>Investigation</h3><p class="mut" style="margin-bottom:12px">{E(s.get("pause_reason"))}. '
               f'Re-check asks the provider again and never pays. If the refund is confirmed, the ticket returns to the approval queue.</p>'
               f'<form method="post" action="/ticket/{E(tid)}/recheck" style="display:flex;gap:8px;flex-wrap:wrap"><input name="operator" placeholder="Operator name" required aria-label="Operator name">'
               + ('<input type="password" name="passcode" placeholder="Passcode" aria-label="Passcode">' if os.environ.get("REVIEWER_PASSCODE") else "")
               + '<button class="btn p">Re-check provider</button></form></div>')
    elif s["outcome"] == "failed":
        act = (f'<div class="card" style="margin-bottom:16px"><h3>Stopped at {E(s.get("failed_node"))}</h3><p class="mut" style="margin-bottom:12px">Progress is saved.</p>'
               f'<form method="post" action="/ticket/{E(tid)}/resume"><button class="btn p">Resume from the saved step</button></form></div>')
    elif blocked(s):
        act = f'<div class="note" style="background:#fde8ea;border-color:#f3c0c6;color:var(--red)">Payment blocked: {E(s.get("pause_reason") or "payment status unknown")}</div>'
    can_check = s["outcome"] == "completed" and s.get("payment_status") in ("succeeded", "already_paid") and pays
    rep = (f'<div class="card" id="repeat" style="margin-bottom:16px"><h3>Repeat-run check</h3><p class="mut" style="margin-bottom:12px">Retries this ticket\u2019s payment step and compares '
           f'the payments before and after. The check cannot pay.</p>{check_table(tid)}'
           + (f'<form method="post" action="/ticket/{E(tid)}/repeat-check" style="margin-top:12px"><button class="btn p">Retry now and compare</button></form>' if can_check else "") + '</div>')
    scripted = appr and appr.get("reviewer") == SCRIPTED_REV
    note = '<div class="note">This ticket was finished by a scripted demo run (simulated operator and approval), not by a person.</div>' if scripted else ""
    tl = [(e["at"], e["kind"].replace("_", " "), detail_str(e["detail"])) for e in rt.store.events(tid) if e["kind"] != "checkpoint"] + \
         [(r["saved_at"], "step: " + r["node"].replace(":", " "), "") for r in q("SELECT node,saved_at FROM checkpoint_log WHERE ticket_id=? AND node!='__init__' ORDER BY id", tid)]
    tl.sort(key=lambda x: x[0])
    dl = lambda p: '<dl class="dl">' + "".join(f"<dt>{E(k)}</dt><dd>{v}</dd>" for k, v in p) + "</dl>"
    cust = dl([("Shopper", E(s["shopper_id"])), ("Message", E(s.get("ticket_message"))), ("Reason", E(REASON.get(s["refund_reason"], s["refund_reason"]))),
               ("Order", E(s["order_id"])), ("Order total", usd(s["order_total"])), ("Requested", usd(s["refund_amount_requested"])),
               ("Proposed", usd(s.get("refund_amount"))), ("Earlier attempts", E(s.get("previous_payment_attempts", 0)))])
    rec = (f'<p><b>{E(REC.get(s.get("recommendation"), "Not assessed"))}</b></p><p class="mut" style="margin:4px 0 8px">'
           f'{E("; ".join(FLAG.get(f, f) for f in flags)) or "No flags raised."}</p>{steps}')
    dlg = (f'<dialog id="dlg"><form method="post" action="/ticket/{E(tid)}/decision"><h3 id="dt"></h3><input type="hidden" name="decision" id="dd">'
           '<label for="rv">Your name</label><input id="rv" name="reviewer" required><label for="nt">Reason (required to reject)</label><textarea id="nt" name="note" rows="3"></textarea>'
           + ('<label for="pc">Passcode</label><input id="pc" name="passcode" type="password" required>' if os.environ.get("REVIEWER_PASSCODE") else "")
           + '<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:18px"><button type="button" class="btn" onclick="dlg()">Cancel</button><button class="btn p">Confirm</button></div></form></dialog>'
           '<script>function dlg(k){var d=document.getElementById("dlg");if(!k){d.close();return}document.getElementById("dd").value=k;'
           'document.getElementById("dt").textContent=k=="approve"?"Confirm approval":"Confirm rejection";document.getElementById("nt").required=(k=="reject");d.showModal()}</script>')
    body = (f'{note}<div class="two"><div class="card">{cust}</div><div class="card"><h3>Agent summary</h3>{rec}</div></div>{act}{rep}'
            f'<div class="card" style="margin-bottom:16px"><h3>Payments for this ticket: {len(pays)}</h3>{ptab}</div>'
            f'<div class="card"><h3>What happened</h3>{tbl(["Time (UTC)", "Recorded", "Detail"], [[E(t[0][11:19]), E(t[1]), E(t[2])] for t in tl], "Nothing yet.")}</div>{dlg}')
    return shell(tid, f'{REASON.get(s["refund_reason"], s["refund_reason"])} · {s["shopper_id"]}', "Refund tickets", body, st_badge(s))


@view("/ticket/<tid>/decision", methods=["POST"])
def decision(tid):
    s = rt.store.get_state(tid)
    if s is None:
        abort(404)
    if not authorized():
        return "Passcode is incorrect.", 403
    d, who, note = request.form.get("decision"), (request.form.get("reviewer") or "").strip(), (request.form.get("note") or "").strip()
    if d not in ("approve", "reject"):
        return "Decision must be approve or reject.", 400
    if not who:
        return "Reviewer name is required.", 400
    if d == "reject" and not note:
        return "A reason is required to reject.", 400
    if blocked(s):
        return f"Payment blocked: {s.get('pause_reason') or 'payment status unknown'}", 409
    if s["outcome"] != "waiting_for_approval":
        return "Ticket is not awaiting approval.", 409
    rt.store.record_approval(s, "approved" if d == "approve" else "rejected", who, note=note)
    try:
        rt.engine.resume(tid)
    except SimulatedCrash:
        rt.engine.resume(tid)                                 # restart from the saved checkpoint
    return redirect(f"/ticket/{tid}")


@view("/ticket/<tid>/recheck", methods=["POST"])
def recheck_view(tid):
    if rt.store.get_state(tid) is None:
        abort(404)
    if not authorized():
        return "Passcode is incorrect.", 403
    who = (request.form.get("operator") or "").strip()
    if not who:
        return "Operator name is required.", 400
    code, msg = recheck(tid, who)
    return (msg, code) if code != 200 else redirect(f"/ticket/{tid}")


@view("/ticket/<tid>/repeat-check", methods=["POST"])
def repeat_view(tid):
    if rt.store.get_state(tid) is None:
        abort(404)
    code, msg = repeat_check(tid, "button")
    return (msg, code) if code != 200 else redirect(f"/ticket/{tid}#repeat")


@view("/ticket/<tid>/resume", methods=["POST"])
def resume_view(tid):
    s = rt.store.get_state(tid)
    if s is None:
        abort(404)
    if s["outcome"] != "failed":
        return "Ticket is not in a failed state.", 409
    rt.engine.resume(tid)
    return redirect(f"/ticket/{tid}")


@view("/reset", methods=["POST"])
def reset():
    if not authorized():
        return "Passcode is incorrect.", 403
    reset_demo()
    return redirect("/app")


@view("/app/agent")
def agent_page():
    only = (request.args.get("ticket") or "").strip()
    ev = [(e["at"], e["ticket_id"], e["kind"].replace("_", " "), detail_str(e["detail"])) for e in rt.store.events() if e["kind"] != "checkpoint"]
    st = [(r["saved_at"], r["ticket_id"], "step: " + r["node"].replace(":", " "), "")
          for r in q("SELECT ticket_id,node,saved_at FROM checkpoint_log WHERE node!='__init__'")]
    A = sorted([a for a in ev + st if not only or a[1] == only], reverse=True)[:150]
    ids = "".join(f'<option value="{E(s["ticket_id"])}" {"selected" if s["ticket_id"] == only else ""}>{E(s["ticket_id"])}</option>' for s in rt.store.list_states())
    form = f'<form class="tools" method="get"><select name="ticket" aria-label="Ticket"><option value="">All tickets</option>{ids}</select><button class="btn p">Filter</button></form>'
    return shell("AI agent activity", "Recorded workflow steps and events, newest first. Nothing here is staged for display.", "AI agent activity",
                 f'<div class="card">{form}' + tbl(["Time (UTC)", "Ticket", "Recorded", "Detail"], [[E(a[0][:19].replace("T", " ")), E(a[1]), E(a[2]), E(a[3])] for a in A],
                                                   "No activity recorded.") + "</div>")


@view("/app/approvals")
def approvals_page():
    S = [s for s in rt.store.list_states() if s["outcome"] == "waiting_for_approval"]
    wait = tbl(["Ticket", "Proposed", "Recommendation", "Earlier payment check", ""],
               [[idl(s["ticket_id"]), usd(s.get("refund_amount")), E(REC.get(s.get("recommendation"), "")), E(PRIOR.get(s.get("prior_payment_status"), "")),
                 f'<a class="btn p" href="/ticket/{E(s["ticket_id"])}">Review</a>'] for s in S], "No tickets are waiting for approval.")
    hist = tbl(["Ticket", "Decision", "Reviewer", "Amount", "When (UTC)", "Type"],
               [[idl(x["ticket_id"]), badge(x["decision"].title(), "green" if x["decision"] == "approved" else "red"), E(x["reviewer"]), usd(x["refund_amount"]),
                 E(x["decided_at"][:19].replace("T", " ")), "Simulated" if x["simulated"] else "Reviewer"] for x in q("SELECT * FROM approvals ORDER BY rowid DESC")],
               "No decisions recorded yet.")
    return shell("Approvals", "The agent cannot pay until a decision is recorded here.", "Approvals",
                 f'<div class="card" style="margin-bottom:16px"><h3>Awaiting decision</h3>{wait}</div><div class="card"><h3>Decision history</h3>{hist}</div>')


@view("/app/investigations")
def investigations_page():
    S = [s for s in rt.store.list_states() if s["outcome"] in ("paused_for_investigation", "failed")]
    rows = [[idl(s["ticket_id"]), st_badge(s), E(s.get("pause_reason") or s.get("failure_reason") or ""),
             f'<a class="btn" href="/ticket/{E(s["ticket_id"])}">Open</a>'] for s in S]
    return shell("Investigations", "Cases that stopped before a refund.", "Investigations",
                 f'<div class="card">{tbl(["Ticket", "Status", "Why", ""], rows, "No cases need investigation.")}</div>')


@view("/app/payments")
def payments_page():
    P = q("SELECT * FROM provider_payments ORDER BY reference")
    ph = tbl(["Ticket", "Reference", "Amount", "Status", "Source"], [[idl(p["ticket_id"]), E(p["reference"]), usd(p["amount"]), E(p["status"]), E(p["source"])] for p in P],
             "No provider payments recorded.")
    checks = []
    for s in rt.store.list_states():
        lc = last_check(s["ticket_id"])
        if lc:
            e, n, ok = lc
            checks.append([idl(s["ticket_id"]), E(e["detail"]["after"]["ref"]), E(e["detail"]["after"]["count"]), E(n),
                           badge("Unchanged", "green") if ok == n else badge("Changed", "red")])
    ch = tbl(["Ticket", "Payment reference", "Payments", "Retries checked", "Result"], checks, "No repeat-run check has been run yet.")
    return shell("Payments", "Provider records and repeat-run checks.", "Payments",
                 f'<div class="card" style="margin-bottom:16px"><h3>Provider payments</h3>{ph}</div><div class="card"><h3>Repeat-run checks</h3>{ch}</div>')


@view("/app/policies")
def policies_page():
    R = [("Approval before every refund", "Rows marked as not needing approval still wait for a reviewer."),
         ("Approval is bound to the case", "Ticket, order, shopper and exact amount must match, or it is invalidated."),
         ("Refund cap", "Never above the order total, checked again at payment time. Larger requests go to manual review."),
         ("Change of mind", "Needs a person. No return-window rule is defined yet."),
         ("Pay once", "One key per ticket. A refund that already exists is recorded, not repeated. An unproven outcome pauses the ticket."),
         ("Retries", "At most 3 attempts for safe steps, waiting 2 s then 4 s. A payment with an unknown outcome is never retried blindly.")]
    return shell("Refund policies", "The rules enforced in code.", "Refund policies",
                 '<div class="card">' + "".join(f'<div class="chk"><b>{E(a)}</b><small>{E(b)}</small></div>' for a, b in R) + "</div>")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))

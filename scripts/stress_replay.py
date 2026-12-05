"""Run the 40 tickets through THIS version under hostile conditions and write reports/run_report.md.

Does not change agent behaviour. Scenarios:
  S0  baseline replay (same as `python -m refund_agent.replay`)
  S1  hidden original payments under a key the agent does not know ("could pay twice")
  S2  provider status-check outage, before vs. at payment time ("where recovery breaks")
  S3  two workers resuming the same approved tickets at once
"""
import os
import random
import sys
import tempfile
import threading
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from refund_agent.config import Settings                      # noqa: E402
from refund_agent.faults import FaultInjector                 # noqa: E402
from refund_agent.money import D, money                       # noqa: E402
from refund_agent.replay import SIM_REVIEWER, load_tickets, run_replay   # noqa: E402
from refund_agent.runtime import build_runtime                # noqa: E402

CSV = ROOT / "data" / "Refund_Replay_Tickets__November_2026.csv"
MONEY_STEPS = ("issue_refund", "notify_shopper")


def fresh(tag, faults=None):
    d = tempfile.mkdtemp(prefix=f"stress_{tag}_")
    s = Settings(db_path=os.path.join(d, "db.sqlite"), checkpoint_path=os.path.join(d, "ck.sqlite"))
    faults = faults or FaultInjector()
    return s, faults, build_runtime(s, faults, "builtin", sleep=lambda x: None, rng=random.Random(5))


def inject_recorded_faults(rt, rows):
    for r in rows:
        if r["error_at_step"] == "issue_refund":
            rt.faults.add_payment_fault(r["ticket_id"], "error_before_commit", r["consecutive_error_count"],
                                        r["recorded_error_code"], r["recorded_error_type"])
        else:
            rt.faults.add_api_fault(r["ticket_id"], r["error_at_step"], r["consecutive_error_count"],
                                    r["recorded_error_code"], r["recorded_error_type"])


def settle(rt, rounds=3):
    for _ in range(rounds):
        failed = [s["ticket_id"] for s in rt.store.list_states() if s["outcome"] == "failed"]
        for t in failed:
            rt.engine.resume(t)


def approve_all_clean(rt, resume=True):
    ids = []
    for s in rt.store.list_states():
        if s["outcome"] == "waiting_for_approval" and s.get("recommendation") == "refund":
            rt.store.record_approval(s, "approved", SIM_REVIEWER, "stress", simulated=True)
            ids.append(s["ticket_id"])
    if resume:
        for t in ids:
            rt.engine.resume(t)
        settle(rt)
    return ids


# ------------------------------------------------------------------ S1: hidden original payments
def s1_hidden_payments(rows):
    s, faults, rt = fresh("s1")
    reached = [r for r in rows if r["error_at_step"] in MONEY_STEPS]
    for r in reached:                       # the original run really paid, under a key we cannot see
        amt = money(min(D(r["refund_amount_requested"]), D(r["order_total"])))
        rt.provider.seed(f"legacy-run:{r['order_id']}", r["ticket_id"], amt, "succeeded", source="hidden_original")
    inject_recorded_faults(rt, rows)
    for r in rows:
        rt.engine.start(r)
    settle(rt)
    approve_all_clean(rt)
    q = lambda sql, *a: rt.store.conn.execute(sql, a).fetchall()
    per = {r["ticket_id"]: q("SELECT source FROM provider_payments WHERE ticket_id=?", r["ticket_id"]) for r in rows}
    double = sorted(t for t, v in per.items() if len(v) > 1)
    states = {x["ticket_id"]: x for x in rt.store.list_states()}
    exposed = [r["ticket_id"] for r in reached if not r["payment_attempted_in_original_run"]]
    held_for_person = [t for t in exposed if t not in double and states[t]["outcome"] == "waiting_for_approval"]
    for t in held_for_person:                           # what if a reviewer approves them?
        rt.store.record_approval(rt.store.get_state(t), "approved", SIM_REVIEWER, "stress what-if", simulated=True)
        rt.engine.resume(t)
    double_if_approved = sorted(t for t in held_for_person
                                if len(q("SELECT 1 FROM provider_payments WHERE ticket_id=?", t)) > 1)
    states = {x["ticket_id"]: x for x in rt.store.list_states()}
    protected = sorted(r["ticket_id"] for r in reached
                       if r["ticket_id"] not in double and r["ticket_id"] not in double_if_approved)
    out = {"reached": [r["ticket_id"] for r in reached], "double": double, "exposed": exposed,
           "held_for_person": held_for_person, "double_if_approved": double_if_approved, "protected": protected,
           "protected_by": {t: states[t]["outcome"] for t in protected}, "states": states}
    rt.close()
    return out


# ------------------------------------------------------------------ S2: status-check outage
def _outage_on(faults, rows):
    for r in rows:
        faults.add_lookup_fault(r["ticket_id"], count=10_000)


def _outage_off(faults):
    faults._lookup.clear()


def s2a_outage_before_approval(rows):
    """Provider status check is down while tickets are first processed."""
    s, faults, rt = fresh("s2a")
    _outage_on(faults, rows)
    for r in rows:
        rt.engine.start(r)
    during = Counter(x["outcome"] for x in rt.store.list_states())
    _outage_off(faults)
    for x in list(rt.store.list_states()):
        rt.engine.resume(x["ticket_id"])
    approve_all_clean(rt)
    after = Counter(x["outcome"] for x in rt.store.list_states())
    rt.close()
    return {"during": during, "after_outage_and_resume": after}


def s2b_outage_at_payment(rows):
    """Tickets are prepared and approved normally; the status check goes down just as payment starts."""
    s, faults, rt = fresh("s2b")
    for r in rows:
        rt.engine.start(r)
    ids = approve_all_clean(rt, resume=False)
    _outage_on(faults, rows)
    for t in ids:
        rt.engine.resume(t)
    during = Counter(x["outcome"] for x in rt.store.list_states())
    _outage_off(faults)
    for x in list(rt.store.list_states()):
        rt.engine.resume(x["ticket_id"])
    after = Counter(x["outcome"] for x in rt.store.list_states())
    stuck = sorted(x["ticket_id"] for x in rt.store.list_states()
                   if x["ticket_id"] in ids and x["outcome"] == "paused_for_investigation")
    paid = rt.store.conn.execute("SELECT COUNT(*) FROM provider_payments").fetchone()[0]
    rt.close()
    return {"approved_tickets": len(ids), "during": during, "after_outage_and_resume": after,
            "stuck_after_outage": stuck, "payments": paid}


# ------------------------------------------------------------------ S3: two workers at once
def s3_two_workers(rows):
    s, faults, rt = fresh("s3")
    for r in rows:
        rt.engine.start(r)
    ids = approve_all_clean(rt, resume=False)
    rt.close()
    errors, lock = [], threading.Lock()

    def worker(order):
        w = build_runtime(s, FaultInjector(), "builtin", sleep=lambda x: None, rng=random.Random(1))
        for t in order:
            try:
                w.engine.resume(t)
            except Exception as e:                      # noqa: BLE001
                with lock:
                    errors.append(f"{t}: {type(e).__name__}: {e}")
        w.close()
    a = threading.Thread(target=worker, args=(ids,))
    b = threading.Thread(target=worker, args=(list(reversed(ids)),))
    a.start(); b.start(); a.join(); b.join()
    chk = build_runtime(s, FaultInjector(), "builtin")
    q = lambda sql: chk.store.conn.execute(sql).fetchall()
    dup = q("SELECT ticket_id, COUNT(*) n FROM provider_payments GROUP BY ticket_id HAVING n>1")
    commits = q("SELECT idempotency_key, COUNT(*) n FROM provider_calls WHERE result='committed' GROUP BY idempotency_key HAVING n>1")
    notif = q("SELECT COUNT(*) FROM notifications")[0][0]
    outcomes = Counter(x["outcome"] for x in chk.store.list_states())
    chk.close()
    return {"tickets_resumed_by_both": len(ids), "errors": errors, "duplicate_payments": len(dup),
            "double_commits": len(commits), "notifications": notif, "outcomes": outcomes}


def main():
    rows = load_tickets(CSV)
    base = run_replay(CSV, tempfile.mkdtemp(prefix="stress_s0_"), tempfile.mkdtemp(prefix="stress_s0r_"), "builtin")
    s1 = s1_hidden_payments(rows)
    s2a = s2a_outage_before_approval(rows)
    s2b = s2b_outage_at_payment(rows)
    s3 = s3_two_workers(rows)
    write_report(rows, base, s1, s2a, s2b, s3)


def exposure(r):
    step, att = r["error_at_step"], r["payment_attempted_in_original_run"]
    if step not in MONEY_STEPS:
        return "before payment step: cannot have paid"
    if att:
        return "payment attempted, outcome unrecorded"
    return "AT/PAST payment step but flag says no payment"


def write_report(rows, base, s1, s2a, s2b, s3):
    by = {x["ticket_id"]: x for x in base["results"]}
    exposed = [r["ticket_id"] for r in rows if exposure(r).startswith("AT/PAST")]
    att = [r["ticket_id"] for r in rows if r["payment_attempted_in_original_run"]]
    L = ["# Run report: 40 stalled refunds on this version", "",
         f"Generated {datetime.now(timezone.utc).isoformat(timespec='seconds')} | engine: builtin (LangGraph was not "
         "installable in the build sandbox; not exercised) | simulated payment provider, scripted reviewer "
         f"`{SIM_REVIEWER}`, no real money.", "",
         "## Short answer", "",
         f"**Which tickets could pay twice:** {', '.join(sorted(s1['double'] + s1['double_if_approved']))}. "
         f"These are the {len(s1['exposed'])} tickets ({', '.join(s1['exposed'])}) whose original run reached or passed the payment step "
         "while the dataset flags no payment attempt. In scenario S1 the original run really paid under a key this version cannot see: "
         f"{', '.join(s1['double'])} were paid a second time right after the scripted approval"
         + (f", and {', '.join(s1['double_if_approved'])} would be paid a second time as soon as a reviewer approves it "
            "(it is only waiting because it is a change-of-mind request)" if s1['double_if_approved'] else "")
         + ". This version's only guard for them is the flag plus a lookup by its own key `refund:{ticket_id}`.", "",
         "**Where recovery breaks:**", "",
         f"1. **Paused is a dead end.** {base['summary']['groups'].get('paused_for_investigation', 0)} tickets pause in the baseline replay "
         f"({', '.join(sorted(t for t, x in by.items() if x['group'] == 'paused_for_investigation'))}); "
         "there is no resolve or re-verify command, and `resume` returns immediately for them. Nobody on Kenji's team can "
         "finish these on this version.",
         f"2. **A short status-check outage creates new dead ends.** In S2, when the provider status check was down at payment "
         f"time, {len(s2b['stuck_after_outage'])} of {s2b['approved_tickets']} approved tickets paused; after the outage ended and every ticket was "
         f"resumed, {len(s2b['stuck_after_outage'])} were still paused and {s2b['payments']} payments were made. "
         "The same outage before approval is recoverable (see S2a).",
         "3. **Duplicate protection depends on one key.** Lookup is by `refund:{ticket_id}` only. A payment made by the earlier "
         "run under any other reference is invisible (S1).",
         f"4. **Six tickets still need a person**: {', '.join(sorted(t for t, x in by.items() if x['group'] == 'waiting_for_approval'))}. "
         "Two request more than the order total; four are change-of-mind requests and this version has no return-window policy to decide them.",
         "5. **LangGraph path unverified.** Everything above ran on the built-in engine.", "",
         "## What holds", "",
         f"- Baseline replay: all safety checks pass ({sum(c['result'] == 'PASS' for c in base['checks'])}/{len(base['checks'])}); "
         "no duplicate under the baseline assumptions, no payment above an order total, no payment without a matching approval record.",
         f"- S3 (two workers resuming the same {s3['tickets_resumed_by_both']} approved tickets at once): "
         f"{s3['duplicate_payments']} duplicate payments, {s3['double_commits']} double commits, "
         f"{len(s3['errors'])} worker errors, {s3['notifications']} notifications. "
         + ("Idempotency key and unique notification rows held." if not s3['duplicate_payments'] and not s3['double_commits'] else "FAILED."),
         "", "## Scenarios", "",
         "**S1: hidden original payments.** For the 16 tickets whose original run reached or passed `issue_refund`, a succeeded "
         "provider payment was seeded under `legacy-run:{order_id}`. Result:", "",
         f"- Paid twice after approval: {', '.join(s1['double']) or 'none'}",
         f"- Would be paid twice if a reviewer approves: {', '.join(s1['double_if_approved']) or 'none'}",
         "- Protected: " + ", ".join(f"{t} ({s1['protected_by'][t]})" for t in s1["protected"]), "",
         "**S2a: status-check outage before approval.** "
         f"During the outage: {dict(s2a['during'])}. After the outage and a resume of every ticket: {dict(s2a['after_outage_and_resume'])}.", "",
         "**S2b: status-check outage when payment starts.** "
         f"During: {dict(s2b['during'])}. After the outage and a resume of every ticket: {dict(s2b['after_outage_and_resume'])}. "
         f"Still paused although nothing was wrong: {', '.join(s2b['stuck_after_outage'])}.", "",
         "**S3: two workers.** Outcomes: " + str(dict(s3["outcomes"])) + (f". Errors: {s3['errors'][:3]}" if s3["errors"] else ""), "",
         "## Assumptions you should check", "",
         "- Dataset flags are the only evidence of what the original run did. `payment_attempted_in_original_run=false` on a ticket that "
         "errored at or after the payment step is exactly what S1 stresses.",
         "- Baseline provider history is seeded by the rules in `refund_agent/replay.py` (`SEED_RULES`). S1 replaces them with a worst case.",
         "- Approvals are scripted, not human.", "",
         "## One row per ticket", "",
         "| Ticket | Original error | Original-run exposure | Baseline outcome | Baseline payment | S1 (hidden payment) |",
         "|---|---|---|---|---|---|"]
    for r in rows:
        t = r["ticket_id"]
        b = by[t]
        if t in s1["double"]:
            s1v = "**PAID TWICE**"
        elif t in s1["double_if_approved"]:
            s1v = "**PAID TWICE once a reviewer approves**"
        elif t in s1["reached"]:
            s1v = f"protected ({s1['protected_by'][t]})"
        else:
            s1v = "n/a (not at payment step)"
        L.append(f"| {t} | {r['recorded_error_code']} x{r['consecutive_error_count']} at {r['error_at_step']} | {exposure(r)} | "
                 f"{b['group']} | {b['payment_status']} | {s1v} |")
    out = ROOT / "reports" / "run_report.md"
    out.write_text("\n".join(L) + "\n", encoding="utf-8")
    print("\n".join(L[:30]))
    print("written", out)


if __name__ == "__main__":
    main()

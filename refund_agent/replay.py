"""Replay the 40-ticket dataset through the agent and write a report.

    python -m refund_agent.replay

What is real and what is simulated (also stated in the report):
  * The payment provider is simulated; no real money moves.
  * The dataset has no approval records, so approvals in the replay come from a scripted
    "simulated reviewer". Real human approval is exercised via the reviewer UI/CLI.
  * The dataset says whether a payment was *attempted* but not how it ended, so provider
    history is seeded by documented assumptions (see SEED_RULES).
  * Recorded 500/529 errors are re-injected at the recorded step, `consecutive_error_count` times.
  * A crash drill (synthetic, not in the dataset) kills the process at two risky moments and
    restarts it, to prove checkpoint recovery at scale.
"""
import argparse
import csv
import json
import os
import random
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings
from .errors import SimulatedCrash
from .faults import FaultInjector
from .money import D, money
from .runtime import build_runtime

SIM_REVIEWER = "replay-simulated-reviewer"
SEED_RULES = [
    "attempted payment + error at notify_shopper -> provider already holds a SUCCEEDED refund "
    "(notification comes after payment, so the payment must have finished)",
    "attempted payment + crash_after_approval -> provider holds a PROCESSING refund (outcome not final)",
    "attempted payment, anything else -> provider has NO record, which cannot prove that no money moved",
]


def load_tickets(path):
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            for b in ("crash_after_approval", "payment_attempted_in_original_run", "needs_human_approval"):
                r[b] = str(r[b]).strip().lower() == "true"
            r["recorded_error_code"] = int(r["recorded_error_code"])
            r["consecutive_error_count"] = int(r["consecutive_error_count"])
            rows.append(r)
    return rows


def seed_and_inject(rt, rows):
    for r in rows:
        tid, step = r["ticket_id"], r["error_at_step"]
        if r["payment_attempted_in_original_run"]:
            key, amt = f"refund:{tid}", money(min(D(r["refund_amount_requested"]), D(r["order_total"])))
            if step == "notify_shopper":
                rt.provider.seed(key, tid, amt, "succeeded", source="seed:original_run")
            elif r["crash_after_approval"]:
                rt.provider.seed(key, tid, amt, "processing", source="seed:original_run")
        if step == "issue_refund":
            rt.faults.add_payment_fault(tid, "error_before_commit", r["consecutive_error_count"],
                                        r["recorded_error_code"], r["recorded_error_type"])
        else:
            rt.faults.add_api_fault(tid, step, r["consecutive_error_count"],
                                    r["recorded_error_code"], r["recorded_error_type"])


def _group(s):
    if s["outcome"] == "completed":
        return "completed"
    return s["outcome"]


def _detail(s):
    if s["outcome"] == "completed":
        if s.get("payment_status") not in ("succeeded", "already_paid"):
            return "rejected (no payment)"
        note = s.get("payment_note") or ""
        if note.startswith("recovered"):
            return "refunded (recovered after crash)"
        if note.startswith("response was lost"):
            return "refunded (found via status check)"
        if note.startswith("refund already existed"):
            return "refunded (paid before this run)"
        return "refunded"
    if s["outcome"] == "failed":
        return f"failed at {s.get('failed_node')}"
    if s["outcome"] == "paused_for_investigation":
        return s.get("pause_reason") or ""
    return s.get("approval_note") or "awaiting reviewer decision"


def run_replay(csv_path, workdir, report_dir, engine_name=None, crash_drill=True, seed=1234):
    os.makedirs(workdir, exist_ok=True)
    os.makedirs(report_dir, exist_ok=True)
    for name in ("replay.sqlite", "replay.sqlite-wal", "replay.sqlite-shm", "replay_checkpoints.sqlite"):
        p = Path(workdir) / name
        if p.exists():
            p.unlink()
    settings = Settings(db_path=str(Path(workdir) / "replay.sqlite"),
                        checkpoint_path=str(Path(workdir) / "replay_checkpoints.sqlite"))
    rows = load_tickets(csv_path)
    by_id = {r["ticket_id"]: r for r in rows}
    faults, waits = FaultInjector(), []
    rt = build_runtime(settings, faults, engine_name, sleep=waits.append, rng=random.Random(seed))
    engine_used = rt.engine.name
    seed_and_inject(rt, rows)

    def restart():
        nonlocal rt
        rt.close()
        rt = build_runtime(settings, faults, engine_name, sleep=waits.append, rng=random.Random(seed + 1))

    def settle(rounds=3):
        for _ in range(rounds):
            failed = [s["ticket_id"] for s in rt.store.list_states() if s["outcome"] == "failed"]
            if not failed:
                return
            for tid in failed:
                rt.engine.resume(tid)

    # Pass 1: every ticket runs until it completes, waits for approval, pauses, or fails.
    for r in rows:
        rt.engine.start(r)
    first_pass = {s["ticket_id"]: s["outcome"] for s in rt.store.list_states()}
    settle()

    # Simulated reviewer + crash drill.
    waiting = sorted(s["ticket_id"] for s in rt.store.list_states()
                     if s["outcome"] == "waiting_for_approval" and s.get("recommendation") == "refund")
    drills, crashed, clean_i = {}, [], 0
    for tid in waiting:
        st = rt.store.get_state(tid)
        if crash_drill and st.get("prior_payment_status") == "none":
            if clean_i % 5 == 0:
                faults.add_crash_before(tid, "issue_refund"); drills[tid] = "crash right after approval"
            elif clean_i % 5 == 2:
                faults.add_payment_fault(tid, "crash_during", 1); drills[tid] = "crash during payment"
            clean_i += 1
        rt.store.record_approval(st, "approved", SIM_REVIEWER, note="scripted replay approval", simulated=True)
        try:
            rt.engine.resume(tid)
        except SimulatedCrash:
            crashed.append(tid)
    if crashed:
        restart()                                         # the "process" died: rebuild everything from disk
        for tid in crashed:
            rt.engine.resume(tid)
    settle()

    # Collect results.
    states = {s["ticket_id"]: s for s in rt.store.list_states()}
    retries = Counter(e["ticket_id"] for e in rt.store.events(kind="retry"))
    results = []
    for r in rows:
        s = states[r["ticket_id"]]
        results.append({
            "ticket_id": s["ticket_id"], "group": _group(s), "detail": _detail(s),
            "category": s.get("ticket_category"), "order_total": s["order_total"],
            "requested": s["refund_amount_requested"], "refund_amount": s.get("refund_amount"),
            "recommendation": s.get("recommendation"), "flags": ";".join(s.get("flags") or []),
            "approval": (f"{s.get('approval_status')} by {s.get('approved_by')}" if s.get("approved_by")
                         else (s.get("approval_status") or "none")),
            "payment_status": s.get("payment_status") or "none", "payment_ref": s.get("payment_ref") or "",
            "notification": s.get("notification_status") or "none",
            "previous_attempts": s.get("previous_payment_attempts", 0),
            "retries": retries.get(s["ticket_id"], 0), "first_pass": first_pass[s["ticket_id"]],
            "drill": drills.get(s["ticket_id"], ""),
            "original_error": f"{r['recorded_error_code']} x{r['consecutive_error_count']} at {r['error_at_step']}",
            "note": s.get("payment_note") or "",
        })
    checks = verify_invariants(rt, states, drills, crashed)
    summary = {"engine": engine_used, "tickets": len(rows), "groups": Counter(x["group"] for x in results),
               "completed_detail": Counter(x["detail"] for x in results if x["group"] == "completed"),
               "retry_waits": len(waits), "simulated_wait_seconds": round(sum(waits), 1),
               "crash_drills": len(drills), "crashed_and_resumed": len(crashed)}
    write_reports(report_dir, results, checks, summary, drills)
    rt.close()
    return {"results": results, "checks": checks, "summary": summary}


def verify_invariants(rt, states, drills, crashed):
    c = rt.store.conn
    q = lambda sql, *a: c.execute(sql, a).fetchall()
    checks = []

    def add(name, ok, detail=""):
        checks.append({"check": name, "result": "PASS" if ok else "FAIL", "detail": detail})

    dup_tickets = q("SELECT ticket_id, COUNT(*) n FROM provider_payments GROUP BY ticket_id HAVING n>1")
    dup_commits = q("SELECT idempotency_key, COUNT(*) n FROM provider_calls WHERE result='committed' "
                    "GROUP BY idempotency_key HAVING n>1")
    add("No duplicate refunds (one provider payment per ticket, one commit per idempotency key)",
        not dup_tickets and not dup_commits, f"{len(dup_tickets)} duplicated tickets, {len(dup_commits)} duplicated keys")
    unapproved = q("SELECT c.ticket_id FROM provider_calls c WHERE c.result='committed' AND NOT EXISTS "
                   "(SELECT 1 FROM approvals a WHERE a.ticket_id=c.ticket_id AND a.decision='approved' "
                   "AND a.refund_amount=c.amount AND a.decided_at<=c.at)")
    n_paid = q("SELECT COUNT(*) FROM provider_calls WHERE result='committed'")[0][0]
    add("No payment without a matching human approval", not unapproved,
        f"{n_paid} new payments issued by the agent, {len(unapproved)} without a matching approval")
    seeded_new = q("SELECT COUNT(*) FROM provider_payments WHERE source='agent'")[0][0]
    add("Every agent payment is recorded in the provider and the ledger", seeded_new == n_paid
        and all(q("SELECT 1 FROM ledger l JOIN provider_payments p ON p.idempotency_key=l.idempotency_key "
                  "AND p.reference=l.payment_ref WHERE l.ticket_id=?", t) for (t,) in
                q("SELECT ticket_id FROM provider_payments WHERE source='agent'")),
        f"{seeded_new} provider rows vs {n_paid} commits")
    over = [t for (t, a) in q("SELECT ticket_id, amount FROM provider_payments WHERE source='agent'")
            if D(a) > D(states[t]["order_total"])]
    add("No payment above its order total", not over, f"{len(over)} violations")
    paused_paid = [t for t, s in states.items() if s["outcome"] == "paused_for_investigation"
                   and q("SELECT 1 FROM provider_calls WHERE ticket_id=? AND result='committed'", t)]
    add("Tickets paused for investigation received no new payment", not paused_paid, f"{len(paused_paid)} violations")
    stuck = [t for t, s in states.items() if s["outcome"] == "in_progress"]
    add("Every ticket ended in a defined state", not stuck, f"{len(stuck)} still in_progress")
    bad = [t for t in drills if states[t]["outcome"] != "completed"
           or q("SELECT COUNT(*) FROM provider_payments WHERE ticket_id=?", t)[0][0] != 1]
    add("Crash recovery: every drilled ticket resumed to completion with exactly one payment", not bad,
        f"{len(drills)} drills ({len(crashed)} process crashes), {len(bad)} not recovered")
    sim = q("SELECT COUNT(*) FROM approvals WHERE simulated=1")[0][0]
    real = q("SELECT COUNT(*) FROM approvals WHERE simulated=0")[0][0]
    add("Approval source recorded", True, f"{sim} simulated-reviewer approvals, {real} real-reviewer approvals")
    return checks


def write_reports(report_dir, results, checks, summary, drills):
    d = Path(report_dir)
    cols = list(results[0].keys())
    with open(d / "replay_results.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(results)
    g = summary["groups"]
    L = ["# Refund replay report", "",
         f"Generated {datetime.now(timezone.utc).isoformat(timespec='seconds')} | engine: **{summary['engine']}** | "
         f"tickets: {summary['tickets']}", "",
         "> Simulated payment provider, no real money. Approvals in this replay come from a scripted "
         f"reviewer (`{SIM_REVIEWER}`), because the dataset contains no approval records.", "",
         "## Outcomes", "", "| Group | Tickets |", "|---|---|"]
    for k, label in [("completed", "Completed"), ("waiting_for_approval", "Waiting for approval"),
                     ("paused_for_investigation", "Paused for investigation"), ("failed", "Failed")]:
        L.append(f"| {label} | {g.get(k, 0)} |")
    for k, v in sorted(summary["completed_detail"].items()):
        L.append(f"| &nbsp;&nbsp;of which completed as: {k} | {v} |")
    fp = Counter(x["first_pass"] for x in results)
    L += ["", f"First pass (before any resume): {dict(fp)}. Failed tickets are resumed afterwards, so the final "
              "'Failed' count only shows tickets that could not be recovered.", ""]
    L += ["", f"Retry waits taken: {summary['retry_waits']} (simulated {summary['simulated_wait_seconds']}s, "
              f"not actually slept). Crash drills: {summary['crash_drills']}; process crashes resumed: "
              f"{summary['crashed_and_resumed']}.", "", "## Safety checks (computed from the database)", "",
          "| Check | Result | Detail |", "|---|---|---|"]
    L += [f"| {c['check']} | {c['result']} | {c['detail']} |" for c in checks]
    L += ["", "## Replay assumptions", ""] + [f"- {r}" for r in SEED_RULES]
    L += ["- Recorded 500/529 errors are re-injected at the recorded step, `consecutive_error_count` times; "
          "three failed attempts mark the ticket failed, and failed tickets are resumed (up to 3 rounds).",
          "- Crash drills are synthetic (not in the dataset): every 5th clean approved ticket crashes right after "
          "approval, and every 5th (offset 2) crashes during payment.", "",
          "## One outcome per ticket", "",
          "| Ticket | Outcome | First pass | Detail | Refund | Approval | Payment | Prev. attempts | Retries | Original error | Drill |",
          "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in results:
        pay = r["payment_status"] + (f" ({r['payment_ref']})" if r["payment_ref"] else "")
        L.append(f"| {r['ticket_id']} | {r['group']} | {r['first_pass']} | {r['detail']} | ${r['refund_amount'] or '-'} | "
                 f"{r['approval']} | {pay} | {r['previous_attempts']} | {r['retries']} | "
                 f"{r['original_error']} | {r['drill']} |")
    (d / "replay_report.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    (d / "replay_summary.json").write_text(json.dumps(
        {"summary": {**summary, "groups": dict(g), "completed_detail": dict(summary["completed_detail"])},
         "checks": checks}, indent=2), encoding="utf-8")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Replay the 40 refund tickets and write reports/replay_report.md")
    ap.add_argument("--csv", default="data/Refund_Replay_Tickets__November_2026.csv")
    ap.add_argument("--workdir", default="data/replay")
    ap.add_argument("--report-dir", default="reports")
    ap.add_argument("--engine", choices=["auto", "langgraph", "builtin"], default="auto")
    ap.add_argument("--no-crash-drill", action="store_true")
    a = ap.parse_args(argv)
    out = run_replay(a.csv, a.workdir, a.report_dir, a.engine, crash_drill=not a.no_crash_drill)
    s = out["summary"]
    print(f"engine={s['engine']} tickets={s['tickets']} groups={dict(s['groups'])}")
    for c in out["checks"]:
        print(f"[{c['result']}] {c['check']} -- {c['detail']}")
    print(f"report: {Path(a.report_dir) / 'replay_report.md'}")
    return 0 if all(c["result"] == "PASS" for c in out["checks"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())

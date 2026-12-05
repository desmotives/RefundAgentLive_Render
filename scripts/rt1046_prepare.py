"""Prepare RT-1046 up to the approval gate ONLY. Never approves, never pays."""
import json, random, sys
sys.path.insert(0, ".")
from refund_agent.config import Settings
from refund_agent.errors import SimulatedCrash
from refund_agent.faults import FaultInjector
from refund_agent.replay import load_tickets
from refund_agent.runtime import build_runtime

CSV = "data/Live-check_refund_tickets__27-30_November_2026.csv"
S = Settings(db_path="data/live/refund_agent.sqlite", checkpoint_path="data/live/ck.sqlite")
row = next(r for r in load_tickets(CSV) if r["ticket_id"] == "RT-1046")
faults, waits = FaultInjector(), []
# recorded original error (500 x1 at approval_gate) + a crash right before the gate (synthetic)
faults.add_api_fault("RT-1046", row["error_at_step"], row["consecutive_error_count"], row["recorded_error_code"], row["recorded_error_type"])
faults.add_crash_before("RT-1046", "approval_gate")

def rt_new(): return build_runtime(S, faults, "builtin", sleep=waits.append, rng=random.Random(3))
def snap(rt, label):
    cp = rt.store.load_checkpoint("RT-1046")
    c = rt.store.conn
    print(f"[{label}] checkpoint next_node={cp['next_node']} status={cp['status']} outcome={cp['state'].get('outcome')} "
          f"| payments={c.execute('SELECT COUNT(*) FROM provider_payments').fetchone()[0]} "
          f"approvals={c.execute('SELECT COUNT(*) FROM approvals').fetchone()[0]} ledger={c.execute('SELECT COUNT(*) FROM ledger').fetchone()[0]}")

rt = rt_new()
try:
    rt.engine.start(row)
except SimulatedCrash as e:
    print("process crashed:", e)
snap(rt, "after crash")
rt.close()
rt = rt_new()                                  # new process objects over the same files
snap(rt, "after restart, before resume")
st = rt.engine.resume("RT-1046")
snap(rt, "after resume")
print("retry waits (s):", [round(w, 2) for w in waits])
print("checkpoint log:", [r["node"] for r in rt.store.conn.execute("SELECT node FROM checkpoint_log WHERE ticket_id='RT-1046' ORDER BY id")])
print("events:", [(e["kind"], e["detail"]) for e in rt.store.events("RT-1046")])
s = rt.store.get_state("RT-1046")
print({k: s.get(k) for k in ("outcome","approval_status","approval_note","refund_amount","recommendation","prior_payment_status","payment_status","flags","order_total")})
rt.close()

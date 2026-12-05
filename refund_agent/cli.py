"""Command-line entry point.

  python -m refund_agent.cli run                 # start every ticket in the CSV (stops at approval)
  python -m refund_agent.cli list
  python -m refund_agent.cli approve RT-1001 --reviewer alice
  python -m refund_agent.cli reject  RT-1001 --reviewer alice
  python -m refund_agent.cli resume --all        # continue every unfinished ticket after a restart
  python -m refund_agent.cli serve               # reviewer web UI
"""
import argparse

from .config import Settings
from .replay import load_tickets
from .runtime import build_runtime


def main(argv=None):
    ap = argparse.ArgumentParser(prog="refund_agent")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run"); r.add_argument("--csv", default="data/Refund_Replay_Tickets__November_2026.csv")
    sub.add_parser("list"); sub.add_parser("serve")
    for name in ("approve", "reject"):
        p = sub.add_parser(name); p.add_argument("ticket_id"); p.add_argument("--reviewer", required=True)
        p.add_argument("--note", default="")
    rs = sub.add_parser("resume"); rs.add_argument("ticket_id", nargs="?"); rs.add_argument("--all", action="store_true")
    a = ap.parse_args(argv)

    settings = Settings.from_env()
    rt = build_runtime(settings)
    print(f"[engine: {rt.engine.name}] db: {settings.db_path}")
    if a.cmd == "run":
        for row in load_tickets(a.csv):
            s = rt.engine.start(row)
            print(f"{s['ticket_id']}: {s['outcome']}")
    elif a.cmd == "list":
        for s in rt.store.list_states():
            print(f"{s['ticket_id']}  {s['outcome']:<26} approval={s.get('approval_status')} payment={s.get('payment_status')}")
    elif a.cmd in ("approve", "reject"):
        state = rt.store.get_state(a.ticket_id)
        if state is None or state["outcome"] != "waiting_for_approval":
            raise SystemExit("ticket is not awaiting approval")
        if state.get("prior_payment_status") == "unknown":
            raise SystemExit("payment blocked: previous payment status is unknown")
        rt.store.record_approval(state, "approved" if a.cmd == "approve" else "rejected", a.reviewer, a.note)
        print(rt.engine.resume(a.ticket_id)["outcome"])
    elif a.cmd == "resume":
        ids = [s["ticket_id"] for s in rt.store.list_states() if s["outcome"] in ("failed", "in_progress")] \
            if a.all else [a.ticket_id]
        for tid in ids:
            print(tid, rt.engine.resume(tid)["outcome"])
    elif a.cmd == "serve":
        from .reviewer_app import create_app
        create_app(rt).run(host=settings.reviewer_host, port=settings.reviewer_port, threaded=False)
    rt.close()


if __name__ == "__main__":
    main()

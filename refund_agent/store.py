"""SQLite persistence: checkpoints, approvals, payment ledger, audit events, ticket index.

Autocommit mode: every statement is durable as soon as it returns, so a crash never
leaves a half-open transaction. Multi-statement writes use explicit BEGIN/COMMIT.
"""
import json
import sqlite3
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS checkpoints(
  ticket_id TEXT PRIMARY KEY, state_json TEXT NOT NULL, next_node TEXT NOT NULL,
  status TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS checkpoint_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id TEXT, node TEXT, state_json TEXT, saved_at TEXT);
CREATE TABLE IF NOT EXISTS ticket_index(
  ticket_id TEXT PRIMARY KEY, state_json TEXT NOT NULL, outcome TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS approvals(
  approval_ref TEXT PRIMARY KEY, ticket_id TEXT, order_id TEXT, shopper_id TEXT,
  refund_amount TEXT, decision TEXT, reviewer TEXT, decided_at TEXT, note TEXT,
  simulated INTEGER DEFAULT 0, superseded INTEGER DEFAULT 0, superseded_reason TEXT);
CREATE TABLE IF NOT EXISTS ledger(
  idempotency_key TEXT PRIMARY KEY, ticket_id TEXT, amount TEXT, status TEXT,
  payment_ref TEXT, approval_ref TEXT, attempts INTEGER DEFAULT 0,
  created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id TEXT, kind TEXT, detail TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS notifications(
  ticket_id TEXT, kind TEXT, message TEXT, at TEXT, PRIMARY KEY(ticket_id, kind));
CREATE TABLE IF NOT EXISTS provider_payments(
  idempotency_key TEXT PRIMARY KEY, ticket_id TEXT, amount TEXT, status TEXT,
  reference TEXT, source TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS provider_calls(
  id INTEGER PRIMARY KEY AUTOINCREMENT, idempotency_key TEXT, ticket_id TEXT,
  amount TEXT, result TEXT, at TEXT);
"""


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def idempotency_key(ticket_id: str) -> str:
    """Stable key. Derived only from the ticket id, so a resume can never mint a new one."""
    return f"refund:{ticket_id}"


class Store:
    def __init__(self, path):
        self.path = path
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)

    def close(self):
        self.conn.close()

    # ---------- audit log ----------
    def log(self, ticket_id, kind, detail=None):
        self.conn.execute("INSERT INTO events(ticket_id,kind,detail,at) VALUES(?,?,?,?)",
                          (ticket_id, kind, json.dumps(detail or {}, default=str), now_iso()))

    def events(self, ticket_id=None, kind=None):
        q, args = "SELECT * FROM events WHERE 1=1", []
        if ticket_id:
            q += " AND ticket_id=?"; args.append(ticket_id)
        if kind:
            q += " AND kind=?"; args.append(kind)
        return [dict(r, detail=json.loads(r["detail"])) for r in self.conn.execute(q + " ORDER BY id", args)]

    # ---------- checkpoints (built-in engine) ----------
    def save_checkpoint(self, ticket_id, state, next_node, status, node):
        blob, ts = json.dumps(state, default=str), now_iso()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "INSERT OR REPLACE INTO checkpoints VALUES(?,?,?,?,?)",
                (ticket_id, blob, next_node, status, ts))
            self.conn.execute(
                "INSERT INTO checkpoint_log(ticket_id,node,state_json,saved_at) VALUES(?,?,?,?)",
                (ticket_id, node, blob, ts))
            self.conn.execute(
                "INSERT OR REPLACE INTO ticket_index VALUES(?,?,?,?)",
                (ticket_id, blob, state.get("outcome"), ts))
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def load_checkpoint(self, ticket_id):
        r = self.conn.execute("SELECT * FROM checkpoints WHERE ticket_id=?", (ticket_id,)).fetchone()
        if not r:
            return None
        return {"state": json.loads(r["state_json"]), "next_node": r["next_node"], "status": r["status"]}

    # ---------- ticket index (what the reviewer UI and report read) ----------
    def index_state(self, state):
        self.conn.execute("INSERT OR REPLACE INTO ticket_index VALUES(?,?,?,?)",
                          (state["ticket_id"], json.dumps(state, default=str), state.get("outcome"), now_iso()))

    def patch_index(self, ticket_id, updates):
        cur = self.get_state(ticket_id)
        if cur is None:
            return
        cur.update(updates)
        self.index_state(cur)

    def get_state(self, ticket_id):
        r = self.conn.execute("SELECT state_json FROM ticket_index WHERE ticket_id=?", (ticket_id,)).fetchone()
        return json.loads(r["state_json"]) if r else None

    def list_states(self):
        return [json.loads(r["state_json"]) for r in
                self.conn.execute("SELECT state_json FROM ticket_index ORDER BY ticket_id")]

    # ---------- approvals ----------
    def record_approval(self, state, decision, reviewer, note="", simulated=False):
        """Bind a reviewer decision to the ticket/order/shopper/amount as they are right now."""
        if decision not in ("approved", "rejected"):
            raise ValueError("decision must be 'approved' or 'rejected'")
        if not reviewer or not str(reviewer).strip():
            raise ValueError("reviewer identity is required")
        if not state.get("refund_amount"):
            raise ValueError("ticket has no proposed refund amount yet")
        tid = state["ticket_id"]
        n = self.conn.execute("SELECT COUNT(*) FROM approvals WHERE ticket_id=?", (tid,)).fetchone()[0] + 1
        ref = f"APR-{tid}-{n}"
        self.conn.execute(
            "UPDATE approvals SET superseded=1, superseded_reason='replaced by newer decision' "
            "WHERE ticket_id=? AND superseded=0", (tid,))
        self.conn.execute(
            "INSERT INTO approvals(approval_ref,ticket_id,order_id,shopper_id,refund_amount,decision,"
            "reviewer,decided_at,note,simulated) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (ref, tid, state["order_id"], state["shopper_id"], state["refund_amount"], decision,
             str(reviewer).strip(), now_iso(), note, 1 if simulated else 0))
        self.log(tid, "approval_recorded", {"ref": ref, "decision": decision, "reviewer": reviewer,
                                            "simulated": simulated})
        return self.active_approval(tid)

    def active_approval(self, ticket_id):
        r = self.conn.execute(
            "SELECT * FROM approvals WHERE ticket_id=? AND superseded=0 ORDER BY rowid DESC LIMIT 1",
            (ticket_id,)).fetchone()
        return dict(r) if r else None

    def supersede_approval(self, ref, reason):
        self.conn.execute("UPDATE approvals SET superseded=1, superseded_reason=? WHERE approval_ref=?",
                          (reason, ref))

    # ---------- payment ledger (our own record, written BEFORE calling the provider) ----------
    def ledger_get(self, key):
        r = self.conn.execute("SELECT * FROM ledger WHERE idempotency_key=?", (key,)).fetchone()
        return dict(r) if r else None

    def ledger_intent(self, key, ticket_id, amount, approval_ref):
        ts = now_iso()
        self.conn.execute(
            "INSERT OR IGNORE INTO ledger(idempotency_key,ticket_id,amount,status,approval_ref,attempts,"
            "created_at,updated_at) VALUES(?,?,?,?,?,0,?,?)",
            (key, ticket_id, amount, "submitted", approval_ref, ts, ts))

    def ledger_bump_attempt(self, key):
        self.conn.execute("UPDATE ledger SET attempts=attempts+1, updated_at=? WHERE idempotency_key=?",
                          (now_iso(), key))

    def ledger_confirm(self, key, payment_ref, status="succeeded"):
        self.conn.execute("UPDATE ledger SET status=?, payment_ref=?, updated_at=? WHERE idempotency_key=?",
                          (status, payment_ref, now_iso(), key))

    # ---------- notifications (unique per ticket+kind, so never duplicated) ----------
    def record_notification(self, ticket_id, kind, message):
        cur = self.conn.execute("INSERT OR IGNORE INTO notifications VALUES(?,?,?,?)",
                                (ticket_id, kind, message, now_iso()))
        return cur.rowcount == 1

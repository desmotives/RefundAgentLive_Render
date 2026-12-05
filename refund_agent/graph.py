"""LangGraph wiring: the six nodes, conditional routing, SQLite checkpointing, human interrupt.

Requires:  pip install langgraph langgraph-checkpoint-sqlite
The thread_id is the ticket_id, so a ticket always resumes its own checkpoint.
"""
import sqlite3
from typing import Any, List, Optional, TypedDict

from .errors import NodeFailed
from .nodes import END as _END, NODE_FUNCS, NODE_ORDER, initial_state, route


class TicketState(TypedDict, total=False):
    ticket_id: str
    order_id: str
    shopper_id: str
    order_total: str
    refund_amount_requested: str
    refund_reason: str
    ticket_message: str
    payment_attempted_in_original_run: bool
    ticket_category: Optional[str]
    order_status: Optional[str]
    refund_amount: Optional[str]
    approval_status: Optional[str]
    payment_status: Optional[str]
    notification_status: Optional[str]
    outcome: str
    flags: List[str]
    recommendation: Optional[str]
    prior_payment_status: Optional[str]
    prior_payment_ref: Optional[str]
    previous_payment_attempts: int
    approval_ref: Optional[str]
    approved_by: Optional[str]
    approved_at: Optional[str]
    approval_note: Optional[str]
    payment_ref: Optional[str]
    payment_amount: Optional[str]
    payment_note: Optional[str]
    pause_reason: Optional[str]
    failed_node: Optional[str]
    failure_reason: Optional[str]


def build_graph(deps):
    """Return an uncompiled StateGraph wired to the shared node functions."""
    from langgraph.graph import END, START, StateGraph

    def bind(name):
        fn = NODE_FUNCS[name]

        def node(state: TicketState) -> dict:
            deps.faults.crash_point(state["ticket_id"], name)      # test hook: simulated process death
            return fn(dict(state), deps)
        node.__name__ = name
        return node

    def router(name):
        def _route(state: TicketState) -> str:
            nxt = route(name, dict(state))
            return END if nxt == _END else nxt
        return _route

    g = StateGraph(TicketState)
    for name in NODE_ORDER:
        g.add_node(name, bind(name))
    g.add_edge(START, "classify_ticket")
    targets = {n: n for n in NODE_ORDER}
    targets[END] = END
    for name in NODE_ORDER:                               # conditional routing after every node
        g.add_conditional_edges(name, router(name), targets)
    return g


class LangGraphEngine:
    name = "langgraph"

    def __init__(self, deps, checkpoint_path):
        from langgraph.checkpoint.sqlite import SqliteSaver
        self.deps, self.store = deps, deps.store
        self.conn = sqlite3.connect(checkpoint_path, check_same_thread=False)
        self.saver = SqliteSaver(self.conn)
        self.graph = build_graph(deps).compile(checkpointer=self.saver)

    @staticmethod
    def _config(ticket_id):
        return {"configurable": {"thread_id": ticket_id}}

    def start(self, ticket):
        cfg = self._config(ticket["ticket_id"])
        snap = self.graph.get_state(cfg)
        if snap.values:                                   # existing thread: resume, never restart
            return self.resume(ticket["ticket_id"])
        return self._invoke(ticket["ticket_id"], initial_state(ticket))

    def resume(self, ticket_id):
        from langgraph.types import Command
        cfg = self._config(ticket_id)
        snap = self.graph.get_state(cfg)
        if not snap.next:
            return dict(snap.values)                      # finished or paused: nothing to run
        interrupted = any(getattr(t, "interrupts", None) for t in snap.tasks)
        return self._invoke(ticket_id, Command(resume=True) if interrupted else None)

    def state(self, ticket_id):
        return self.store.get_state(ticket_id)

    def _invoke(self, ticket_id, payload):
        cfg = self._config(ticket_id)
        try:
            self.graph.invoke(payload, cfg)
        except NodeFailed as nf:                          # checkpoint stays before the failed node
            vals = dict(self.graph.get_state(cfg).values)
            vals.update(outcome="failed", failed_node=nf.node, failure_reason=str(nf))
            self.store.index_state(vals)
            return vals
        vals = dict(self.graph.get_state(cfg).values)
        self.store.index_state(vals)
        return vals

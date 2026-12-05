"""Built-in checkpointing engine.

Runs the same node functions and the same route() as the LangGraph graph, saving a
checkpoint to SQLite after every completed node. Used when langgraph is not installed
(and for fast, dependency-free tests). Same observable behaviour: resume from the last
checkpoint, stop at the approval gate, never restart a ticket from scratch.
"""
from .errors import NodeFailed, WaitingForHuman
from .interrupt import builtin_mode
from .nodes import END, NODE_FUNCS, initial_state, route

TERMINAL_STATUS = {"completed": "done", "paused_for_investigation": "paused"}


class BuiltinEngine:
    name = "builtin"

    def __init__(self, deps):
        self.deps, self.store = deps, deps.store

    def start(self, ticket):
        """Begin a ticket. If a checkpoint already exists, resume it instead of starting over."""
        tid = ticket["ticket_id"]
        if self.store.load_checkpoint(tid):
            return self.resume(tid)
        state = initial_state(ticket)
        self.store.save_checkpoint(tid, state, "classify_ticket", "in_progress", node="__init__")
        return self._drive(tid)

    def resume(self, ticket_id):
        cp = self.store.load_checkpoint(ticket_id)
        if cp is None:
            raise KeyError(f"no checkpoint for {ticket_id}")
        if cp["next_node"] == END:
            return cp["state"]                            # finished or paused: nothing to re-run
        return self._drive(ticket_id)

    def state(self, ticket_id):
        return self.store.get_state(ticket_id)

    def _drive(self, tid):
        cp = self.store.load_checkpoint(tid)
        state, node = cp["state"], cp["next_node"]
        if state.get("outcome") in ("failed", "waiting_for_approval"):
            state = {**state, "outcome": "in_progress", "failed_node": None}
        token = builtin_mode.set(True)
        try:
            while node != END:
                try:
                    self.deps.faults.crash_point(tid, node)       # may raise SimulatedCrash (process dies)
                    update = NODE_FUNCS[node](state, self.deps)
                except WaitingForHuman as w:
                    state = {**state, **w.state_update}
                    self.store.save_checkpoint(tid, state, node, "waiting", node=f"{node}:waiting")
                    return state
                except NodeFailed as nf:
                    state = {**state, "outcome": "failed", "failed_node": node, "failure_reason": str(nf)}
                    self.store.save_checkpoint(tid, state, node, "failed", node=f"{node}:failed")
                    return state
                state = {**state, **update}
                nxt = route(node, state)
                status = TERMINAL_STATUS.get(state.get("outcome"), "in_progress")
                self.store.save_checkpoint(tid, state, nxt, status, node=node)
                node = nxt
        finally:
            builtin_mode.reset(token)
        return state

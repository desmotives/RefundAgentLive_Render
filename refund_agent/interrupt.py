"""One `interrupt()` for both engines.

Under LangGraph it is langgraph.types.interrupt. Under the built-in engine (or when
langgraph is not installed) it raises WaitingForHuman, which the built-in runner catches.
"""
import contextvars

from .errors import WaitingForHuman

try:  # pragma: no cover - depends on the environment
    from langgraph.types import interrupt as _lg_interrupt
    HAVE_LANGGRAPH = True
except Exception:  # ImportError or incompatible install
    _lg_interrupt = None
    HAVE_LANGGRAPH = False

builtin_mode = contextvars.ContextVar("refund_agent_builtin_mode", default=False)


def interrupt(payload, state_update=None):
    if builtin_mode.get() or not HAVE_LANGGRAPH:
        raise WaitingForHuman(payload, state_update)
    return _lg_interrupt(payload)

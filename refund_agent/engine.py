"""Choose the workflow engine."""
from .graph import LangGraphEngine
from .interrupt import HAVE_LANGGRAPH
from .runner import BuiltinEngine


def make_engine(deps, name=None):
    name = name or deps.settings.engine
    if name == "langgraph" or (name == "auto" and HAVE_LANGGRAPH):
        if not HAVE_LANGGRAPH:
            raise RuntimeError("REFUND_ENGINE=langgraph but langgraph is not installed "
                               "(pip install -r requirements.txt)")
        return LangGraphEngine(deps, deps.settings.checkpoint_path)
    return BuiltinEngine(deps)

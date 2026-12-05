"""Exception types shared across the project."""


class ApiError(Exception):
    """An HTTP-style API failure (e.g. 500 api_error, 529 overloaded_error)."""

    def __init__(self, status, error_type, message="", retry_after=None, should_retry=None):
        super().__init__(f"HTTP {status} {error_type} {message}".strip())
        self.status = status
        self.error_type = error_type
        self.retry_after = retry_after      # seconds, from the Retry-After header
        self.should_retry = should_retry    # True/False from x-should-retry, None if absent


class RetriesExhausted(Exception):
    def __init__(self, attempts, last_error, reason):
        super().__init__(f"{reason} after {attempts} attempt(s): {last_error}")
        self.attempts = attempts
        self.last_error = last_error
        self.reason = reason                # "exhausted" or "not_retryable"


class NodeFailed(Exception):
    """A node could not finish. The checkpoint stays at the node so it can be resumed."""

    def __init__(self, node, reason, attempts=0, last_error=None):
        super().__init__(f"{node} failed: {reason}")
        self.node = node
        self.reason = reason
        self.attempts = attempts
        self.last_error = last_error


class WaitingForHuman(Exception):
    """Raised by the built-in engine's interrupt(); LangGraph uses its own interrupt."""

    def __init__(self, payload, state_update=None):
        super().__init__("waiting for human approval")
        self.payload = payload
        self.state_update = state_update or {}


class SimulatedCrash(BaseException):
    """Simulates the process dying. BaseException so no `except Exception` can swallow it."""

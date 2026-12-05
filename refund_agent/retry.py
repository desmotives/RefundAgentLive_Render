"""Retry policy for safe, repeatable API operations.

Max 3 total attempts, waits of 2s then 4s plus jitter, Retry-After honoured,
x-should-retry honoured. Never used to blindly re-send a payment request.
"""
import random
import time

from .errors import ApiError, RetriesExhausted

RETRYABLE_STATUS = {500, 529}


def is_retryable(err: ApiError) -> bool:
    if err.should_retry is False:
        return False
    if err.should_retry is True:
        return True
    return err.status in RETRYABLE_STATUS


def backoff_delay(retry_index, err=None, *, base=(2.0, 4.0), jitter=0.5, rng=None):
    """Seconds to wait before retry number `retry_index` (0-based)."""
    rng = rng or random
    wait = base[min(retry_index, len(base) - 1)] + rng.uniform(0, jitter)
    if err is not None and err.retry_after is not None:
        wait = max(wait, float(err.retry_after))
    return wait


def call_with_retry(fn, *, max_attempts=3, base=(2.0, 4.0), jitter=0.5,
                    sleep=time.sleep, rng=None, on_retry=None):
    last = None
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except ApiError as err:
            last = err
            if not is_retryable(err):
                raise RetriesExhausted(attempt, err, "not_retryable") from err
            if attempt == max_attempts:
                break
            wait = backoff_delay(attempt - 1, err, base=base, jitter=jitter, rng=rng)
            if on_retry:
                on_retry(attempt, err, wait)
            sleep(wait)
    raise RetriesExhausted(max_attempts, last, "exhausted") from last

"""Exponential backoff with full jitter for transient errors (429, 5xx, timeouts).

Short by design: the user is waiting in a chat, so we give up quickly and let the
circuit breaker and the agent explain the outage instead of hanging for minutes.
"""

import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay_s: float = 0.5
    max_delay_s: float = 8.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")

    def delay(self, attempt: int) -> float:
        """Full jitter: uniform in [0, min(cap, base * 2**attempt)], attempt starts at 0."""
        return random.uniform(0, min(self.max_delay_s, self.base_delay_s * 2**attempt))


def call_with_retry[T](
    call: Callable[[], T],
    policy: RetryPolicy,
    is_retryable: Callable[[Exception], bool],
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    for attempt in range(policy.max_attempts):
        try:
            return call()
        except Exception as exc:
            last_attempt = attempt == policy.max_attempts - 1
            if last_attempt or not is_retryable(exc):
                raise
            delay = policy.delay(attempt)
            logger.warning(
                "retry_scheduled",
                extra={
                    "attempt": attempt + 1,
                    "delay_s": round(delay, 2),
                    "error": type(exc).__name__,
                },
            )
            sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover

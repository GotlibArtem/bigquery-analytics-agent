"""Circuit breaker per dependency (used for BigQuery; Gemini relies on retries and fallback).

After `failure_threshold` consecutive transient failures the breaker opens and calls fail
fast with a clear message. After `reset_timeout_s` one probe call is let through
(half-open): success closes the breaker, failure opens it again.
Only transient failures count; a bad SQL query is the agent's problem, not an outage.
"""

import logging
import threading
import time
from collections.abc import Callable
from enum import StrEnum

from analytics_agent.exceptions import AppError

logger = logging.getLogger(__name__)


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitOpenError(AppError):
    """The dependency is failing; calls are rejected until the reset timeout passes."""


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        failure_threshold: int = 5,
        reset_timeout_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self.failure_threshold = failure_threshold
        self.reset_timeout_s = reset_timeout_s
        self.clock = clock
        self.state = BreakerState.CLOSED
        self.failures = 0
        self.opened_at = 0.0
        self.lock = threading.Lock()

    def before_call(self) -> None:
        with self.lock:
            if self.state is BreakerState.CLOSED:
                return
            if (
                self.state is BreakerState.OPEN
                and self.clock() - self.opened_at >= self.reset_timeout_s
            ):
                self.state = BreakerState.HALF_OPEN
                logger.info("circuit_half_open", extra={"breaker": self.name})
                return
            retry_in = max(0, round(self.reset_timeout_s - (self.clock() - self.opened_at)))
            raise CircuitOpenError(
                f"{self.name} is temporarily unavailable after repeated failures. "
                f"Try again in about {retry_in} seconds."
            )

    def record_success(self) -> None:
        with self.lock:
            if self.state is not BreakerState.CLOSED:
                logger.info("circuit_closed", extra={"breaker": self.name})
            self.state = BreakerState.CLOSED
            self.failures = 0

    def record_failure(self) -> None:
        with self.lock:
            self.failures += 1
            if self.state is BreakerState.HALF_OPEN or self.failures >= self.failure_threshold:
                if self.state is not BreakerState.OPEN:
                    logger.warning(
                        "circuit_opened", extra={"breaker": self.name, "failures": self.failures}
                    )
                self.state = BreakerState.OPEN
                self.opened_at = self.clock()

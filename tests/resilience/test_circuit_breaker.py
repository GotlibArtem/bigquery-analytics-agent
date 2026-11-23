import pytest

from analytics_agent.resilience.circuit_breaker import (
    BreakerState,
    CircuitBreaker,
    CircuitOpenError,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def breaker(clock: FakeClock) -> CircuitBreaker:
    return CircuitBreaker(name="bigquery", failure_threshold=3, reset_timeout_s=30, clock=clock)


def trip(breaker: CircuitBreaker) -> None:
    for _ in range(breaker.failure_threshold):
        breaker.record_failure()


def test_breaker_below_threshold_stays_closed(breaker: CircuitBreaker) -> None:
    breaker.record_failure()
    breaker.record_failure()

    breaker.before_call()  # does not raise
    assert breaker.state is BreakerState.CLOSED


def test_breaker_at_threshold_opens_and_rejects_calls(breaker: CircuitBreaker) -> None:
    trip(breaker)

    with pytest.raises(CircuitOpenError) as exc_info:
        breaker.before_call()

    assert breaker.state is BreakerState.OPEN
    assert "bigquery" in str(exc_info.value)


def test_breaker_success_resets_failure_count(breaker: CircuitBreaker) -> None:
    breaker.record_failure()
    breaker.record_failure()
    breaker.record_success()
    breaker.record_failure()

    assert breaker.state is BreakerState.CLOSED


def test_breaker_after_timeout_allows_one_probe(breaker: CircuitBreaker, clock: FakeClock) -> None:
    trip(breaker)
    clock.now = 31

    breaker.before_call()  # probe allowed

    assert breaker.state is BreakerState.HALF_OPEN
    with pytest.raises(CircuitOpenError):
        breaker.before_call()  # second concurrent call rejected while probing


def test_breaker_successful_probe_closes(breaker: CircuitBreaker, clock: FakeClock) -> None:
    trip(breaker)
    clock.now = 31
    breaker.before_call()

    breaker.record_success()

    assert breaker.state is BreakerState.CLOSED
    breaker.before_call()


def test_breaker_failed_probe_reopens(breaker: CircuitBreaker, clock: FakeClock) -> None:
    trip(breaker)
    clock.now = 31
    breaker.before_call()

    breaker.record_failure()

    assert breaker.state is BreakerState.OPEN
    with pytest.raises(CircuitOpenError):
        breaker.before_call()

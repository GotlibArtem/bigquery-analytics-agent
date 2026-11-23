import pytest

from analytics_agent.resilience.retry import RetryPolicy, call_with_retry


class Transient(Exception):
    pass


class Permanent(Exception):
    pass


class FlakyCall:
    def __init__(self, failures: list[Exception], result: str = "ok") -> None:
        self.failures = list(failures)
        self.result = result
        self.calls = 0

    def __call__(self) -> str:
        self.calls += 1
        if self.failures:
            raise self.failures.pop(0)
        return self.result


def is_transient(exc: Exception) -> bool:
    return isinstance(exc, Transient)


@pytest.fixture
def sleeps() -> list[float]:
    return []


def policy(max_attempts: int = 3) -> RetryPolicy:
    return RetryPolicy(max_attempts=max_attempts, base_delay_s=1.0, max_delay_s=4.0)


def test_call_with_retry_transient_then_success_returns_result(sleeps: list[float]) -> None:
    call = FlakyCall([Transient(), Transient()])

    result = call_with_retry(call, policy(), is_transient, sleep=sleeps.append)

    assert result == "ok"
    assert call.calls == 3
    assert len(sleeps) == 2


def test_call_with_retry_exhausted_raises_last_error(sleeps: list[float]) -> None:
    call = FlakyCall([Transient(), Transient(), Transient("last")])

    with pytest.raises(Transient, match="last"):
        call_with_retry(call, policy(), is_transient, sleep=sleeps.append)

    assert call.calls == 3


def test_call_with_retry_permanent_error_is_not_retried(sleeps: list[float]) -> None:
    call = FlakyCall([Permanent()])

    with pytest.raises(Permanent):
        call_with_retry(call, policy(), is_transient, sleep=sleeps.append)

    assert call.calls == 1
    assert sleeps == []


def test_call_with_retry_delays_are_bounded_by_backoff_cap(sleeps: list[float]) -> None:
    call = FlakyCall([Transient()] * 6)

    with pytest.raises(Transient):
        call_with_retry(call, policy(max_attempts=6), is_transient, sleep=sleeps.append)

    # full jitter: each delay in [0, min(cap, base * 2**attempt)]
    caps = [1.0, 2.0, 4.0, 4.0, 4.0]
    assert all(0 <= delay <= cap for delay, cap in zip(sleeps, caps, strict=True))


def test_retry_policy_rejects_non_positive_attempts() -> None:
    with pytest.raises(ValueError):
        RetryPolicy(max_attempts=0)

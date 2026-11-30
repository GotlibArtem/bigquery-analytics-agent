import httpx
import pytest
from google.adk.agents.invocation_context import LlmCallsLimitExceededError
from google.genai import errors as genai_errors

from analytics_agent.agents.errors import (
    ModelConfigError,
    TurnTimeoutError,
    UnexpectedTurnError,
    classify_turn_error,
    error_class,
    turn_error,
)


def client_error(code: int, message: str) -> genai_errors.ClientError:
    return genai_errors.ClientError(code, {"error": {"code": code, "message": message}})


def test_classify_daily_limit_tells_user_to_wait_or_configure() -> None:
    exc = client_error(429, "Generate content requests per day limit exceeded")

    error = classify_turn_error(exc)

    assert error is not None
    assert "daily request limit" in str(error)


def test_classify_depleted_credits_is_a_setup_problem_not_a_bug() -> None:
    exc = client_error(402, "Your prepayment credits are depleted.")

    error = classify_turn_error(exc)

    assert isinstance(error, ModelConfigError)
    assert "no credit left" in str(error)


def test_classify_rate_limit_suggests_retry_soon() -> None:
    error = classify_turn_error(client_error(429, "Too many requests per minute"))

    assert error is not None
    assert "minute" in str(error)


@pytest.mark.parametrize(
    "exc",
    [
        genai_errors.ServerError(503, {"error": {"code": 503, "message": "high demand"}}),
        httpx.ReadTimeout("timed out"),
    ],
    ids=["503", "timeout"],
)
def test_classify_overload_is_temporary(exc: Exception) -> None:
    error = classify_turn_error(exc)

    assert error is not None
    assert "overloaded" in str(error)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (client_error(400, "API key not valid. Please pass a valid API key."), "API key"),
        (client_error(404, "models/gemini-x is not found"), "AGENT_MODEL"),
        (client_error(403, "permission denied"), "not allowed"),
    ],
    ids=["bad-key", "unknown-model", "forbidden"],
)
def test_classify_rejected_request_explains_the_configuration(
    exc: Exception, expected: str
) -> None:
    error = classify_turn_error(exc)

    assert isinstance(error, ModelConfigError)
    assert expected in str(error)
    assert error_class(exc) == "config_error"


def test_classify_network_failure_is_temporary() -> None:
    error = classify_turn_error(httpx.ConnectError("no route to host"))

    assert error is not None
    assert "could not be reached" in str(error)


def test_classify_deadline_is_a_timeout() -> None:
    assert isinstance(classify_turn_error(TimeoutError()), TurnTimeoutError)
    assert error_class(TimeoutError()) == "timeout"


def test_classify_bug_is_not_hidden_as_a_provider_error() -> None:
    assert classify_turn_error(ValueError("bug")) is None


def test_turn_error_for_bug_is_generic_and_leaks_no_internals() -> None:
    error = turn_error(ValueError("secret internal detail"))

    assert isinstance(error, UnexpectedTurnError)
    assert "secret internal detail" not in str(error)


def test_classify_llm_call_cap_suggests_narrower_question() -> None:
    error = classify_turn_error(LlmCallsLimitExceededError("limit"))

    assert error is not None
    assert "narrower" in str(error)
    assert error_class(LlmCallsLimitExceededError("limit")) == "turn_limit"


def test_error_class_labels_bugs() -> None:
    assert error_class(ValueError("bug")) == "bug"

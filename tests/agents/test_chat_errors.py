import httpx
import pytest
from google.genai import errors as genai_errors

from analytics_agent.agents.chat import classify_model_error


def client_error(code: int, message: str) -> genai_errors.ClientError:
    return genai_errors.ClientError(code, {"error": {"code": code, "message": message}})


def test_classify_daily_quota_tells_user_to_wait_or_configure() -> None:
    exc = client_error(429, "Generate content requests per day limit exceeded on Free Tier")

    error = classify_model_error(exc)

    assert error is not None
    assert "daily quota" in str(error)


def test_classify_rate_limit_suggests_retry_soon() -> None:
    error = classify_model_error(client_error(429, "Too many requests per minute"))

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
    error = classify_model_error(exc)

    assert error is not None
    assert "overloaded" in str(error)


@pytest.mark.parametrize(
    "exc",
    [client_error(400, "invalid argument"), ValueError("bug")],
    ids=["400", "bug"],
)
def test_classify_other_errors_are_not_hidden(exc: Exception) -> None:
    assert classify_model_error(exc) is None

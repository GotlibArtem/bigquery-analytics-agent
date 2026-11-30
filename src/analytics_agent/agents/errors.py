"""Classify failures of a turn for the user and for metrics."""

import httpx
from google.adk.agents.invocation_context import LlmCallsLimitExceededError
from google.genai import errors as genai_errors

from analytics_agent.exceptions import AppError

CONFIG_STATUS_CODES = frozenset({400, 401, 402, 403, 404})


class ModelUnavailableError(AppError):
    """The LLM is rate-limited, out of quota, overloaded or unreachable after retries."""


class ModelConfigError(AppError):
    """The LLM rejected the request itself: bad API key, unknown model, no permission."""


class TurnLimitError(AppError):
    """The hard cap on LLM calls for one turn was reached."""


class DailyBudgetError(AppError):
    """The user has spent today's token budget; new questions wait until tomorrow."""


class TurnTimeoutError(AppError):
    """The turn did not finish within its deadline."""


class UnexpectedTurnError(AppError):
    """A bug: the turn failed for a reason we did not anticipate. Details are in the trace."""


def classify_turn_error(exc: BaseException) -> AppError | None:
    """A user-facing error for provider and limit failures; None means it is a bug.

    The framework wraps what a plugin or a nested agent raised, so the chain of causes is
    searched: a provider failure inside the analyst is still a provider failure.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        error = classify_one(current)
        if error is not None:
            return error
        current = current.__cause__ or current.__context__
    return None


def classify_one(exc: BaseException) -> AppError | None:
    if isinstance(exc, AppError):
        return exc
    if isinstance(exc, LlmCallsLimitExceededError):
        return TurnLimitError(
            "This question needed more steps than allowed. Try asking a narrower question."
        )
    if isinstance(exc, TimeoutError):
        return TurnTimeoutError(
            "This question took too long and was stopped. Try again, or ask a narrower question."
        )
    if isinstance(exc, genai_errors.ClientError) and exc.code == 429:
        text = str(exc).lower()
        if "per day" in text or "perday" in text:
            return ModelUnavailableError(
                "The AI model's daily request limit is used up. Try again tomorrow, or "
                "switch to Vertex AI (see README)."
            )
        return ModelUnavailableError(
            "The AI model is rate-limited right now. Please try again in a minute."
        )
    if isinstance(exc, genai_errors.ClientError) and exc.code in CONFIG_STATUS_CODES:
        return ModelConfigError(config_message(exc))
    if isinstance(exc, genai_errors.ServerError | httpx.TimeoutException):
        return ModelUnavailableError(
            "The AI model is overloaded right now. Please try again in a moment."
        )
    if isinstance(exc, httpx.TransportError):
        return ModelUnavailableError(
            "The AI model could not be reached. Check the network connection and try again."
        )
    return None


def config_message(exc: genai_errors.ClientError) -> str:
    text = str(exc).lower()
    if "api key" in text or "api_key" in text or exc.code == 401:
        return "The Gemini API key was rejected. Check GOOGLE_API_KEY (see README: Setup)."
    if exc.code == 402 or "prepay" in text or "billing" in text:
        return (
            "The Gemini account behind this API key has no credit left. Top up the billing "
            "account in AI Studio, or use another key or Vertex AI (see README: Setup)."
        )
    if exc.code == 404:
        return (
            "The configured Gemini model was not found for this key. Check AGENT_MODEL and "
            "AGENT_FALLBACK_MODELS."
        )
    if exc.code == 403:
        return "This key or account is not allowed to use the configured Gemini model."
    return "The AI model rejected the request. Run with --verbose to see the provider's reason."


def turn_error(exc: BaseException) -> AppError:
    """What the client shows for any failed turn; bugs get a generic message."""
    return classify_turn_error(exc) or UnexpectedTurnError(
        "Something went wrong on our side while answering. The session is still usable; "
        "the trace has the details."
    )


def error_class(exc: BaseException) -> str:
    """Metric label: llm_error, config_error, turn_limit, timeout or bug."""
    error = classify_turn_error(exc)
    if isinstance(error, TurnLimitError | DailyBudgetError):
        return "turn_limit"
    if isinstance(error, TurnTimeoutError):
        return "timeout"
    if isinstance(error, ModelConfigError):
        return "config_error"
    if isinstance(error, ModelUnavailableError):
        return "llm_error"
    return "bug"

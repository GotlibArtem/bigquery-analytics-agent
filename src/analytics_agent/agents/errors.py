"""Classify failures of a turn for the user and for metrics."""

import httpx
from google.adk.agents.invocation_context import LlmCallsLimitExceededError
from google.genai import errors as genai_errors

from analytics_agent.exceptions import AppError


class ModelUnavailableError(AppError):
    """The LLM is rate-limited, out of quota or overloaded after retries and fallback."""


class TurnLimitError(AppError):
    """The hard cap on LLM calls for one turn was reached."""


def classify_turn_error(exc: Exception) -> AppError | None:
    """A user-facing error for provider and limit failures; None means it is a bug."""
    if isinstance(exc, LlmCallsLimitExceededError):
        return TurnLimitError(
            "This question needed more steps than allowed. Try asking a narrower question."
        )
    if isinstance(exc, genai_errors.ClientError) and exc.code == 429:
        text = str(exc).lower()
        if "per day" in text or "perday" in text:
            return ModelUnavailableError(
                "The AI model's daily quota is used up (free tier). Try again tomorrow, or "
                "configure a paid API key or Vertex AI (see README)."
            )
        return ModelUnavailableError(
            "The AI model is rate-limited right now. Please try again in a minute."
        )
    if isinstance(exc, genai_errors.ServerError | httpx.TimeoutException):
        return ModelUnavailableError(
            "The AI model is overloaded right now. Please try again in a moment."
        )
    return None


def error_class(exc: Exception) -> str:
    """Metric label: llm_error, turn_limit or bug."""
    error = classify_turn_error(exc)
    if isinstance(error, TurnLimitError):
        return "turn_limit"
    return "llm_error" if error else "bug"

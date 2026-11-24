"""One chat session over the ADK runner: send a message, collect the answer, surface
confirmation requests, and answer them with the user's decision.

The confirmation reply is built here from the user's keyboard input. The model never
produces it, which is what makes the delete confirmation unforgeable.
"""

import logging
from dataclasses import dataclass, field
from typing import Any

import httpx
from google.adk.events.event import Event
from google.genai import errors as genai_errors
from google.genai import types

from analytics_agent.agents.app import APP_NAME, AgentRuntime
from analytics_agent.agents.orchestrator import ORCHESTRATOR_NAME
from analytics_agent.exceptions import AppError
from analytics_agent.guard.output_scrubber import scrub_pii

logger = logging.getLogger(__name__)

REQUEST_CONFIRMATION = "adk_request_confirmation"


class ModelUnavailableError(AppError):
    """Gemini is rate-limited, out of quota or overloaded after retries and fallback."""


def classify_model_error(exc: Exception) -> ModelUnavailableError | None:
    """Map provider failures to a message for the user; None means it is a bug."""
    if isinstance(exc, genai_errors.ClientError) and exc.code == 429:
        if "per day" in str(exc).lower() or "perday" in str(exc).lower():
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


@dataclass(frozen=True)
class ConfirmationRequest:
    call_id: str
    tool_name: str
    tool_args: dict[str, Any]


@dataclass
class TurnOutcome:
    text: str = ""
    confirmations: list[ConfirmationRequest] = field(default_factory=list)
    redactions: dict[str, int] = field(default_factory=dict)


class ChatSession:
    def __init__(self, runtime: AgentRuntime) -> None:
        self.runtime = runtime
        self.session = runtime.session
        self.started = False

    async def start(self) -> None:
        await self.runtime.runner.session_service.create_session(
            app_name=APP_NAME, user_id=self.session.user_id, session_id=self.session.session_id
        )
        self.started = True

    async def send(self, text: str) -> TurnOutcome:
        self.session.start_turn()
        return await self.run(types.Content(role="user", parts=[types.Part(text=text)]))

    async def answer(self, request: ConfirmationRequest, confirmed: bool) -> TurnOutcome:
        reply = types.FunctionResponse(
            id=request.call_id, name=REQUEST_CONFIRMATION, response={"confirmed": confirmed}
        )
        logger.info(
            "confirmation_answered", extra={"tool": request.tool_name, "confirmed": confirmed}
        )
        return await self.run(
            types.Content(role="user", parts=[types.Part(function_response=reply)])
        )

    async def run(self, message: types.Content) -> TurnOutcome:
        if not self.started:
            await self.start()
        outcome = TurnOutcome()
        texts: list[str] = []
        try:
            async for event in self.runtime.runner.run_async(
                user_id=self.session.user_id,
                session_id=self.session.session_id,
                new_message=message,
            ):
                outcome.confirmations.extend(confirmation_requests(event))
                if (
                    event.author == ORCHESTRATOR_NAME
                    and event.is_final_response()
                    and event.content
                ):
                    texts.extend(part.text for part in event.content.parts or [] if part.text)
        except Exception as exc:
            error = classify_model_error(exc)
            if error is None:
                raise
            logger.warning("model_unavailable", extra={"error": type(exc).__name__})
            raise error from exc
        scrubbed = scrub_pii("\n".join(texts).strip())
        if scrubbed.redactions:
            logger.warning("answer_pii_redacted", extra={"redactions": scrubbed.redactions})
        outcome.text = scrubbed.text
        outcome.redactions = scrubbed.redactions
        return outcome


def confirmation_requests(event: Event) -> list[ConfirmationRequest]:
    requests: list[ConfirmationRequest] = []
    for call in event.get_function_calls():
        if call.name != REQUEST_CONFIRMATION or not call.id:
            continue
        original = (call.args or {}).get("originalFunctionCall", {})
        requests.append(
            ConfirmationRequest(
                call_id=call.id,
                tool_name=original.get("name", "unknown"),
                tool_args=original.get("args", {}) or {},
            )
        )
    return requests

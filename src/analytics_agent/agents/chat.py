"""A client of the deployed App: one user's chat session over the ADK runner.

Sends messages, collects the final answer, surfaces confirmation requests (with the
hint the delete tool rendered from the database) and answers them with the user's
decision. The confirmation reply is built here from keyboard input, never by the model,
which is what makes the delete confirmation unforgeable.
"""

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from google.adk.events.event import Event
from google.genai import types

from analytics_agent.agents.app import APP_NAME, AgentRuntime
from analytics_agent.agents.errors import classify_turn_error
from analytics_agent.agents.orchestrator import ORCHESTRATOR_NAME
from analytics_agent.guard.output_scrubber import scrub_pii

logger = logging.getLogger(__name__)

REQUEST_CONFIRMATION = "adk_request_confirmation"


@dataclass(frozen=True)
class ConfirmationRequest:
    call_id: str
    tool_name: str
    hint: str
    payload: Any


@dataclass
class TurnOutcome:
    trace_id: str = ""
    text: str = ""
    confirmations: list[ConfirmationRequest] = field(default_factory=list)


class ChatSession:
    def __init__(self, runtime: AgentRuntime, user_id: str, session_id: str | None = None) -> None:
        self.runtime = runtime
        self.user_id = user_id
        self.session_id = session_id or str(uuid.uuid4())
        self.started = False

    async def start(self) -> bool:
        """Create the session, or resume it. Returns True if it already existed."""
        service = self.runtime.runner.session_service
        existing = await service.get_session(
            app_name=APP_NAME, user_id=self.user_id, session_id=self.session_id
        )
        if existing is None:
            await service.create_session(
                app_name=APP_NAME, user_id=self.user_id, session_id=self.session_id
            )
        self.started = True
        return existing is not None

    async def send(self, text: str) -> TurnOutcome:
        return await self.run(types.Content(role="user", parts=[types.Part(text=text)]))

    async def answer(self, request: ConfirmationRequest, confirmed: bool) -> TurnOutcome:
        return await self.answer_all([(request, confirmed)])

    async def answer_all(self, decisions: list[tuple[ConfirmationRequest, bool]]) -> TurnOutcome:
        """Reply to every pending confirmation of a turn in one message.

        A model can issue several confirmable calls in one step; leaving one unanswered
        would strand its plan and its function call.
        """
        parts = []
        for request, confirmed in decisions:
            logger.info(
                "confirmation_answered", extra={"tool": request.tool_name, "confirmed": confirmed}
            )
            reply = types.FunctionResponse(
                id=request.call_id,
                name=REQUEST_CONFIRMATION,
                response={"confirmed": confirmed, "payload": request.payload},
            )
            parts.append(types.Part(function_response=reply))
        return await self.run(types.Content(role="user", parts=parts))

    async def run(self, message: types.Content) -> TurnOutcome:
        if not self.started:
            await self.start()
        outcome = TurnOutcome()
        texts: list[str] = []
        try:
            async for event in self.runtime.runner.run_async(
                user_id=self.user_id,
                session_id=self.session_id,
                new_message=message,
                run_config=self.runtime.run_config,
            ):
                outcome.trace_id = outcome.trace_id or event.invocation_id
                outcome.confirmations.extend(confirmation_requests(event))
                texts.extend(final_text(event))
        except Exception as exc:
            error = classify_turn_error(exc)
            if error is None:
                raise
            logger.warning(
                "turn_failed", extra={"error": type(exc).__name__, "trace_id": outcome.trace_id}
            )
            raise error from exc

        scrubbed = scrub_pii("\n".join(texts).strip())
        if outcome.trace_id:
            self.runtime.deps.tracer.record(
                outcome.trace_id,
                "output_guard",
                "error" if scrubbed.redactions else "ok",
                None,
                pii_redactions=sum(scrubbed.redactions.values()),
            )
        outcome.text = scrubbed.text
        return outcome


def final_text(event: Event) -> list[str]:
    if event.author != ORCHESTRATOR_NAME or not event.is_final_response() or not event.content:
        return []
    return [part.text for part in event.content.parts or [] if part.text and not part.thought]


def confirmation_requests(event: Event) -> list[ConfirmationRequest]:
    requests: list[ConfirmationRequest] = []
    for call in event.get_function_calls():
        if call.name != REQUEST_CONFIRMATION or not call.id:
            continue
        args = call.args or {}
        confirmation = args.get("toolConfirmation") or {}
        original = args.get("originalFunctionCall") or {}
        requests.append(
            ConfirmationRequest(
                call_id=call.id,
                tool_name=original.get("name", "unknown"),
                hint=confirmation.get("hint", ""),
                payload=confirmation.get("payload"),
            )
        )
    return requests

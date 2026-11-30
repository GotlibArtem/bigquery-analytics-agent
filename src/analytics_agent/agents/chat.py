"""A client of the deployed App: one user's chat session over the ADK runner.

Sends messages, collects the final answer, surfaces confirmation requests (with the
hint the delete tool rendered from the database) and answers them with the user's
decision. The confirmation reply is built here from keyboard input, never by the model,
which is what makes the delete confirmation unforgeable.
"""

import asyncio
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from google.adk.events.event import Event
from google.genai import types

from analytics_agent.agents.app import APP_NAME, AgentRuntime
from analytics_agent.agents.errors import DailyBudgetError, classify_turn_error, turn_error
from analytics_agent.agents.orchestrator import ORCHESTRATOR_NAME
from analytics_agent.guard.output_scrubber import scrub_pii
from analytics_agent.observability.tracing import redact

logger = logging.getLogger(__name__)

REQUEST_CONFIRMATION = "adk_request_confirmation"

type Progress = Callable[[str], None]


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

    async def send(self, text: str, on_progress: Progress | None = None) -> TurnOutcome:
        message = types.Content(role="user", parts=[types.Part(text=text)])
        return await self.run(message, on_progress)

    async def answer(self, request: ConfirmationRequest, confirmed: bool) -> TurnOutcome:
        return await self.answer_all([(request, confirmed)])

    async def answer_all(
        self,
        decisions: list[tuple[ConfirmationRequest, bool]],
        on_progress: Progress | None = None,
    ) -> TurnOutcome:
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
        return await self.run(types.Content(role="user", parts=parts), on_progress)

    def check_daily_budget(self) -> None:
        """Refuse a new turn once the user's tokens for the day are spent: a cost limit
        that holds whatever the model or the user does, checked before any model call."""
        deps = self.runtime.deps
        limit = deps.settings.daily_token_budget
        if limit and deps.usage.used(self.user_id) >= limit:
            logger.warning("daily_budget_exhausted", extra={"user_id": self.user_id})
            raise DailyBudgetError(over_budget_message(limit))

    async def run(self, message: types.Content, on_progress: Progress | None = None) -> TurnOutcome:
        if not self.started:
            await self.start()
        self.check_daily_budget()
        outcome = TurnOutcome()
        texts: list[str] = []
        runtime = self.runtime
        if runtime.progress is not None and on_progress is not None:
            runtime.progress.subscribe(self.session_id, on_progress)
        try:
            # One deadline for the whole turn, whatever retries and fallbacks happen inside.
            async with asyncio.timeout(runtime.deps.settings.turn_timeout_s):
                async for event in runtime.runner.run_async(
                    user_id=self.user_id,
                    session_id=self.session_id,
                    new_message=message,
                    run_config=runtime.run_config,
                ):
                    outcome.trace_id = outcome.trace_id or event.invocation_id
                    outcome.confirmations.extend(confirmation_requests(event))
                    texts.extend(final_text(event))
        except Exception as exc:
            # Nothing escapes to the client as a raw exception: provider and limit
            # failures get a specific message, bugs a generic one plus a logged stack.
            is_bug = classify_turn_error(exc) is None
            logger.log(
                logging.ERROR if is_bug else logging.WARNING,
                "turn_failed",
                extra={"error": type(exc).__name__, "trace_id": outcome.trace_id},
                exc_info=is_bug,
            )
            if runtime.tracing is not None and outcome.trace_id:
                runtime.tracing.abort_turn(outcome.trace_id, exc)  # no-op if already closed
            error = turn_error(exc)
            error.trace_id = outcome.trace_id
            raise error from exc
        finally:
            if runtime.progress is not None:
                runtime.progress.unsubscribe(self.session_id)

        # The App already scrubbed the answer (agents/answer.py); this second pass is the
        # client's own last line and normally finds nothing.
        scrubbed = scrub_pii("\n".join(texts).strip())
        if outcome.trace_id:
            # The answer the user saw, next to the question in the turn span: a trace
            # must show the whole exchange, not only what happened in between.
            runtime.deps.tracer.record(
                outcome.trace_id,
                "output_guard",
                "error" if scrubbed.redactions else "ok",
                None,
                pii_redactions=sum(scrubbed.redactions.values()),
                answer=redact(scrubbed.text),
                confirmations_requested=len(outcome.confirmations),
            )
        outcome.text = scrubbed.text
        return outcome


def over_budget_message(limit: int) -> str:
    return (
        f"You have used today's analysis budget ({limit:,} tokens). It resets at 00:00 UTC. "
        "Saved reports are still available with /reports."
    )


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

"""ADK plugins, registered once on the Runner and inherited by the AgentTool sub-agent.

No plugin keeps "current" state: everything is keyed by the root invocation id (one
user turn), the invocation id, or the function call id, so concurrent sessions on one
deployed App do not interfere. Nested AgentTool runs record their parent invocation,
which is how a sub-agent's calls are attributed to the user's turn.
"""

import json
from collections.abc import Callable
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types

from analytics_agent.agents.errors import classify_turn_error, error_class
from analytics_agent.agents.state import root_invocation_id
from analytics_agent.observability.cost import UsageLedger
from analytics_agent.observability.tracing import Span, Tracer, redact
from analytics_agent.resilience.budget import TurnBudget
from analytics_agent.settings import Settings

MAX_ERROR_TEXT = 500


def is_root(ctx: InvocationContext) -> bool:
    return getattr(ctx, "_parent_invocation_id", None) is None


class BudgetPlugin(BasePlugin):
    """Per-turn budgets on LLM calls, tool calls and SQL corrections, across both agents."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(name="turn_budget")
        self.settings = settings
        self.budgets: dict[str, TurnBudget] = {}

    def budget_for(self, ctx: InvocationContext) -> TurnBudget:
        root = root_invocation_id(ctx)
        if root not in self.budgets:
            self.budgets[root] = TurnBudget(
                max_llm_calls=self.settings.max_llm_calls_per_turn,
                max_tool_calls=self.settings.max_tool_calls,
                max_sql_failures=self.settings.max_sql_corrections,
                max_analyst_calls=self.settings.max_analyst_calls_per_turn,
            )
        return self.budgets[root]

    async def before_model_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest
    ) -> LlmResponse | None:
        self.budget_for(callback_context._invocation_context).admit_llm()
        return None

    async def before_tool_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext
    ) -> dict[str, Any] | None:
        refusal = self.budget_for(tool_context._invocation_context).admit(tool.name)
        if refusal is None:
            return None
        return {"status": "error", "code": "BudgetExceeded", "detail": refusal}

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        ok = not (isinstance(result, dict) and result.get("status") == "error")
        self.budget_for(tool_context._invocation_context).record(tool.name, ok=ok)
        return None

    async def after_run_callback(self, *, invocation_context: InvocationContext) -> None:
        if is_root(invocation_context):
            self.budgets.pop(invocation_context.invocation_id, None)

    async def on_run_error_callback(
        self, *, invocation_context: InvocationContext, error: Exception
    ) -> None:
        if is_root(invocation_context):
            self.budgets.pop(invocation_context.invocation_id, None)


class TracingPlugin(BasePlugin):
    """One trace per user turn: turn, llm_call and tool spans for both agents.

    Registered before BudgetPlugin and always returns None, so it sees every call,
    including ones the budget refuses, and reads the turn's budget before it is released.
    """

    def __init__(
        self,
        tracer: Tracer,
        budget: BudgetPlugin,
        primary_model: str,
        analyst: str,
        usage: UsageLedger | None = None,
    ) -> None:
        super().__init__(name="tracing")
        self.tracer = tracer
        self.usage = usage
        self.budget = budget
        self.primary_model = primary_model
        self.analyst = analyst
        self.turns: dict[str, Span] = {}
        self.messages: dict[str, dict[str, Any]] = {}
        self.unclaimed_analyst_spans: dict[str, list[str]] = {}
        self.nested_parent: dict[str, str] = {}
        self.model_spans: dict[tuple[str, str], Span] = {}

    def parent_of(self, ctx: InvocationContext) -> str | None:
        if ctx.invocation_id in self.nested_parent:
            return self.nested_parent[ctx.invocation_id]
        turn = self.turns.get(root_invocation_id(ctx))
        return turn.span_id if turn else None

    # --- Turn ----------------------------------------------------------------------

    async def on_user_message_callback(
        self, *, invocation_context: InvocationContext, user_message: types.Content
    ) -> types.Content | None:
        if is_root(invocation_context):
            self.messages[invocation_context.invocation_id] = describe_message(user_message)
        return None

    async def before_run_callback(
        self, *, invocation_context: InvocationContext
    ) -> types.Content | None:
        ctx = invocation_context
        if is_root(ctx):
            self.turns[ctx.invocation_id] = self.tracer.start_span(
                ctx.invocation_id,
                "turn",
                None,
                session_id=ctx.session.id,
                user_id=ctx.user_id,
                **self.messages.pop(ctx.invocation_id, {}),
            )
        else:  # an AgentTool run: attach it to the data_analyst call that started it
            pending = self.unclaimed_analyst_spans.get(root_invocation_id(ctx), [])
            parent = pending.pop(0) if pending else self.parent_of(ctx)
            if parent:
                self.nested_parent[ctx.invocation_id] = parent
        return None

    async def after_run_callback(self, *, invocation_context: InvocationContext) -> None:
        self.end_turn(invocation_context, "ok")

    async def on_run_error_callback(
        self, *, invocation_context: InvocationContext, error: Exception
    ) -> None:
        self.end_turn(invocation_context, "error", **describe_error(error))

    def end_turn(self, ctx: InvocationContext, status: str, **attributes: Any) -> None:
        if not is_root(ctx):
            self.nested_parent.pop(ctx.invocation_id, None)
            return
        self.close_turn(ctx.invocation_id, status, **attributes)

    def close_turn(self, trace_id: str, status: str, **attributes: Any) -> None:
        turn = self.turns.pop(trace_id, None)
        if turn is None:
            return
        self.flush_open_spans(trace_id)
        self.unclaimed_analyst_spans.pop(trace_id, None)
        budget = self.budget.budgets.get(trace_id)
        counters = budget.snapshot() if budget else {}
        self.tracer.finish(turn, status, **counters, **attributes)

    def abort_turn(self, trace_id: str, error: BaseException) -> None:
        """Close a turn the runner never finished (deadline, cancellation).

        ADK's run callbacks do not fire when the run is cancelled from outside; without
        this the turn would be missing from the trace and from the metrics.
        """
        self.close_turn(trace_id, "error", **describe_error(error))
        self.budget.budgets.pop(trace_id, None)

    # --- Model ---------------------------------------------------------------------

    async def before_model_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest
    ) -> LlmResponse | None:
        ctx = callback_context._invocation_context
        key = (ctx.invocation_id, callback_context.agent_name)
        self.model_spans[key] = self.tracer.start_span(
            root_invocation_id(ctx),
            "llm_call",
            self.parent_of(ctx),
            agent=callback_context.agent_name,
            model=llm_request.model,
        )
        return None

    async def after_model_callback(
        self, *, callback_context: CallbackContext, llm_response: LlmResponse
    ) -> LlmResponse | None:
        ctx = callback_context._invocation_context
        if llm_response.partial:
            return None
        span = self.model_spans.pop((ctx.invocation_id, callback_context.agent_name), None)
        if span is None:
            return None
        usage = llm_response.usage_metadata
        answered_by = llm_response.model_version or ""
        if usage and self.usage is not None:
            spent = (usage.prompt_token_count or 0) + (usage.candidates_token_count or 0)
            self.usage.add(ctx.user_id, spent + (usage.thoughts_token_count or 0))
        self.tracer.finish(
            span,
            "error" if llm_response.error_code else "ok",
            model_version=answered_by,
            fallback=bool(answered_by) and self.primary_model not in answered_by,
            tokens_in=usage.prompt_token_count if usage else None,
            tokens_out=usage.candidates_token_count if usage else None,
            # Billed as output, but not part of the answer; and the part of the prompt the
            # provider served from its cache, billed at a fraction of the input price.
            tokens_thoughts=(usage.thoughts_token_count or 0) if usage else None,
            tokens_cached=(usage.cached_content_token_count or 0) if usage else None,
            finish_reason=str(llm_response.finish_reason) if llm_response.finish_reason else None,
        )
        return None

    async def on_model_error_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest, error: Exception
    ) -> LlmResponse | None:
        ctx = callback_context._invocation_context
        span = self.model_spans.pop((ctx.invocation_id, callback_context.agent_name), None)
        if span is not None:
            self.tracer.finish(
                span,
                "error",
                error_class="llm_error",
                error=type(error).__name__,
                error_message=redact(str(error))[:MAX_ERROR_TEXT],
            )
        return None

    # --- Tools ---------------------------------------------------------------------

    async def before_tool_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext
    ) -> dict[str, Any] | None:
        ctx = tool_context._invocation_context
        root = root_invocation_id(ctx)
        span = self.tracer.start_span(
            root,
            f"tool:{tool.name}",
            self.parent_of(ctx),
            args=redact(json.dumps(tool_args, default=str, ensure_ascii=False)),
        )
        self.tracer.open_tool_spans[tool_context.function_call_id or span.span_id] = span
        if tool.name == self.analyst:
            self.unclaimed_analyst_spans.setdefault(root, []).append(span.span_id)
        return None

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        failed = isinstance(result, dict) and result.get("status") == "error"
        code = result.get("code") if isinstance(result, dict) else None
        # What the analyst concluded is the link between the SQL and the final answer.
        summary = analyst_summary(result) if tool.name == self.analyst else {}
        self.finish_tool(tool_context, "error" if failed else "ok", code, **summary)
        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> dict[str, Any] | None:
        self.finish_tool(
            tool_context,
            "error",
            type(error).__name__,
            error_message=redact(str(error))[:MAX_ERROR_TEXT],
        )
        if tool.name == self.analyst and classify_turn_error(error) is not None:
            # The model provider failed inside the analyst's run. That is not a result
            # for the orchestrator to paraphrase (it would quote the provider's message
            # to the user): the turn fails with the typed error instead.
            raise error
        return None

    def finish_tool(
        self, tool_context: ToolContext, status: str, code: Any, **attributes: Any
    ) -> None:
        span = self.tracer.open_tool_spans.pop(tool_context.function_call_id or "", None)
        if span is not None:
            self.tracer.finish(span, status, code=code, **attributes)

    def flush_open_spans(self, trace_id: str) -> None:
        """Close this turn's spans whose end callback never fired (short-circuited calls)."""
        for key, span in list(self.tracer.open_tool_spans.items()):
            if span.trace_id == trace_id:
                self.tracer.open_tool_spans.pop(key)
                self.tracer.finish(span, "error", code="unfinished")
        for model_key, span in list(self.model_spans.items()):
            if span.trace_id == trace_id:
                self.model_spans.pop(model_key)
                self.tracer.finish(span, "error", code="unfinished")


def describe_error(error: BaseException) -> dict[str, Any]:
    """Why a turn failed: the class for metrics, the type and message for debugging."""
    return {
        "error_class": error_class(error),
        "error": type(error).__name__,
        "error_message": redact(str(error))[:MAX_ERROR_TEXT],
    }


def analyst_summary(result: Any) -> dict[str, Any]:
    """Status, finding and caveats of an AnalysisResult (never its table or rows)."""
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except json.JSONDecodeError:
            return {}
    if isinstance(result, dict) and isinstance(result.get("result"), dict | str):
        return analyst_summary(result["result"])
    if not isinstance(result, dict) or "finding" not in result:
        return {}
    return {
        "analyst_status": result.get("status"),
        "finding": redact(str(result.get("finding") or "")),
        "findings": [redact(str(item)) for item in result.get("findings") or []],
        "caveats": [redact(str(item)) for item in result.get("caveats") or []],
    }


class ProgressPlugin(BasePlugin):
    """Tells a client what the agent is doing while a turn runs (both agents).

    The CLI shows it in place of a silent spinner; behind the gateway the same events
    become the SSE progress stream. Listeners are keyed by session, so concurrent
    sessions on one App do not see each other's progress.
    """

    def __init__(self, analyst: str) -> None:
        super().__init__(name="progress")
        self.analyst = analyst
        self.listeners: dict[str, Callable[[str], None]] = {}
        self.sessions: dict[str, str] = {}  # root invocation id -> session id

    def subscribe(self, session_id: str, listener: Callable[[str], None]) -> None:
        self.listeners[session_id] = listener

    def unsubscribe(self, session_id: str) -> None:
        self.listeners.pop(session_id, None)

    async def before_run_callback(
        self, *, invocation_context: InvocationContext
    ) -> types.Content | None:
        if is_root(invocation_context):
            self.sessions[invocation_context.invocation_id] = invocation_context.session.id
        return None

    async def after_run_callback(self, *, invocation_context: InvocationContext) -> None:
        if is_root(invocation_context):
            self.sessions.pop(invocation_context.invocation_id, None)

    async def before_tool_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext
    ) -> dict[str, Any] | None:
        root = root_invocation_id(tool_context._invocation_context)
        listener = self.listeners.get(self.sessions.get(root, ""))
        message = progress_message(tool.name, tool_args, self.analyst)
        if listener is not None and message:
            listener(message)
        return None


PROGRESS_MESSAGES = {
    "describe_dataset": "Reading the data catalogue…",
    "set_metric_definition": "Saving your definition…",
    "set_preference": "Saving your preference…",
    "save_report": "Saving the report…",
    "find_reports": "Looking through your reports…",
    "get_report": "Opening the report…",
    "delete_reports": "Finding the reports to delete…",
}
MAX_PROGRESS_DETAIL = 70


def progress_message(tool_name: str, args: dict[str, Any], analyst: str) -> str:
    if tool_name == analyst:
        return f"Analysing: {shorten(str(args.get('question') or 'the data'))}"
    if tool_name == "run_query":
        return f"Querying BigQuery: {shorten(str(args.get('purpose') or 'running SQL'))}"
    return PROGRESS_MESSAGES.get(tool_name, "")


def shorten(text: str) -> str:
    flat = " ".join(redact(text).split())
    return flat if len(flat) <= MAX_PROGRESS_DETAIL else flat[: MAX_PROGRESS_DETAIL - 1] + "…"


def describe_message(message: types.Content) -> dict[str, Any]:
    """Turn attributes for the user's message: a question, or a confirmation answer."""
    for part in message.parts or []:
        if part.function_response is not None:
            response = part.function_response.response or {}
            return {"kind": "confirmation", "confirmed": bool(response.get("confirmed"))}
    text = " ".join(part.text for part in message.parts or [] if part.text)
    return {"kind": "question", "message": redact(text)}

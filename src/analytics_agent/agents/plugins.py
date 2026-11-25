"""ADK plugins, registered once on the Runner and inherited by the AgentTool sub-agent.

No plugin keeps "current" state: everything is keyed by the root invocation id (one
user turn), the invocation id, or the function call id, so concurrent sessions on one
deployed App do not interfere. Nested AgentTool runs record their parent invocation,
which is how a sub-agent's calls are attributed to the user's turn.
"""

import json
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types

from analytics_agent.agents.errors import error_class
from analytics_agent.agents.state import root_invocation_id
from analytics_agent.observability.tracing import Span, Tracer, redact
from analytics_agent.resilience.budget import TurnBudget
from analytics_agent.settings import Settings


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
        self, tracer: Tracer, budget: BudgetPlugin, primary_model: str, analyst: str
    ) -> None:
        super().__init__(name="tracing")
        self.tracer = tracer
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
        self.end_turn(invocation_context, "error", error_class=error_class(error))

    def end_turn(self, ctx: InvocationContext, status: str, **attributes: Any) -> None:
        if not is_root(ctx):
            self.nested_parent.pop(ctx.invocation_id, None)
            return
        turn = self.turns.pop(ctx.invocation_id, None)
        if turn is None:
            return
        self.flush_open_spans(ctx.invocation_id)
        self.unclaimed_analyst_spans.pop(ctx.invocation_id, None)
        budget = self.budget.budgets.get(ctx.invocation_id)
        counters = budget.snapshot() if budget else {}
        self.tracer.finish(turn, status, **counters, **attributes)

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
        self.tracer.finish(
            span,
            "error" if llm_response.error_code else "ok",
            model_version=answered_by,
            fallback=bool(answered_by) and self.primary_model not in answered_by,
            tokens_in=usage.prompt_token_count if usage else None,
            tokens_out=usage.candidates_token_count if usage else None,
            finish_reason=str(llm_response.finish_reason) if llm_response.finish_reason else None,
        )
        return None

    async def on_model_error_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest, error: Exception
    ) -> LlmResponse | None:
        ctx = callback_context._invocation_context
        span = self.model_spans.pop((ctx.invocation_id, callback_context.agent_name), None)
        if span is not None:
            self.tracer.finish(span, "error", error_class="llm_error", error=type(error).__name__)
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
        self.finish_tool(tool_context, "error" if failed else "ok", code)
        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> dict[str, Any] | None:
        self.finish_tool(tool_context, "error", type(error).__name__)
        return None

    def finish_tool(self, tool_context: ToolContext, status: str, code: Any) -> None:
        span = self.tracer.open_tool_spans.pop(tool_context.function_call_id or "", None)
        if span is not None:
            self.tracer.finish(span, status, code=code)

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


def describe_message(message: types.Content) -> dict[str, Any]:
    """Turn attributes for the user's message: a question, or a confirmation answer."""
    for part in message.parts or []:
        if part.function_response is not None:
            response = part.function_response.response or {}
            return {"kind": "confirmation", "confirmed": bool(response.get("confirmed"))}
    text = " ".join(part.text for part in message.parts or [] if part.text)
    return {"kind": "question", "message": redact(text)}

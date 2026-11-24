"""ADK plugins. Registered on the Runner, so they also run inside the AgentTool sub-agent."""

import json
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext

from analytics_agent.observability.tracing import Span, Tracer, redact
from analytics_agent.resilience.budget import TurnBudget


class BudgetPlugin(BasePlugin):
    """Enforces per-turn tool and SQL-correction budgets before a tool runs."""

    def __init__(self, budget: TurnBudget) -> None:
        super().__init__(name="turn_budget")
        self.budget = budget

    async def before_tool_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext
    ) -> dict[str, Any] | None:
        refusal = self.budget.admit(tool.name)
        if refusal is None:
            return None  # run the tool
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
        self.budget.record(tool.name, ok=ok)
        return None


class TracingPlugin(BasePlugin):
    """Writes llm_call and tool spans for every agent, including the AgentTool sub-agent.

    Registered first and always returns None, so it sees every call, including ones
    another plugin (e.g. the budget) short-circuits.
    """

    def __init__(self, tracer: Tracer, primary_model: str, analyst_name: str) -> None:
        super().__init__(name="tracing")
        self.tracer = tracer
        self.primary_model = primary_model
        self.analyst_name = analyst_name
        self.model_spans: dict[tuple[str, str], Span] = {}
        self.tool_spans: dict[str, Span] = {}
        self.analyst_span_id: str | None = None

    def parent_for(self, agent_name: str) -> str | None:
        return self.analyst_span_id if agent_name == self.analyst_name else None

    # --- Model ---------------------------------------------------------------------

    async def before_model_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest
    ) -> LlmResponse | None:
        key = (callback_context.invocation_id, callback_context.agent_name)
        self.model_spans[key] = self.tracer.start_span(
            "llm_call",
            parent_id=self.parent_for(callback_context.agent_name),
            agent=callback_context.agent_name,
            model=llm_request.model,
        )
        return None

    async def after_model_callback(
        self, *, callback_context: CallbackContext, llm_response: LlmResponse
    ) -> LlmResponse | None:
        span = self.model_spans.pop(
            (callback_context.invocation_id, callback_context.agent_name), None
        )
        if span is None:
            return None
        usage = llm_response.usage_metadata
        answered_by = llm_response.model_version or ""
        self.tracer.finish(
            span,
            status="error" if llm_response.error_code else "ok",
            model_version=answered_by,
            fallback=bool(answered_by) and self.primary_model not in answered_by,
            tokens_in=usage.prompt_token_count if usage else None,
            tokens_out=usage.candidates_token_count if usage else None,
            finish_reason=str(llm_response.finish_reason) if llm_response.finish_reason else None,
            error_code=llm_response.error_code,
        )
        return None

    async def on_model_error_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest, error: Exception
    ) -> LlmResponse | None:
        span = self.model_spans.pop(
            (callback_context.invocation_id, callback_context.agent_name), None
        )
        if span is not None:
            self.tracer.finish(
                span, status="error", error_class="llm_error", error=type(error).__name__
            )
        return None

    # --- Tools ---------------------------------------------------------------------

    async def before_tool_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext
    ) -> dict[str, Any] | None:
        span = self.tracer.start_span(
            f"tool:{tool.name}",
            parent_id=self.parent_for(tool_context.agent_name),
            args=redact(json.dumps(tool_args, default=str, ensure_ascii=False)),
        )
        self.tool_spans[tool_context.function_call_id or span.span_id] = span
        self.tracer.active_tool_span_id = span.span_id
        if tool.name == self.analyst_name:
            self.analyst_span_id = span.span_id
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
        self.finish_tool(tool, tool_context, status="error" if failed else "ok", code=code)
        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> dict[str, Any] | None:
        self.finish_tool(tool, tool_context, status="error", code=type(error).__name__)
        return None

    def finish_tool(
        self, tool: BaseTool, tool_context: ToolContext, status: str, code: Any
    ) -> None:
        span = self.tool_spans.pop(tool_context.function_call_id or "", None)
        if span is not None:
            self.tracer.finish(span, status=status, code=code)
        if tool.name == self.analyst_name:
            self.analyst_span_id = None
        self.tracer.active_tool_span_id = None

    def flush_open_spans(self) -> None:
        """Close spans whose end callback never fired (e.g. a short-circuited tool)."""
        for span in [*self.model_spans.values(), *self.tool_spans.values()]:
            self.tracer.finish(span, status="error", code="unfinished")
        self.model_spans.clear()
        self.tool_spans.clear()
        self.analyst_span_id = None

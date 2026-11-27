"""Orchestrator agent: dialogue, intent clarification, reports, metric definitions."""

import json
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.models import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.tools.agent_tool import AgentTool
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types

from analytics_agent.agents.analyst import ANALYST_NAME, build_analyst
from analytics_agent.agents.answer import finalize_answer
from analytics_agent.agents.deps import AgentDeps
from analytics_agent.agents.plugins import analyst_summary
from analytics_agent.agents.prompts import orchestrator_instruction
from analytics_agent.agents.state import record_definitions, root_invocation_id
from analytics_agent.agents.tools import build_orchestrator_tools

ORCHESTRATOR_NAME = "orchestrator"


def build_orchestrator(deps: AgentDeps, model: BaseLlm) -> LlmAgent:
    def instruction(ctx: ReadonlyContext) -> str:
        return orchestrator_instruction(deps, ctx)

    def collect_definitions(
        tool: BaseTool, args: dict[str, Any], tool_context: ToolContext, tool_response: Any
    ) -> dict[str, Any] | None:
        """Remember which metric definitions the analyst applied in this turn."""
        if (
            tool.name == ANALYST_NAME
            and analyst_summary(tool_response).get("analyst_status") != "failed"
        ):  # a refused or failed analysis applied no definition
            used = metrics_used(tool_response) or list(args.get("metrics") or [])
            record_definitions(tool_context.state, tool_context.function_call_id, used)
        return None

    def finalize(
        callback_context: CallbackContext, llm_response: LlmResponse
    ) -> LlmResponse | None:
        """Append the definitions footer to the final answer and check its figures."""
        content = llm_response.content
        if llm_response.partial or content is None or not content.parts:
            return None
        if any(part.function_call for part in content.parts):
            return None  # not the final answer yet
        text = "".join(part.text or "" for part in content.parts if not part.thought)
        if not text.strip():
            return None
        final = finalize_answer(
            deps,
            text,
            callback_context.state.to_dict(),
            root_invocation_id(callback_context._invocation_context),
        )
        return llm_response.model_copy(
            update={"content": types.Content(role=content.role, parts=[types.Part(text=final)])}
        )

    analyst = AgentTool(agent=build_analyst(deps, model), include_plugins=True)
    return LlmAgent(
        name=ORCHESTRATOR_NAME,
        description="Executive-facing analytics assistant.",
        model=model,
        instruction=instruction,
        tools=[analyst, *build_orchestrator_tools(deps)],
        after_tool_callback=collect_definitions,
        after_model_callback=finalize,
    )


def metrics_used(tool_response: Any) -> list[str]:
    """metrics_used from an AnalysisResult, whether ADK hands it over as a dict or JSON."""
    if isinstance(tool_response, str):
        try:
            tool_response = json.loads(tool_response)
        except json.JSONDecodeError:
            return []
    if isinstance(tool_response, dict):
        result = tool_response.get("result", tool_response)
        if isinstance(result, str):
            return metrics_used(result) if result.strip().startswith("{") else []
        if isinstance(result, dict):
            return [str(m) for m in result.get("metrics_used") or []]
    return []

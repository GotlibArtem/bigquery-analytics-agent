"""Data Analyst agent: text-to-SQL with bounded self-correction and a typed result.

A separate agent behind an AgentTool for context isolation: failed SQL, retries and raw
rows stay in its short-lived nested session; the orchestrator only sees AnalysisResult.
"""

from typing import Any

from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.models import BaseLlm
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext

from analytics_agent.agents.deps import AgentDeps
from analytics_agent.agents.prompts import analyst_instruction
from analytics_agent.agents.schemas import AnalysisRequest, AnalysisResult
from analytics_agent.agents.state import run_queries
from analytics_agent.agents.tools import build_analyst_tools

ANALYST_NAME = "data_analyst"
RETURN_RESULT = "set_model_response"  # ADK's tool for an answer with an output schema


def build_analyst(deps: AgentDeps, model: BaseLlm) -> LlmAgent:
    def instruction(ctx: ReadonlyContext) -> str:
        return analyst_instruction(deps, ctx)

    def attach_table(
        tool: BaseTool, args: dict[str, Any], tool_context: ToolContext
    ) -> dict[str, Any] | None:
        """Put the rows of the query the analyst names into its result, in code.

        The model does not retype the table: that saves output tokens, the most expensive
        ones, and a digit cannot be mistyped on the way.
        """
        if tool.name != RETURN_RESULT:
            return None
        queries = run_queries(tool_context.state, tool_context._invocation_context.invocation_id)
        choice = args.get("table_query")
        index = choice - 1 if isinstance(choice, int) and 0 < choice <= len(queries) else -1
        chosen = queries[index] if queries else {}
        # The totals go with the table: whoever writes the answer has nothing to add up.
        parts = [chosen.get("table", ""), chosen.get("totals", "")]
        args["table_markdown"] = "\n\n".join(part for part in parts if part)
        return None

    return LlmAgent(
        name=ANALYST_NAME,
        description=(
            "Answers one data question about sales, products, orders or customers by "
            "querying the database, and returns the finding and a table of the key numbers."
        ),
        model=model,
        instruction=instruction,
        tools=list(build_analyst_tools(deps)),
        input_schema=AnalysisRequest,
        output_schema=AnalysisResult,
        before_tool_callback=attach_table,
    )

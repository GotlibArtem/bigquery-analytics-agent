"""Data Analyst agent: text-to-SQL with bounded self-correction and a typed result.

A separate agent behind an AgentTool for context isolation: failed SQL, retries and raw
rows stay in its short-lived nested session; the orchestrator only sees AnalysisResult.
"""

from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.models import BaseLlm

from analytics_agent.agents.deps import AgentDeps
from analytics_agent.agents.prompts import analyst_instruction
from analytics_agent.agents.schemas import AnalysisRequest, AnalysisResult
from analytics_agent.agents.tools import build_analyst_tools

ANALYST_NAME = "data_analyst"


def build_analyst(deps: AgentDeps, model: BaseLlm) -> LlmAgent:
    def instruction(ctx: ReadonlyContext) -> str:
        return analyst_instruction(deps, ctx)

    return LlmAgent(
        name=ANALYST_NAME,
        description=(
            "Answers one data question about sales, products, orders or customers by "
            "querying the database, and returns the finding, a table and the SQL used."
        ),
        model=model,
        instruction=instruction,
        tools=list(build_analyst_tools(deps)),
        input_schema=AnalysisRequest,
        output_schema=AnalysisResult,
    )

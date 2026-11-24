"""Data Analyst agent: text-to-SQL with bounded self-correction, compact structured result.

A separate agent (wrapped as an AgentTool) for context isolation: schemas, failed SQL and
raw rows stay in its own short-lived context instead of the main conversation.
"""

from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.models import BaseLlm

from analytics_agent.agents.prompts import analyst_instruction
from analytics_agent.agents.session import AgentSession
from analytics_agent.agents.tools import build_analyst_tools

ANALYST_NAME = "data_analyst"


def build_analyst(session: AgentSession, model: BaseLlm) -> LlmAgent:
    def instruction(_: ReadonlyContext) -> str:
        return analyst_instruction(session)  # re-rendered per call: picks up metric overrides

    return LlmAgent(
        name=ANALYST_NAME,
        description=(
            "Answers one data question about sales, products, orders or customers by "
            "querying the database. Input: a precise, self-contained analysis request."
        ),
        model=model,
        instruction=instruction,
        tools=list(build_analyst_tools(session)),
    )

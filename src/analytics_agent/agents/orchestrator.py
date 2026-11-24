"""Orchestrator agent: dialogue, intent clarification, reports, metric definitions."""

from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.models import BaseLlm
from google.adk.tools.agent_tool import AgentTool

from analytics_agent.agents.analyst import build_analyst
from analytics_agent.agents.prompts import orchestrator_instruction
from analytics_agent.agents.session import AgentSession
from analytics_agent.agents.tools import build_orchestrator_tools

ORCHESTRATOR_NAME = "orchestrator"


def build_orchestrator(session: AgentSession, model: BaseLlm) -> LlmAgent:
    def instruction(_: ReadonlyContext) -> str:
        return orchestrator_instruction(session)

    analyst = AgentTool(agent=build_analyst(session, model), include_plugins=True)
    return LlmAgent(
        name=ORCHESTRATOR_NAME,
        description="Executive-facing analytics assistant.",
        model=model,
        instruction=instruction,
        tools=[analyst, *build_orchestrator_tools(session)],
    )

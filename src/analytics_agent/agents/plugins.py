"""ADK plugins. Registered on the Runner, so they also run inside the AgentTool sub-agent."""

from typing import Any

from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext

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

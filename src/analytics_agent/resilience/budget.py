"""Per-turn budgets: SQL self-corrections and total tool calls.

Bounded autonomy: a confused agent must stop and explain instead of looping, burning
quota (free-tier Gemini limits are tight) and the user's patience.
"""

from dataclasses import dataclass

SQL_TOOL = "run_query"


@dataclass
class TurnBudget:
    max_tool_calls: int
    max_sql_failures: int
    tool_calls: int = 0
    sql_failures: int = 0
    exhausted_events: int = 0  # how many calls were refused this turn (for metrics)

    def reset(self) -> None:
        self.tool_calls = 0
        self.sql_failures = 0
        self.exhausted_events = 0

    def admit(self, tool_name: str) -> str | None:
        """Count the call. Returns a refusal message if the budget is exhausted, else None."""
        if self.tool_calls >= self.max_tool_calls:
            self.exhausted_events += 1
            return (
                f"Tool budget for this question is used up ({self.max_tool_calls} calls). "
                "Stop calling tools and answer with what you have, saying what is missing."
            )
        if tool_name == SQL_TOOL and self.sql_failures >= self.max_sql_failures:
            self.exhausted_events += 1
            return (
                f"The query failed {self.sql_failures} times. Stop retrying and explain to the "
                "user what you tried and what went wrong, in plain language."
            )
        self.tool_calls += 1
        return None

    def record(self, tool_name: str, ok: bool) -> None:
        if tool_name == SQL_TOOL and not ok:
            self.sql_failures += 1

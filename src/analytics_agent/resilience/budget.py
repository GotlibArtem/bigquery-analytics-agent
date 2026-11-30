"""Per-turn budgets: LLM calls, tool calls, analyses and SQL self-corrections.

Bounded autonomy: a confused agent must stop and explain instead of looping, burning
model requests and the user's patience.
LLM calls are the scarce resource, so once their budget is spent every further tool call
is refused and the model has to answer with what it has.
"""

from dataclasses import dataclass

SQL_TOOL = "run_query"
ANALYST_TOOL = "data_analyst"
# ADK's structured-output tool: the analyst's final answer must always get through.
EXEMPT_TOOLS = frozenset({"set_model_response"})


@dataclass
class TurnBudget:
    max_llm_calls: int
    max_tool_calls: int
    max_sql_failures: int
    max_analyst_calls: int = 3
    llm_calls: int = 0
    analyst_calls: int = 0
    tool_calls: int = 0
    sql_failures: int = 0
    refusals: int = 0

    def admit_llm(self) -> None:
        self.llm_calls += 1

    @property
    def wrapping_up(self) -> bool:
        return self.llm_calls >= self.max_llm_calls

    def admit(self, tool_name: str) -> str | None:
        """Count the call. Returns a refusal message if a budget is spent, else None."""
        if tool_name in EXEMPT_TOOLS:
            return None
        refusal = self.refusal_for(tool_name)
        if refusal:
            self.refusals += 1
            return refusal
        self.tool_calls += 1
        self.analyst_calls += 1 if tool_name == ANALYST_TOOL else 0
        return None

    def refusal_for(self, tool_name: str) -> str | None:
        if self.wrapping_up or self.tool_calls >= self.max_tool_calls:
            return (
                "The processing budget for this question is used up. Do not call more "
                "tools: answer now with what you have and say what is missing."
            )
        if tool_name == ANALYST_TOOL and self.analyst_calls >= self.max_analyst_calls:
            # Each analysis is two or more model calls: the dearest thing a turn can do.
            return (
                f"This question already used {self.analyst_calls} analyses, the most "
                "allowed. Do not request more: write the answer from the results you have."
            )
        if tool_name == SQL_TOOL and self.sql_failures >= self.max_sql_failures:
            return (
                f"The query failed {self.sql_failures} times. Stop retrying and explain in "
                "plain language what you tried and what went wrong."
            )
        return None

    def record(self, tool_name: str, ok: bool) -> None:
        if tool_name == SQL_TOOL and not ok:
            self.sql_failures += 1

    def snapshot(self) -> dict[str, int]:
        return {
            "llm_calls": self.llm_calls,
            "tool_calls": self.tool_calls,
            "sql_failures": self.sql_failures,
            "budget_refusals": self.refusals,
        }

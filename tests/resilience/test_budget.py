from analytics_agent.resilience.budget import SQL_TOOL, TurnBudget


def test_admit_within_budget_counts_calls() -> None:
    budget = TurnBudget(max_tool_calls=3, max_sql_failures=2)

    assert budget.admit("get_schema") is None
    assert budget.admit(SQL_TOOL) is None
    assert budget.tool_calls == 2


def test_admit_over_tool_budget_refuses() -> None:
    budget = TurnBudget(max_tool_calls=2, max_sql_failures=5)
    budget.admit("a")
    budget.admit("b")

    refusal = budget.admit("c")

    assert refusal is not None
    assert "answer with what you have" in refusal
    assert budget.exhausted_events == 1


def test_admit_after_max_sql_failures_refuses_only_sql() -> None:
    budget = TurnBudget(max_tool_calls=10, max_sql_failures=2)
    for _ in range(2):
        budget.admit(SQL_TOOL)
        budget.record(SQL_TOOL, ok=False)

    assert budget.admit(SQL_TOOL) is not None
    assert budget.admit("get_schema") is None


def test_successful_queries_do_not_consume_correction_budget() -> None:
    budget = TurnBudget(max_tool_calls=10, max_sql_failures=1)
    budget.admit(SQL_TOOL)
    budget.record(SQL_TOOL, ok=True)

    assert budget.admit(SQL_TOOL) is None


def test_reset_starts_a_fresh_turn() -> None:
    budget = TurnBudget(max_tool_calls=1, max_sql_failures=1)
    budget.admit(SQL_TOOL)
    budget.record(SQL_TOOL, ok=False)

    budget.reset()

    assert budget.admit(SQL_TOOL) is None

import pytest

from analytics_agent.resilience.budget import SQL_TOOL, TurnBudget


@pytest.fixture
def budget() -> TurnBudget:
    return TurnBudget(max_llm_calls=4, max_tool_calls=3, max_sql_failures=2)


def test_admit_within_budget_counts_calls(budget: TurnBudget) -> None:
    assert budget.admit("describe_dataset") is None
    assert budget.admit(SQL_TOOL) is None
    assert budget.tool_calls == 2


def test_admit_over_tool_budget_refuses(budget: TurnBudget) -> None:
    for name in ("a", "b", "c"):
        budget.admit(name)

    refusal = budget.admit("d")

    assert refusal is not None
    assert "answer now" in refusal
    assert budget.refusals == 1


def test_llm_budget_spent_refuses_tools_but_not_final_answer(budget: TurnBudget) -> None:
    for _ in range(4):
        budget.admit_llm()

    assert budget.wrapping_up
    assert budget.admit(SQL_TOOL) is not None
    assert budget.admit("set_model_response") is None


def test_admit_after_max_sql_failures_refuses_only_sql(budget: TurnBudget) -> None:
    for _ in range(2):
        budget.admit(SQL_TOOL)
        budget.record(SQL_TOOL, ok=False)

    assert budget.admit(SQL_TOOL) is not None
    assert budget.admit("describe_dataset") is None


def test_successful_queries_do_not_consume_correction_budget(budget: TurnBudget) -> None:
    budget.admit(SQL_TOOL)
    budget.record(SQL_TOOL, ok=True)

    assert budget.admit(SQL_TOOL) is None
    assert budget.snapshot()["sql_failures"] == 0


def test_admit_refuses_a_fourth_analysis_but_not_other_tools() -> None:
    budget = TurnBudget(max_llm_calls=12, max_tool_calls=14, max_sql_failures=3)
    for _ in range(3):
        assert budget.admit("data_analyst") is None

    refusal = budget.admit("data_analyst")

    assert refusal is not None and "already used 3 analyses" in refusal
    assert budget.admit("run_query") is None

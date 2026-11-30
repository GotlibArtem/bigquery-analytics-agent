from analytics_agent.agents.answer import finalize_answer
from analytics_agent.agents.deps import AgentDeps
from analytics_agent.agents.tools import run_query_core
from tests.agents.conftest import LEVIS_SQL
from tests.agents.test_tools import env_for

BY_STATE_SQL = "SELECT state, COUNT(DISTINCT customer_key) AS buyers FROM customers GROUP BY state"


def test_finalize_answer_query_about_customer_groups_says_small_groups_are_left_out(
    deps: AgentDeps,
) -> None:
    env = env_for(deps, user_id="ceo")
    assert run_query_core(env, BY_STATE_SQL, "buyers by state")["status"] == "ok"

    # The model wrote nothing about it: the note must not depend on the model.
    final = finalize_answer(deps, "Most buyers are in California.", env.state, "turn-1")

    assert "Groups of fewer than 5 customers are left out" in final


def test_finalize_answer_model_already_said_it_does_not_repeat_the_note(deps: AgentDeps) -> None:
    env = env_for(deps, user_id="ceo")
    run_query_core(env, BY_STATE_SQL, "buyers by state")
    text = "Most buyers are in California. Groups with fewer than 5 customers were left out."

    final = finalize_answer(deps, text, env.state, "turn-1")

    assert final.count("fewer than 5 customers") == 1


def test_finalize_answer_query_without_customer_attributes_gets_no_note(deps: AgentDeps) -> None:
    env = env_for(deps)
    run_query_core(env, LEVIS_SQL, "revenue")

    final = finalize_answer(deps, "Levi's made $6,212.85.", env.state, "turn-1")

    assert "left out" not in final


def test_finalize_answer_group_size_mentioned_in_another_sense_still_gets_the_note(
    deps: AgentDeps,
) -> None:
    env = env_for(deps, user_id="ceo")
    run_query_core(env, BY_STATE_SQL, "buyers by state")
    text = "Fewer than 20 customers bought it in Ohio."

    final = finalize_answer(deps, text, env.state, "turn-1")

    assert "Groups of fewer than 5 customers are left out" in final

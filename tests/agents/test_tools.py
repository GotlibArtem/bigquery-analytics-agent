"""Tool cores over a ToolEnv: identity from the invocation, state in ADK session state,
errors as data, and the two-phase delete with a confirmation rendered from the database.

BigQuery is an external boundary and is faked; guard, reports, metrics and state are real.
"""

from typing import Any

import pytest
from google.adk.tools.tool_confirmation import ToolConfirmation

from analytics_agent.agents.answer import finalize_answer
from analytics_agent.agents.deletion import delete_reports_core
from analytics_agent.agents.deps import AgentDeps
from analytics_agent.agents.orchestrator import metrics_used
from analytics_agent.agents.state import (
    DEFINITIONS_PREFIX,
    METRIC_OVERRIDES,
    REPORTED_AT,
    ToolEnv,
    all_queries,
)
from analytics_agent.agents.tools import (
    describe_dataset_core,
    run_query_core,
    save_report_core,
    set_metric_definition_core,
    set_preference_core,
)
from analytics_agent.data.bq_client import QueryResult
from analytics_agent.data.exceptions import QueryInvalidError
from analytics_agent.guard.sql_guard import GuardedQuery
from analytics_agent.observability.tracing import load_spans
from tests.agents.conftest import LEVIS_SQL, FakeBigQuery


def env_for(deps: AgentDeps, user_id: str = "apparel_manager", **kwargs: Any) -> ToolEnv:
    return ToolEnv(
        deps=deps,
        user_id=user_id,
        session_id=kwargs.get("session_id", "s1"),
        invocation_id=kwargs.get("invocation_id", "turn-1"),
        state=kwargs.get("state", {}),
    )


class ConfirmationRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, hint: str, payload: dict[str, Any]) -> None:
        self.calls.append((hint, payload))


# --- run_query -----------------------------------------------------------------------


def test_run_query_scope_comes_from_user_id(deps: AgentDeps) -> None:
    result = run_query_core(env_for(deps), "SELECT brand FROM products GROUP BY brand", "brands")

    assert result["status"] == "ok"
    assert deps.bigquery.queries[-1].brands == ("Calvin Klein", "Levi's")  # type: ignore[attr-defined]


def test_run_query_records_query_and_numbers_in_state(deps: AgentDeps) -> None:
    env = env_for(deps)

    run_query_core(env, LEVIS_SQL, "revenue")

    [entry] = all_queries(env.state)
    assert entry["sql"] == LEVIS_SQL
    assert entry["invocation_id"] == "turn-1"
    assert entry["numbers"] == {"revenue": [6212.85]}


@pytest.mark.parametrize(
    ("sql", "code"),
    [
        ("SELECT email FROM customers", "ForbiddenColumnError"),
        ("SELECT COUNT(*) AS n FROM products WHERE brand = 'Columbia'", "OutOfScopeBrandError"),
        ("SELECT customer_key, age FROM customers", "CustomerLevelDataError"),
    ],
)
def test_run_query_guard_rejection_is_data_and_never_runs(
    deps: AgentDeps, sql: str, code: str
) -> None:
    env = env_for(deps)

    result = run_query_core(env, sql, "attempt")

    assert result["status"] == "error"
    assert result["code"] == code
    assert deps.bigquery.queries == []  # type: ignore[attr-defined]
    assert all_queries(env.state) == []
    guard_spans = [s for s in load_spans(deps.tracer.path) if s["name"] == "sql_guard"]
    assert guard_spans[-1]["attributes"]["decision"] == "rejected"


def test_run_query_empty_result_hints_to_check_filters(deps: AgentDeps) -> None:
    deps.bigquery = FakeBigQuery(rows=[])  # type: ignore[assignment]

    result = run_query_core(env_for(deps), "SELECT id FROM products LIMIT 1", "probe")

    assert result["row_count"] == 0
    assert "Check the filters" in result["hint"]


def test_run_query_failed_at_run_time_traces_the_kind_and_position_without_the_value(
    deps: AgentDeps,
) -> None:
    class FailingBigQuery(FakeBigQuery):
        def run(self, query: GuardedQuery, labels: dict[str, str]) -> QueryResult:
            error = QueryInvalidError("BigQuery rejected the query while running it.")
            error.reason = "Bad int64 value at [3:7] (the value BigQuery quoted is withheld)"
            raise error

    deps.bigquery = FailingBigQuery()  # type: ignore[assignment]

    result = run_query_core(env_for(deps), LEVIS_SQL, "revenue")

    assert result == {
        "status": "error",
        "code": "QueryInvalidError",
        "detail": "BigQuery rejected the query while running it.",
    }
    [span] = [s for s in load_spans(deps.tracer.path) if s["name"] == "bigquery"]
    assert span["status"] == "error"
    assert span["attributes"]["reason"].startswith("Bad int64 value at [3:7]")


def test_run_query_rejected_before_running_traces_the_message_the_model_got(
    deps: AgentDeps,
) -> None:
    class FailingBigQuery(FakeBigQuery):
        def run(self, query: GuardedQuery, labels: dict[str, str]) -> QueryResult:
            raise QueryInvalidError("BigQuery rejected the query: Unrecognized name: revenu")

    deps.bigquery = FailingBigQuery()  # type: ignore[assignment]

    result = run_query_core(env_for(deps), LEVIS_SQL, "revenue")

    [span] = [s for s in load_spans(deps.tracer.path) if s["name"] == "bigquery"]
    assert span["attributes"]["reason"] == result["detail"]


def test_run_query_returns_change_between_totals_of_one_measure(deps: AgentDeps) -> None:
    deps.bigquery = FakeBigQuery(  # type: ignore[assignment]
        rows=[
            {"brand": "A", "revenue_prev": 100.0, "revenue": 150.0, "revenue_change_pct": 50.0},
            {"brand": "B", "revenue_prev": 300.0, "revenue": 330.0, "revenue_change_pct": 10.0},
        ]
    )

    result = run_query_core(env_for(deps), "SELECT brand FROM products GROUP BY brand", "q")

    # 480 against 400: not the average of the two brands' percentages.
    assert result["total_changes"] == {
        "revenue_prev -> revenue": {"change": 80.0, "change_pct": 20.0}
    }


def test_run_query_returns_column_sums_computed_in_code(deps: AgentDeps) -> None:
    deps.bigquery = FakeBigQuery(  # type: ignore[assignment]
        rows=[{"brand": "A", "revenue": 10.5}, {"brand": "B", "revenue": 4.25}]
    )

    result = run_query_core(env_for(deps), "SELECT brand FROM products GROUP BY brand", "q")

    assert result["column_sums"] == {"revenue": 14.75}


def test_run_query_identical_query_in_same_turn_is_not_rerun(deps: AgentDeps) -> None:
    env = env_for(deps)
    run_query_core(env, LEVIS_SQL, "revenue")

    again = run_query_core(env, LEVIS_SQL.lower() + " ;", "revenue again")

    assert again["status"] == "duplicate"
    assert len(deps.bigquery.queries) == 1  # type: ignore[attr-defined]


def test_run_query_same_query_in_a_later_turn_runs_again(deps: AgentDeps) -> None:
    state: dict[str, object] = {}
    run_query_core(env_for(deps, state=state), LEVIS_SQL, "revenue")

    later = run_query_core(env_for(deps, state=state, invocation_id="turn-2"), LEVIS_SQL, "x")

    assert later["status"] == "ok"


# --- Orchestrator tools --------------------------------------------------------------


def test_describe_dataset_reports_scope_bounds_and_no_pii(deps: AgentDeps) -> None:
    result = describe_dataset_core(env_for(deps))

    assert result["brand_scope"] == ["Calvin Klein", "Levi's"]
    assert result["data_range"] == "2019-01-01 to 2026-11-25 (UTC)"
    assert {"email", "city"}.isdisjoint(result["tables"]["customers"]["columns"])


def test_set_metric_definition_persists_in_user_state(deps: AgentDeps) -> None:
    env = env_for(deps)

    result = set_metric_definition_core(env, "Revenue", "Include returned items")

    assert result["status"] == "ok"
    assert env.state[METRIC_OVERRIDES] == {"revenue": "Include returned items"}


def test_set_metric_definition_unknown_metric_is_error(deps: AgentDeps) -> None:
    result = set_metric_definition_core(env_for(deps), "profit", "x")

    assert result["code"] == "UnknownMetricError"


def test_save_report_tags_entities_from_executed_sql(deps: AgentDeps) -> None:
    env = env_for(deps)
    run_query_core(env, LEVIS_SQL, "revenue")

    first = save_report_core(env, "Levi's revenue", "Findings.")
    second = save_report_core(env, "Notes", "No new analysis.")

    assert first["tagged_entities"] == ["brand: Levi's"]
    assert env.state[REPORTED_AT] == all_queries(env.state)[0]["at"]
    assert second["tagged_entities"] == []  # nothing ran since the last report


# --- Delete: two phases split by the human confirmation ------------------------------


def save(deps: AgentDeps, title: str, user_id: str = "apparel_manager") -> None:
    env = env_for(deps, user_id=user_id)
    run_query_core(env, LEVIS_SQL, "revenue")
    save_report_core(env, title, "Findings.")


def test_delete_phase_one_asks_with_list_rendered_from_database(deps: AgentDeps) -> None:
    save(deps, "Levi's revenue")
    ask = ConfirmationRecorder()

    result = delete_reports_core(env_for(deps), {"entity": "Levi's"}, None, ask)

    [(hint, payload)] = ask.calls
    assert result["status"] == "awaiting_user_confirmation"
    assert "Delete 1 report?" in hint
    assert "Levi's revenue" in hint
    assert "tagged brand: Levi's" in hint
    assert payload["plan_id"]
    assert len(find_titles(deps)) == 1  # nothing deleted yet


def test_delete_asked_again_in_the_same_turn_does_not_prompt_twice(deps: AgentDeps) -> None:
    save(deps, "Levi's revenue")
    ask = ConfirmationRecorder()
    env = env_for(deps)

    delete_reports_core(env, {"entity": "Levi's"}, None, ask)
    again = delete_reports_core(env, {"all_reports": True}, None, ask)

    assert len(ask.calls) == 1
    assert again["status"] == "awaiting_user_confirmation"
    assert "already awaiting" in again["detail"]


def test_delete_phase_two_confirmed_deletes(deps: AgentDeps) -> None:
    save(deps, "Levi's revenue")
    ask = ConfirmationRecorder()
    delete_reports_core(env_for(deps), {"entity": "Levi's"}, None, ask)
    confirmation = ToolConfirmation(confirmed=True, payload=ask.calls[0][1])

    result = delete_reports_core(env_for(deps), {"entity": "Levi's"}, confirmation, ask)

    assert result["status"] == "ok"
    assert result["deleted"] == ["Levi's revenue"]
    assert find_titles(deps) == []


def test_delete_phase_two_declined_deletes_nothing(deps: AgentDeps) -> None:
    save(deps, "Levi's revenue")
    ask = ConfirmationRecorder()
    delete_reports_core(env_for(deps), {"entity": "Levi's"}, None, ask)
    confirmation = ToolConfirmation(confirmed=False, payload=ask.calls[0][1])

    result = delete_reports_core(env_for(deps), {"entity": "Levi's"}, confirmation, ask)

    assert result["status"] == "cancelled"
    assert find_titles(deps) == ["Levi's revenue"]


def test_delete_plan_cannot_be_confirmed_by_another_user(deps: AgentDeps) -> None:
    save(deps, "Levi's revenue")
    ask = ConfirmationRecorder()
    delete_reports_core(env_for(deps), {"entity": "Levi's"}, None, ask)
    confirmation = ToolConfirmation(confirmed=True, payload=ask.calls[0][1])

    result = delete_reports_core(env_for(deps, user_id="ceo"), {}, confirmation, ask)

    assert result["code"] == "PlanNotFoundError"
    assert find_titles(deps) == ["Levi's revenue"]


def test_delete_without_criteria_is_rejected_before_asking(deps: AgentDeps) -> None:
    ask = ConfirmationRecorder()

    result = delete_reports_core(env_for(deps), {}, None, ask)

    assert result["code"] == "InvalidCriteria"
    assert ask.calls == []


def find_titles(deps: AgentDeps) -> list[str]:
    from analytics_agent.agents.tools import find_reports_core

    reports = find_reports_core(env_for(deps), None, False)["reports"]
    return [report["title"] for report in reports]


# --- Answer finalization -------------------------------------------------------------


def test_finalize_answer_appends_definitions_footer_from_code(deps: AgentDeps) -> None:
    state = {f"{DEFINITIONS_PREFIX}call-1": ["revenue"]}
    text = "Levi's made $6,212.85.\n\nDefinitions used: revenue is all sales."

    final = finalize_answer(deps, text, state, "turn-1")

    assert final.startswith("Levi's made $6,212.85.\n\nDefinitions used: **revenue**: Sum of")
    assert "revenue is all sales" not in final


def test_finalize_answer_scrubs_pii_inside_the_app_and_traces_it(deps: AgentDeps) -> None:
    final = finalize_answer(deps, "Write to jane.doe@example.com about it.", {}, "turn-1")

    assert "jane.doe@example.com" not in final
    assert "[REDACTED_EMAIL]" in final
    spans = [s for s in load_spans(deps.tracer.path) if s["trace_id"] == "turn-1"]
    assert [(s["name"], s["attributes"]["pii_redactions"]) for s in spans] == [("output_guard", 1)]


def test_finalize_answer_flags_ungrounded_figures_in_trace(deps: AgentDeps) -> None:
    env = env_for(deps)
    run_query_core(env, LEVIS_SQL, "revenue")

    final = finalize_answer(deps, "Levi's made $9,999.99.", env.state, "turn-1")

    assert "Not verified against the query results" in final
    assert "$9,999.99" in final.split("Not verified")[1]
    [check] = [s for s in load_spans(deps.tracer.path) if s["name"] == "grounding_check"]
    assert check["attributes"]["ungrounded"] == ["$9,999.99"]


@pytest.mark.parametrize(
    "response",
    [
        {"status": "ok", "metrics_used": ["revenue"]},
        {"result": {"metrics_used": ["revenue"]}},
        '{"metrics_used": ["revenue"]}',
    ],
    ids=["dict", "wrapped", "json"],
)
def test_metrics_used_reads_analysis_result_shapes(response: Any) -> None:
    assert metrics_used(response) == ["revenue"]


def test_finalize_answer_keeps_body_that_mentions_definitions_used(deps: AgentDeps) -> None:
    text = (
        "## Executive summary\nRevenue grew.\n\nThe definitions used here follow finance "
        "policy.\n\n## Action items\n1. Audit returns."
    )

    final = finalize_answer(deps, text, {}, "turn-1")

    assert final == text


def test_finalize_answer_strips_model_footer_with_bullets(deps: AgentDeps) -> None:
    text = "Revenue grew.\n\n**Definitions used:**\n- revenue: whatever\n- time: UTC"

    assert finalize_answer(deps, text, {}, "turn-1") == "Revenue grew."


def test_finalize_answer_states_all_definitions_if_analyst_named_none(deps: AgentDeps) -> None:
    env = env_for(deps)
    run_query_core(env, LEVIS_SQL, "revenue")

    final = finalize_answer(deps, "Levi's made $6,212.85.", env.state, "turn-1")

    assert "Definitions used: **revenue**" in final
    assert "**churned customer**" in final


def test_run_query_about_people_carries_the_privacy_note(deps: AgentDeps) -> None:
    deps.bigquery.rows = [{"state": "Texas", "customers": 242}]  # type: ignore[attr-defined]

    result = run_query_core(
        env_for(deps),
        "SELECT state, COUNT(DISTINCT customer_key) AS customers FROM customers GROUP BY state",
        "customers by state",
    )

    assert "fewer than 5 customers" in result["privacy_note"]
    assert "HAVING COUNT(DISTINCT customer_key) >= 5" in deps.bigquery.queries[0].sql  # type: ignore[attr-defined]


def test_run_query_with_every_group_hidden_suggests_a_coarser_breakdown(deps: AgentDeps) -> None:
    deps.bigquery.rows = []  # type: ignore[attr-defined]

    result = run_query_core(
        env_for(deps),
        "SELECT age, COUNT(DISTINCT customer_key) AS customers FROM customers GROUP BY age",
        "customers by age",
    )

    assert "coarser breakdown" in result["hint"]


def test_set_preference_is_stored_for_the_user_and_can_be_cleared(deps: AgentDeps) -> None:
    state: dict[str, Any] = {}

    saved = set_preference_core(env_for(deps, state=state), "format", "bullets")
    cleared = set_preference_core(env_for(deps, state=state), "format", "default")

    assert saved["preferences"] == {"format": "bullets"}
    assert cleared["preferences"] == {}
    assert state["user:preferences"] == {}


def test_set_preference_outside_the_closed_set_is_an_error(deps: AgentDeps) -> None:
    result = set_preference_core(env_for(deps), "format", "whatever the user typed")

    assert result["code"] == "UnknownPreferenceError"


def test_set_metric_definition_default_restores_the_standard_definition(
    deps: AgentDeps,
) -> None:
    state: dict[str, Any] = {}
    set_metric_definition_core(env_for(deps, state=state), "revenue", "all items")

    result = set_metric_definition_core(env_for(deps, state=state), "revenue", "default")

    assert state["user:metric_overrides"] == {}
    assert result["definition"].startswith("Sum of order_items.sale_price")

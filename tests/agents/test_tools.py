"""Tool cores over a ToolEnv: identity from the invocation, state in ADK session state,
errors as data, and the two-phase delete with a confirmation rendered from the database.

BigQuery is an external boundary and is faked; guard, reports, metrics and state are real.
"""

import datetime as dt
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from google.adk.tools.tool_confirmation import ToolConfirmation
from pydantic import SecretStr

from analytics_agent.access.scope import AccessDirectory
from analytics_agent.agents.answer import finalize_answer
from analytics_agent.agents.deps import AgentDeps
from analytics_agent.agents.orchestrator import metrics_used
from analytics_agent.agents.state import (
    DEFINITIONS_USED,
    METRIC_OVERRIDES,
    QUERIES,
    REPORTED_UPTO,
    ToolEnv,
)
from analytics_agent.agents.tools import (
    delete_reports_core,
    describe_dataset_core,
    run_query_core,
    save_report_core,
    set_metric_definition_core,
)
from analytics_agent.data.bq_client import QueryResult
from analytics_agent.data.catalogue import DataBounds
from analytics_agent.guard.sql_guard import GuardedQuery
from analytics_agent.observability.tracing import Tracer, load_spans
from analytics_agent.reports.entities import Catalogue
from analytics_agent.reports.repository import ReportRepository
from analytics_agent.semantic.metrics import load_metrics_config
from analytics_agent.settings import PROJECT_ROOT, Settings

LEVIS_SQL = 'SELECT SUM(sale_price) AS revenue FROM products WHERE brand = "Levi\'s"'


class FakeBigQuery:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows if rows is not None else [{"brand": "Levi's", "revenue": 6212.85}]
        self.queries: list[GuardedQuery] = []

    def run(self, query: GuardedQuery, labels: dict[str, str]) -> QueryResult:
        self.queries.append(query)
        return QueryResult(
            columns=tuple(self.rows[0]) if self.rows else (),
            rows=tuple(self.rows),
            truncated=False,
            bytes_processed=1,
            job_id="job",
            duration_ms=1,
        )


@pytest.fixture
def deps(tmp_path: Path) -> Iterator[AgentDeps]:
    repo = ReportRepository.connect(":memory:")
    yield AgentDeps(
        settings=Settings(_env_file=None, pseudonym_salt=SecretStr("x" * 64)),
        access=AccessDirectory(PROJECT_ROOT / "config" / "users.yaml"),
        bigquery=FakeBigQuery(),  # type: ignore[arg-type]
        reports=repo,
        metrics=load_metrics_config(PROJECT_ROOT / "config" / "metrics.yaml"),
        tracer=Tracer(tmp_path / "traces.jsonl"),
        catalogue_cache=Catalogue(
            brands=frozenset({"Levi's", "Calvin Klein", "Columbia"}),
            categories=frozenset(),
            departments=frozenset(),
        ),
        bounds_cache=DataBounds(first_order=dt.date(2019, 1, 1), last_order=dt.date(2026, 11, 25)),
    )
    repo.close()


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

    [entry] = env.state[QUERIES]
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
    assert QUERIES not in env.state
    guard_spans = [s for s in load_spans(deps.tracer.path) if s["name"] == "sql_guard"]
    assert guard_spans[-1]["attributes"]["decision"] == "rejected"


def test_run_query_empty_result_hints_to_check_filters(deps: AgentDeps) -> None:
    deps.bigquery = FakeBigQuery(rows=[])  # type: ignore[assignment]

    result = run_query_core(env_for(deps), "SELECT id FROM products LIMIT 1", "probe")

    assert result["row_count"] == 0
    assert "Check the filters" in result["hint"]


# --- Orchestrator tools --------------------------------------------------------------


def test_describe_dataset_reports_scope_bounds_and_no_pii(deps: AgentDeps) -> None:
    result = describe_dataset_core(env_for(deps))

    assert result["brand_scope"] == ["Calvin Klein", "Levi's"]
    assert result["data_range"] == "2019-01-01 to 2026-11-25"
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
    assert env.state[REPORTED_UPTO] == 1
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
    state = {DEFINITIONS_USED: ["revenue"]}
    text = "Levi's made $6,212.85.\n\nDefinitions used: revenue is all sales."

    final = finalize_answer(deps, text, state, "turn-1")

    assert final.startswith("Levi's made $6,212.85.\n\nDefinitions used: **revenue**: Sum of")
    assert "revenue is all sales" not in final


def test_finalize_answer_flags_ungrounded_figures_in_trace(deps: AgentDeps) -> None:
    env = env_for(deps)
    run_query_core(env, LEVIS_SQL, "revenue")

    finalize_answer(deps, "Levi's made $9,999.99.", env.state, "turn-1")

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

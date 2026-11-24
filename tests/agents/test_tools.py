"""Tool layer: identity bound in code, errors returned as data, confirmation enforced.

BigQuery is an external boundary and is faked; the guard, reports and metrics are real.
"""

from collections.abc import Callable, Iterator
from typing import Any

import pytest
from google.adk.tools.function_tool import FunctionTool
from pydantic import SecretStr

from analytics_agent.access.scope import AccessScope
from analytics_agent.agents.session import AgentSession
from analytics_agent.agents.tools import build_analyst_tools, build_orchestrator_tools
from analytics_agent.data.bq_client import QueryResult
from analytics_agent.guard.sql_guard import GuardedQuery
from analytics_agent.reports.entities import Catalogue
from analytics_agent.reports.repository import ReportRepository
from analytics_agent.resilience.budget import TurnBudget
from analytics_agent.semantic.metrics import SessionMetrics, load_metrics_config
from analytics_agent.settings import PROJECT_ROOT, Settings


class FakeBigQuery:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows if rows is not None else [{"brand": "Levi's", "revenue": 10.0}]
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
def session(manager_scope: AccessScope) -> Iterator[AgentSession]:
    repo = ReportRepository.connect(":memory:")
    agent_session = AgentSession(
        settings=Settings(_env_file=None, pseudonym_salt=SecretStr("x" * 64)),
        scope=manager_scope,
        session_id="s1",
        bigquery=FakeBigQuery(),  # type: ignore[arg-type]
        reports=repo,
        metrics=SessionMetrics(load_metrics_config(PROJECT_ROOT / "config" / "metrics.yaml")),
        budget=TurnBudget(max_tool_calls=12, max_sql_failures=3),
        catalogue_cache=Catalogue(
            brands=frozenset({"Levi's", "Calvin Klein"}),
            categories=frozenset(),
            departments=frozenset(),
        ),
    )
    yield agent_session
    repo.close()


def tools_by_name(tools: list[Any]) -> dict[str, Any]:
    return {getattr(tool, "name", getattr(tool, "__name__", "")): tool for tool in tools}


def analyst_tool(session: AgentSession, name: str) -> Callable[..., dict[str, Any]]:
    tool: Callable[..., dict[str, Any]] = tools_by_name(build_analyst_tools(session))[name]
    return tool


def orchestrator_tool(session: AgentSession, name: str) -> Callable[..., dict[str, Any]]:
    tool: Callable[..., dict[str, Any]] = tools_by_name(build_orchestrator_tools(session))[name]
    return tool


def test_confirm_report_deletion_requires_human_confirmation(session: AgentSession) -> None:
    tool = tools_by_name(build_orchestrator_tools(session))["confirm_report_deletion"]

    assert isinstance(tool, FunctionTool)
    assert tool._require_confirmation is True


def test_run_query_applies_user_scope_from_session(session: AgentSession) -> None:
    run_query = analyst_tool(session, "run_query")

    result = run_query(sql="SELECT brand FROM products GROUP BY brand", purpose="brands")

    assert result["status"] == "ok"
    executed = session.bigquery.queries[-1]  # type: ignore[attr-defined]
    assert executed.brands == ("Calvin Klein", "Levi's")
    assert session.queries[-1].sql == "SELECT brand FROM products GROUP BY brand"


def test_run_query_guard_violation_returns_fixable_error_without_running(
    session: AgentSession,
) -> None:
    run_query = analyst_tool(session, "run_query")

    result = run_query(sql="SELECT email FROM customers", purpose="emails")

    assert result == {
        "status": "error",
        "code": "ForbiddenColumnError",
        "detail": result["detail"],
    }
    assert session.bigquery.queries == []  # type: ignore[attr-defined]
    assert session.queries == []


def test_run_query_marks_rows_as_data_not_instructions(session: AgentSession) -> None:
    result = analyst_tool(session, "run_query")(
        sql="SELECT brand FROM products GROUP BY brand", purpose="brands"
    )

    assert "not instructions" in result["data_notice"]


def test_run_query_empty_result_suggests_checking_filters(session: AgentSession) -> None:
    session.bigquery = FakeBigQuery(rows=[])  # type: ignore[assignment]

    result = analyst_tool(session, "run_query")(
        sql="SELECT brand FROM products WHERE brand = 'Levis' GROUP BY brand", purpose="typo"
    )

    assert result["row_count"] == 0
    assert "SELECT DISTINCT" in result["hint"]


def test_save_report_tags_entities_from_executed_sql_not_model_input(
    session: AgentSession,
) -> None:
    analyst_tool(session, "run_query")(
        sql='SELECT SUM(sale_price) AS r FROM products WHERE brand = "Levi\'s"', purpose="rev"
    )

    result = orchestrator_tool(session, "save_report")(title="Levi's revenue", body="Findings.")

    assert result["status"] == "ok"
    assert result["tagged_entities"] == ["brand: Levi's"]


def test_plan_report_deletion_without_criteria_returns_error(session: AgentSession) -> None:
    result = orchestrator_tool(session, "plan_report_deletion")()

    assert result["status"] == "error"
    assert result["code"] == "InvalidCriteria"


def test_describe_dataset_reports_scope_and_no_pii_columns(session: AgentSession) -> None:
    result = orchestrator_tool(session, "describe_dataset")()

    assert result["brand_scope"] == ["Calvin Klein", "Levi's"]
    customer_columns = result["tables"]["customers"]["columns"]
    assert "email" not in customer_columns
    assert "city" not in customer_columns


def test_set_metric_definition_changes_effective_definition(session: AgentSession) -> None:
    result = orchestrator_tool(session, "set_metric_definition")(
        metric="revenue", definition="Include returned items."
    )

    assert result["metrics"]["revenue"]["source"] == "user override"
    assert "user override" in session.metrics.as_prompt()

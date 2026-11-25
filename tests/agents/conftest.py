"""Shared fixtures for agent tests: real deps except BigQuery (an external boundary)."""

import datetime as dt
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from analytics_agent.access.scope import AccessDirectory
from analytics_agent.agents.deps import AgentDeps
from analytics_agent.data.bq_client import QueryResult
from analytics_agent.data.catalogue import DataBounds
from analytics_agent.guard.sql_guard import GuardedQuery
from analytics_agent.observability.tracing import Tracer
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


def make_deps(tmp_path: Path, **settings: Any) -> AgentDeps:
    return AgentDeps(
        settings=Settings(_env_file=None, pseudonym_salt=SecretStr("x" * 64), **settings),
        access=AccessDirectory(PROJECT_ROOT / "config" / "users.yaml"),
        bigquery=FakeBigQuery(),  # type: ignore[arg-type]
        reports=ReportRepository.connect(":memory:"),
        metrics=load_metrics_config(PROJECT_ROOT / "config" / "metrics.yaml"),
        tracer=Tracer(tmp_path / "traces.jsonl"),
        catalogue_cache=Catalogue(
            brands=frozenset({"Levi's", "Calvin Klein", "Columbia"}),
            categories=frozenset(),
            departments=frozenset(),
        ),
        bounds_cache=DataBounds(first_order=dt.date(2019, 1, 1), last_order=dt.date(2026, 11, 25)),
    )


@pytest.fixture
def deps(tmp_path: Path) -> Iterator[AgentDeps]:
    agent_deps = make_deps(tmp_path)
    yield agent_deps
    agent_deps.reports.close()

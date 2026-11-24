"""Everything one chat session's tools need, bound in code.

Tools are closures over an AgentSession, so identity (user, brand scope) comes from
the CLI login and config, never from LLM arguments.
"""

import datetime as dt
from dataclasses import dataclass, field

from analytics_agent.access.scope import AccessScope
from analytics_agent.data.bq_client import BigQueryRunner
from analytics_agent.data.catalogue import load_catalogue
from analytics_agent.observability.tracing import Tracer
from analytics_agent.reports.entities import Catalogue
from analytics_agent.reports.repository import ReportRepository
from analytics_agent.resilience.budget import TurnBudget
from analytics_agent.semantic.metrics import SessionMetrics
from analytics_agent.settings import Settings


@dataclass(frozen=True)
class ExecutedQuery:
    sql: str  # the agent's SQL before the scope rewrite (no secrets, no physical names)
    purpose: str
    row_count: int
    at: dt.datetime


@dataclass
class AgentSession:
    settings: Settings
    scope: AccessScope
    session_id: str
    bigquery: BigQueryRunner
    reports: ReportRepository
    metrics: SessionMetrics
    budget: TurnBudget
    queries: list[ExecutedQuery] = field(default_factory=list)
    catalogue_cache: Catalogue | None = None
    tracer: Tracer | None = None

    @property
    def user_id(self) -> str:
        return self.scope.user_id

    def catalogue(self) -> Catalogue:
        if self.catalogue_cache is None:
            self.catalogue_cache = load_catalogue(
                self.bigquery.client, self.settings.source_dataset, self.settings.query_timeout_s
            )
        return self.catalogue_cache

    def start_turn(self) -> None:
        self.budget.reset()

    def recent_sql(self, limit: int = 5) -> tuple[str, ...]:
        return tuple(query.sql for query in self.queries[-limit:])

"""Process-wide dependencies of the deployed agent.

One App serves every user (the Agent Engine model). Nothing here is per-user: identity
comes from the ADK invocation (`tool_context.user_id`), per-session and per-user data
from ADK session state (see state.py).
"""

from dataclasses import dataclass, field

from analytics_agent.access.scope import AccessDirectory
from analytics_agent.data.bq_client import BigQueryRunner
from analytics_agent.data.catalogue import DataBounds, load_catalogue, load_data_bounds
from analytics_agent.observability.tracing import Tracer
from analytics_agent.reports.entities import Catalogue
from analytics_agent.reports.repository import ReportRepository
from analytics_agent.semantic.metrics import MetricsConfig, load_metrics_config
from analytics_agent.settings import Settings


@dataclass
class AgentDeps:
    settings: Settings
    access: AccessDirectory
    bigquery: BigQueryRunner
    reports: ReportRepository
    metrics: MetricsConfig
    tracer: Tracer
    catalogue_cache: Catalogue | None = field(default=None, repr=False)
    bounds_cache: DataBounds | None = field(default=None, repr=False)

    def catalogue(self) -> Catalogue:
        if self.catalogue_cache is None:
            self.catalogue_cache = load_catalogue(
                self.bigquery.client, self.settings.source_dataset, self.settings.query_timeout_s
            )
        return self.catalogue_cache

    def data_bounds(self) -> DataBounds:
        if self.bounds_cache is None:
            self.bounds_cache = load_data_bounds(
                self.bigquery.client, self.settings.source_dataset, self.settings.query_timeout_s
            )
        return self.bounds_cache


def build_deps(settings: Settings) -> AgentDeps:
    return AgentDeps(
        settings=settings,
        access=AccessDirectory(settings.users_config),
        bigquery=BigQueryRunner.from_settings(settings),
        reports=ReportRepository.connect(settings.db_path),
        metrics=load_metrics_config(settings.metrics_config),
        tracer=Tracer(settings.trace_path),
    )

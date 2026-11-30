"""Process-wide dependencies of the deployed agent.

One App serves every user (the Agent Engine model). Nothing here is per-user: identity
comes from the ADK invocation (`tool_context.user_id`), per-session and per-user data
from ADK session state (see state.py).
"""

import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from google.cloud.bigquery import Client

from analytics_agent.access.scope import AccessDirectory
from analytics_agent.data.bq_client import BigQueryRunner
from analytics_agent.data.catalogue import DataBounds, load_catalogue, load_data_bounds
from analytics_agent.exceptions import AppError
from analytics_agent.knowledge.golden_bucket import GoldenBucket
from analytics_agent.knowledge.persona import PersonaStore
from analytics_agent.observability.cost import UsageLedger
from analytics_agent.observability.tracing import Tracer
from analytics_agent.reports.entities import Catalogue
from analytics_agent.reports.repository import ReportRepository
from analytics_agent.semantic.metrics import MetricsConfig, load_metrics_config
from analytics_agent.settings import Settings

METADATA_TIMEOUT_S = 10.0  # the catalogue and date range are small, fixed queries
BOUNDS_TTL_S = 3600.0  # the dataset grows daily; a long-lived process must not go stale
FAILURE_TTL_S = 60.0  # after a failed load, do not ask BigQuery again for a minute

logger = logging.getLogger(__name__)


class MetadataUnavailableError(AppError):
    """The catalogue or data range could not be loaded; callers degrade without it."""


@dataclass
class AgentDeps:
    settings: Settings
    access: AccessDirectory
    bigquery: BigQueryRunner
    reports: ReportRepository
    metrics: MetricsConfig
    tracer: Tracer
    usage: UsageLedger = field(default_factory=lambda: UsageLedger.connect(":memory:"), repr=False)
    golden: GoldenBucket = field(default_factory=lambda: GoldenBucket([]), repr=False)
    persona: PersonaStore = field(default_factory=lambda: PersonaStore(None), repr=False)
    catalogue_cache: Catalogue | None = field(default=None, repr=False)
    bounds_cache: DataBounds | None = field(default=None, repr=False)
    bounds_expire_at: float = field(default=math.inf, repr=False)
    retry_after: dict[str, float] = field(default_factory=dict, repr=False)
    clock: Callable[[], float] = field(default=time.monotonic, repr=False)

    def catalogue(self) -> Catalogue:
        if self.catalogue_cache is None:
            self.catalogue_cache = self.load("catalogue", load_catalogue)
        return self.catalogue_cache

    def data_bounds(self) -> DataBounds:
        if self.bounds_cache is None or self.clock() >= self.bounds_expire_at:
            try:
                self.bounds_cache = self.load("data_bounds", load_data_bounds)
            except MetadataUnavailableError:
                if self.bounds_cache is None:
                    raise  # otherwise keep serving the last known range
            self.bounds_expire_at = self.clock() + BOUNDS_TTL_S
        return self.bounds_cache

    def data_range(self) -> str:
        """The data's date range for prompts and answers; the agent works without it."""
        try:
            bounds = self.data_bounds()
        except MetadataUnavailableError:
            return "unknown"
        return f"{bounds.first_order} to {bounds.last_order} (UTC)"

    def load[T](self, name: str, loader: Callable[[Client, str, float], T]) -> T:
        """One short attempt, remembered when it fails.

        These loads sit on the prompt path of every LLM call: while BigQuery is down they
        must cost one timeout per minute, not one per call.
        """
        if self.clock() < self.retry_after.get(name, 0.0):
            raise MetadataUnavailableError(f"{name} is temporarily unavailable.")
        try:
            return loader(self.bigquery.client, self.settings.source_dataset, METADATA_TIMEOUT_S)
        except Exception as exc:
            self.retry_after[name] = self.clock() + FAILURE_TTL_S
            logger.warning("metadata_load_failed", extra={"what": name}, exc_info=True)
            raise MetadataUnavailableError(f"{name} is temporarily unavailable.") from exc


def build_deps(settings: Settings) -> AgentDeps:
    return AgentDeps(
        settings=settings,
        access=AccessDirectory(settings.users_config),
        bigquery=BigQueryRunner.from_settings(settings),
        reports=ReportRepository.connect(settings.db_path),
        metrics=load_metrics_config(settings.metrics_config),
        tracer=Tracer(settings.trace_path),
        usage=UsageLedger.connect(settings.db_path),
        golden=GoldenBucket.load(settings.golden_bucket_path),
        persona=PersonaStore(settings.persona_path),
    )

"""Assemble the ADK App and Runner for one CLI session."""

import uuid
from dataclasses import dataclass
from typing import Any

from google.adk.apps.app import App, EventsCompactionConfig
from google.adk.models import BaseLlm, FallbackModel, Gemini
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.plugins.reflect_retry_tool_plugin import ReflectAndRetryToolPlugin
from google.adk.runners import Runner
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types

from analytics_agent.access.scope import load_access_scope
from analytics_agent.agents.analyst import ANALYST_NAME
from analytics_agent.agents.orchestrator import build_orchestrator
from analytics_agent.agents.plugins import BudgetPlugin, TracingPlugin
from analytics_agent.agents.session import AgentSession
from analytics_agent.data.bq_client import BigQueryRunner
from analytics_agent.observability.tracing import Tracer
from analytics_agent.reports.repository import ReportRepository
from analytics_agent.resilience.budget import TurnBudget
from analytics_agent.semantic.metrics import SessionMetrics, load_metrics_config
from analytics_agent.settings import Settings

APP_NAME = "analytics_agent"


@dataclass
class AgentRuntime:
    session: AgentSession
    runner: Runner
    tracer: Tracer
    tracing: TracingPlugin


def build_model(settings: Settings) -> FallbackModel:
    """Primary model with a short same-model retry, then fallbacks on 429/5xx.

    Short retries on purpose: a chat user is waiting. FallbackModel moves on to the
    next model only on retriable status codes and only before any output was produced.
    """
    return FallbackModel(
        models=[build_llm(name, settings) for name in (settings.model, *settings.fallback_models)]
    )


def build_llm(name: str, settings: Settings) -> BaseLlm:
    if name.startswith("claude"):
        return build_claude(name, settings)

    client_kwargs: dict[str, Any]
    if settings.use_vertexai:
        client_kwargs = {
            "vertexai": True,
            "project": settings.gcp_project,
            "location": settings.vertex_location,
        }
    elif settings.google_api_key is not None:
        client_kwargs = {"api_key": settings.google_api_key.get_secret_value(), "vertexai": False}
    else:
        raise ValueError("Set GOOGLE_API_KEY, or AGENT_USE_VERTEXAI=true. See README: Setup.")
    client_kwargs["http_options"] = types.HttpOptions(timeout=int(settings.model_timeout_s * 1000))
    return Gemini(
        model=name,
        retry_options=types.HttpRetryOptions(attempts=2, initial_delay=1.0, max_delay=4.0),
        client_kwargs=client_kwargs,
    )


def build_claude(name: str, settings: Settings) -> BaseLlm:
    """Development-only alternative provider (ADK's native Anthropic adapter)."""
    try:
        from anthropic import AsyncAnthropic
        from google.adk.models.anthropic_llm import AnthropicLlm
    except ImportError as exc:
        raise ValueError("Claude models need the extra: uv sync --extra claude") from exc
    if settings.anthropic_api_key is None:
        raise ValueError("Set ANTHROPIC_API_KEY to use a Claude model.")
    client = AsyncAnthropic(
        api_key=settings.anthropic_api_key.get_secret_value(),
        timeout=settings.model_timeout_s,
        max_retries=1,
    )
    return AnthropicLlm(model=name, client=client)


def build_runtime(
    settings: Settings, user_id: str, extra_plugins: list[BasePlugin] | None = None
) -> AgentRuntime:
    scope = load_access_scope(user_id, settings.users_config)
    tracer = Tracer(settings.trace_path)
    budget = TurnBudget(
        max_tool_calls=settings.max_tool_calls, max_sql_failures=settings.max_sql_corrections
    )
    session = AgentSession(
        settings=settings,
        scope=scope,
        session_id=str(uuid.uuid4()),
        bigquery=BigQueryRunner.from_settings(settings),
        reports=ReportRepository.connect(settings.db_path),
        metrics=SessionMetrics(load_metrics_config(settings.metrics_config)),
        budget=budget,
        tracer=tracer,
    )
    tracing = TracingPlugin(tracer, primary_model=settings.model, analyst_name=ANALYST_NAME)
    app = App(
        name=APP_NAME,
        root_agent=build_orchestrator(session, build_model(settings)),
        plugins=[
            tracing,  # first: always returns None, so it sees every call
            BudgetPlugin(budget),
            # Unexpected tool exceptions (bugs) become a message the model can explain,
            # instead of crashing the turn. Expected errors are returned as data.
            ReflectAndRetryToolPlugin(max_retries=1, throw_exception_if_retry_exceeded=False),
            *(extra_plugins or []),
        ],
        # Long conversations: older events are summarized so the context stays small.
        events_compaction_config=EventsCompactionConfig(compaction_interval=8, overlap_size=2),
    )
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    runner = Runner(
        app=app,
        session_service=SqliteSessionService(
            db_path=str(settings.db_path.with_name("sessions.sqlite"))
        ),
    )
    return AgentRuntime(session=session, runner=runner, tracer=tracer, tracing=tracing)

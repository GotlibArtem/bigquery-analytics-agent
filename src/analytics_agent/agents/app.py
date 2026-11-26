"""Assemble the deployable ADK App (once per process) and the local Runner for the CLI."""

from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any

from google.adk.agents.run_config import RunConfig, ToolThreadPoolConfig
from google.adk.apps.app import App, EventsCompactionConfig
from google.adk.apps.llm_event_summarizer import LlmEventSummarizer
from google.adk.models import BaseLlm, FallbackModel, Gemini
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.reflect_retry_tool_plugin import ReflectAndRetryToolPlugin
from google.adk.runners import Runner
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types

from analytics_agent.agents.analyst import ANALYST_NAME
from analytics_agent.agents.deps import AgentDeps, build_deps
from analytics_agent.agents.orchestrator import build_orchestrator
from analytics_agent.agents.plugins import BudgetPlugin, TracingPlugin
from analytics_agent.settings import Settings

APP_NAME = "analytics_agent"


@dataclass
class AgentRuntime:
    deps: AgentDeps
    runner: Runner
    run_config: RunConfig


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

    class DevClaude(AnthropicLlm):
        """Extended thinking off: thinking blocks are bound to the exact system prompt,
        and ours renders per user state (metric overrides), so replayed history would
        be rejected. Faster and cheaper for development anyway."""

        async def generate_content_async(
            self, llm_request: LlmRequest, stream: bool = False
        ) -> AsyncGenerator[LlmResponse, None]:
            llm_request.config.thinking_config = types.ThinkingConfig(thinking_budget=0)
            async for response in super().generate_content_async(llm_request, stream):
                yield response

    return DevClaude(model=name, client=client)


def build_app(deps: AgentDeps, model: BaseLlm | None = None) -> App:
    """The deployable App: built once, serves every user (the Agent Engine model).

    `model` is injectable for deterministic runner tests with a scripted LLM.
    """
    settings = deps.settings
    model = model or build_model(settings)
    budget = BudgetPlugin(settings)
    tracing = TracingPlugin(deps.tracer, budget, primary_model=settings.model, analyst=ANALYST_NAME)
    app = App(
        name=APP_NAME,
        root_agent=build_orchestrator(deps, model),
        plugins=[
            tracing,  # first: always returns None, so it sees every call
            budget,
            # Unexpected tool exceptions (bugs) become a message the model can explain,
            # instead of crashing the turn. Expected errors are returned as data.
            ReflectAndRetryToolPlugin(max_retries=1, throw_exception_if_retry_exceeded=False),
        ],
        # Long conversations: older events are summarized by the light model once the
        # context passes the threshold, so a session cannot grow without bound.
        events_compaction_config=EventsCompactionConfig(
            token_threshold=settings.compaction_token_threshold,
            event_retention_size=6,
            summarizer=LlmEventSummarizer(llm=model),
        ),
    )
    return app


def build_runtime(settings: Settings) -> AgentRuntime:
    deps = build_deps(settings)
    app = build_app(deps)
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    runner = Runner(
        app=app,
        session_service=SqliteSessionService(
            db_path=str(settings.db_path.with_name("sessions.sqlite"))
        ),
    )
    run_config = RunConfig(
        max_llm_calls=settings.max_llm_calls_hard,
        tool_thread_pool_config=ToolThreadPoolConfig(max_workers=4),
    )
    return AgentRuntime(deps=deps, runner=runner, run_config=run_config)

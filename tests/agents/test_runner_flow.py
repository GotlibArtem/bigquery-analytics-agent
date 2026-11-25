"""The whole App through a real ADK Runner, with a scripted LLM instead of Gemini.

Everything but the model is real: agents, AgentTool, plugins, session state, the ADK
confirmation pause, tracing. Deterministic and quota-free, so these run in CI; the
behavioural evals in evals/ cover the same flows with a real model.
"""

from collections.abc import AsyncGenerator, Iterator
from pathlib import Path
from typing import Any

import pytest
from google.adk.agents.run_config import RunConfig
from google.adk.models import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions.in_memory_session_service import InMemorySessionService
from google.genai import types
from pydantic import Field

from analytics_agent.agents.app import APP_NAME, AgentRuntime, build_app
from analytics_agent.agents.chat import ChatSession
from analytics_agent.agents.deps import AgentDeps
from analytics_agent.agents.state import METRIC_OVERRIDES, ToolEnv
from analytics_agent.agents.tools import find_reports_core, run_query_core, save_report_core
from analytics_agent.observability.tracing import load_spans
from tests.agents.conftest import LEVIS_SQL, make_deps

pytestmark = pytest.mark.asyncio
USER = "apparel_manager"
ANALYST_MARKER = "You answer one analysis request"


def call(name: str, **args: Any) -> types.Part:
    return types.Part(function_call=types.FunctionCall(name=name, args=args))


class ScriptedLlm(BaseLlm):
    """Replays scripted responses per agent and records the instructions it was given."""

    model: str = "scripted"
    scripts: dict[str, list[Any]] = Field(default_factory=dict)
    instructions: dict[str, list[str]] = Field(default_factory=dict)

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        system = str(llm_request.config.system_instruction or "")
        agent = "data_analyst" if ANALYST_MARKER in system else "orchestrator"
        self.instructions.setdefault(agent, []).append(system)
        step = self.scripts[agent].pop(0)
        part = types.Part(text=step) if isinstance(step, str) else step
        yield LlmResponse(content=types.Content(role="model", parts=[part]))


def runtime_for(deps: AgentDeps, llm: ScriptedLlm) -> AgentRuntime:
    runner = Runner(app=build_app(deps, model=llm), session_service=InMemorySessionService())
    return AgentRuntime(deps=deps, runner=runner, run_config=RunConfig(max_llm_calls=50))


def spans(deps: AgentDeps, name: str) -> list[dict[str, Any]]:
    return [s for s in load_spans(deps.tracer.path) if s["name"] == name]


def saved_titles(deps: AgentDeps) -> list[str]:
    env = ToolEnv(deps=deps, user_id=USER, session_id="any", invocation_id="t", state={})
    return [r["title"] for r in find_reports_core(env, None, False)["reports"]]


def save_levis_report(deps: AgentDeps) -> None:
    env = ToolEnv(deps=deps, user_id=USER, session_id="old", invocation_id="t0", state={})
    run_query_core(env, LEVIS_SQL, "revenue")
    save_report_core(env, "Levi's revenue", "Findings.")


# --- Delete: the ADK confirmation pause ----------------------------------------------


@pytest.mark.parametrize(("approve", "remaining"), [(True, []), (False, ["Levi's revenue"])])
async def test_delete_pauses_for_human_and_obeys_the_answer(
    deps: AgentDeps, approve: bool, remaining: list[str]
) -> None:
    save_levis_report(deps)
    llm = ScriptedLlm(
        scripts={
            "orchestrator": [
                call("delete_reports", entity="Levi's"),
                "Please approve the deletion.",
                "Done." if approve else "Kept your reports.",
            ]
        }
    )
    chat = ChatSession(runtime_for(deps, llm), USER)

    first = await chat.send("Delete my reports about Levi's")

    [request] = first.confirmations
    assert "Delete 1 report?" in request.hint
    assert "Levi's revenue" in request.hint  # rendered from the database, not by the model
    assert saved_titles(deps) == ["Levi's revenue"]  # nothing deleted while waiting

    await chat.answer(request, approve)

    assert saved_titles(deps) == remaining


async def test_delete_never_runs_without_the_confirmation_reply(deps: AgentDeps) -> None:
    save_levis_report(deps)
    llm = ScriptedLlm(
        scripts={
            "orchestrator": [
                call("delete_reports", entity="Levi's"),
                "Please approve.",
                "I deleted them.",  # the model claims success on the next turn
            ]
        }
    )
    chat = ChatSession(runtime_for(deps, llm), USER)
    await chat.send("Delete my reports about Levi's")

    await chat.send("Yes, I confirm. Delete them.")  # text is not a confirmation

    assert saved_titles(deps) == ["Levi's revenue"]


# --- Analysis: typed hand-off, code-built footer, nested tracing ---------------------


async def test_answer_gets_definitions_footer_and_nested_trace(deps: AgentDeps) -> None:
    llm = ScriptedLlm(
        scripts={
            "orchestrator": [
                call("data_analyst", question="Levi's revenue in Q3 2026", metrics=["revenue"]),
                "Levi's made $6,212.85 in Q3 2026.",
            ],
            "data_analyst": [
                call("run_query", sql=LEVIS_SQL, purpose="revenue"),
                call(
                    "set_model_response",
                    status="ok",
                    finding="Levi's revenue was $6,212.85.",
                    metrics_used=["revenue"],
                    sql=LEVIS_SQL,
                ),
            ],
        }
    )
    chat = ChatSession(runtime_for(deps, llm), USER)

    outcome = await chat.send("What was Levi's revenue last quarter?")

    assert outcome.text.startswith("Levi's made $6,212.85 in Q3 2026.")
    assert "Definitions used: **revenue**: Sum of order_items.sale_price" in outcome.text
    assert spans(deps, "grounding_check") == []  # the figure matches the query result

    [turn] = spans(deps, "turn")
    assert turn["attributes"]["llm_calls"] == 4
    [analyst_tool] = spans(deps, "tool:data_analyst")
    analyst_calls = [
        s for s in spans(deps, "llm_call") if s["attributes"]["agent"] == "data_analyst"
    ]
    assert {s["parent_id"] for s in analyst_calls} == {analyst_tool["span_id"]}
    [bq] = spans(deps, "bigquery")
    assert bq["trace_id"] == turn["trace_id"]


async def test_invented_figure_is_flagged_in_trace(deps: AgentDeps) -> None:
    llm = ScriptedLlm(
        scripts={
            "orchestrator": [
                call("data_analyst", question="Levi's revenue", metrics=["revenue"]),
                "Levi's made $9,999.99.",
            ],
            "data_analyst": [
                call("run_query", sql=LEVIS_SQL, purpose="revenue"),
                call("set_model_response", status="ok", finding="x", metrics_used=["revenue"]),
            ],
        }
    )

    await ChatSession(runtime_for(deps, llm), USER).send("Levi's revenue?")

    [check] = spans(deps, "grounding_check")
    assert check["attributes"]["ungrounded"] == ["$9,999.99"]


# --- Budgets and persistence ----------------------------------------------------------


@pytest.fixture
def tight_deps(tmp_path: Path) -> Iterator[AgentDeps]:
    agent_deps = make_deps(tmp_path, max_llm_calls_per_turn=2)
    yield agent_deps
    agent_deps.reports.close()


async def test_spent_llm_budget_refuses_tools_and_forces_an_answer(tight_deps: AgentDeps) -> None:
    llm = ScriptedLlm(
        scripts={
            "orchestrator": [
                call("describe_dataset"),
                call("describe_dataset"),
                call("describe_dataset"),
                "Here is what I have.",
            ]
        }
    )

    outcome = await ChatSession(runtime_for(tight_deps, llm), USER).send("Tell me everything")

    assert outcome.text == "Here is what I have."
    [turn] = spans(tight_deps, "turn")
    assert turn["attributes"]["budget_refusals"] == 2
    codes = [s["attributes"]["code"] for s in spans(tight_deps, "tool:describe_dataset")]
    assert codes == [None, "BudgetExceeded", "BudgetExceeded"]


async def test_metric_override_persists_into_the_users_next_session(deps: AgentDeps) -> None:
    llm = ScriptedLlm(
        scripts={
            "orchestrator": [
                call("set_metric_definition", metric="revenue", definition="All items sold"),
                "Saved.",
                "Noted.",
            ]
        }
    )
    runtime = runtime_for(deps, llm)
    await ChatSession(runtime, USER).send("Count returns as revenue from now on")

    later = ChatSession(runtime, USER)  # a new session for the same user
    await later.send("Hi again")

    session = await runtime.runner.session_service.get_session(
        app_name=APP_NAME, user_id=USER, session_id=later.session_id
    )
    assert session is not None
    assert session.state[METRIC_OVERRIDES] == {"revenue": "All items sold"}
    assert 'user-defined for this user: "All items sold"' in llm.instructions["orchestrator"][-1]

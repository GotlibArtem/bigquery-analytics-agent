"""The whole App through a real ADK Runner, with a scripted LLM instead of Gemini.

Everything but the model is real: agents, AgentTool, plugins, session state, the ADK
confirmation pause, tracing. Deterministic, with no model calls, so these run in CI; the
behavioural evals in evals/ cover the same flows with a real model.
"""

import asyncio
import os
from collections.abc import AsyncGenerator, Iterator
from pathlib import Path
from typing import Any

import pytest
from google.adk.agents.run_config import RunConfig, ToolThreadPoolConfig
from google.adk.models import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions.in_memory_session_service import InMemorySessionService
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import Field

from analytics_agent.agents.app import APP_NAME, AgentRuntime, build_app
from analytics_agent.agents.chat import ChatSession
from analytics_agent.agents.deps import AgentDeps
from analytics_agent.agents.errors import (
    DailyBudgetError,
    ModelConfigError,
    TurnTimeoutError,
    UnexpectedTurnError,
)
from analytics_agent.agents.state import METRIC_OVERRIDES, ToolEnv, all_queries
from analytics_agent.agents.tools import find_reports_core, run_query_core, save_report_core
from analytics_agent.knowledge.golden_bucket import GoldenBucket
from analytics_agent.knowledge.persona import PersonaStore
from analytics_agent.observability.tracing import load_spans
from analytics_agent.settings import PROJECT_ROOT
from tests.agents.conftest import LEVIS_SQL, FakeBigQuery, make_deps

pytestmark = pytest.mark.asyncio
USER = "apparel_manager"
ANALYST_MARKER = "You answer one analysis request"


def call(name: str, **args: Any) -> types.Part:
    return types.Part(function_call=types.FunctionCall(name=name, args=args))


class ScriptedLlm(BaseLlm):
    """Replays scripted responses per agent and records the instructions it was given."""

    model: str = "scripted"
    scripts: dict[str, Any] = Field(default_factory=dict)  # per agent: steps or a callable
    instructions: dict[str, list[str]] = Field(default_factory=dict)

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        system = str(llm_request.config.system_instruction or "")
        agent = "data_analyst" if ANALYST_MARKER in system else "orchestrator"
        self.instructions.setdefault(agent, []).append(system)
        script = self.scripts[agent]
        step = script(llm_request) if callable(script) else script.pop(0)
        if isinstance(step, str):
            step = types.Part(text=step)
        parts = step if isinstance(step, list) else [step]
        yield LlmResponse(content=types.Content(role="model", parts=parts))


def runtime_for(deps: AgentDeps, llm: ScriptedLlm) -> AgentRuntime:
    app = build_app(deps, model=llm)
    runner = Runner(app=app, session_service=InMemorySessionService())
    # The production RunConfig shape: tools run on a thread pool.
    run_config = RunConfig(
        max_llm_calls=50, tool_thread_pool_config=ToolThreadPoolConfig(max_workers=4)
    )
    return AgentRuntime.for_app(deps, app, runner, run_config)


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


async def test_duplicate_delete_calls_are_all_answered_and_delete_once(deps: AgentDeps) -> None:
    save_levis_report(deps)
    llm = ScriptedLlm(
        scripts={
            "orchestrator": [
                [call("delete_reports", entity="Levi's"), call("delete_reports", all_reports=True)],
                "Please approve.",
                "Done.",
            ]
        }
    )
    chat = ChatSession(runtime_for(deps, llm), USER)

    first = await chat.send("Delete my Levi's reports")
    assert len(first.confirmations) == 2

    final = await chat.answer_all([(request, True) for request in first.confirmations])

    assert final.confirmations == []
    assert saved_titles(deps) == []
    deleted = [e for e in deps.reports.audit_entries(USER) if e["action"] == "reports_deleted"]
    assert len(deleted) == 1  # the second plan no longer matches and deletes nothing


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


CK_SQL = "SELECT SUM(sale_price) AS revenue FROM products WHERE brand = 'Calvin Klein'"


def auto_analyst(llm_request: LlmRequest) -> types.Part:
    """A stateless analyst script, safe when two analyst runs interleave."""
    parts = [part for content in llm_request.contents for part in content.parts or []]
    about_ck = "Calvin" in " ".join(part.text or "" for part in parts)
    if any(part.function_response for part in parts):
        metric = "orders" if about_ck else "revenue"
        return call("set_model_response", status="ok", finding="done", metrics_used=[metric])
    return call("run_query", sql=CK_SQL if about_ck else LEVIS_SQL, purpose="revenue")


async def test_parallel_analyst_calls_keep_every_query_and_definition(deps: AgentDeps) -> None:
    llm = ScriptedLlm(
        scripts={
            "orchestrator": [
                [
                    call("data_analyst", question="Levi's revenue", metrics=["revenue"]),
                    call("data_analyst", question="Calvin Klein revenue", metrics=["orders"]),
                ],
                "Both brands made $6,212.85.",
            ],
            "data_analyst": auto_analyst,
        }
    )
    runtime = runtime_for(deps, llm)
    chat = ChatSession(runtime, USER)

    outcome = await chat.send("Compare the two brands")

    session = await runtime.runner.session_service.get_session(
        app_name=APP_NAME, user_id=USER, session_id=chat.session_id
    )
    assert session is not None
    assert sorted(q["sql"] for q in all_queries(session.state)) == sorted([LEVIS_SQL, CK_SQL])
    assert "**revenue**" in outcome.text
    assert "**orders**" in outcome.text
    assert spans(deps, "grounding_check") == []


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


# --- Failures never reach the client as raw exceptions -------------------------------


async def test_bug_inside_the_turn_becomes_a_typed_error_with_its_trace(deps: AgentDeps) -> None:
    def broken(_: LlmRequest) -> types.Part:
        raise RuntimeError("boom")

    chat = ChatSession(runtime_for(deps, ScriptedLlm(scripts={"orchestrator": broken})), USER)

    with pytest.raises(UnexpectedTurnError) as caught:
        await chat.send("What was our revenue?")

    assert "boom" not in str(caught.value)
    [turn] = spans(deps, "turn")
    assert caught.value.trace_id == turn["trace_id"]
    assert turn["status"] == "error"
    assert turn["attributes"]["error_class"] == "bug"


async def test_turn_past_its_deadline_is_stopped_and_still_traced(tmp_path: Path) -> None:
    deps = make_deps(tmp_path, turn_timeout_s=0.05)

    class HangingAfterFirstStep(ScriptedLlm):
        async def generate_content_async(
            self, llm_request: LlmRequest, stream: bool = False
        ) -> AsyncGenerator[LlmResponse, None]:
            if self.instructions:  # the second call never returns
                await asyncio.sleep(30)
            async for response in super().generate_content_async(llm_request, stream):
                yield response

    llm = HangingAfterFirstStep(scripts={"orchestrator": [call("describe_dataset"), "never"]})

    with pytest.raises(TurnTimeoutError):
        await ChatSession(runtime_for(deps, llm), USER).send("What data do you have?")

    [turn] = spans(deps, "turn")
    assert turn["status"] == "error"
    assert turn["attributes"]["error_class"] == "timeout"
    deps.reports.close()


# --- The trace shows the whole exchange ----------------------------------------------


async def test_trace_keeps_the_answer_and_the_analysts_finding(deps: AgentDeps) -> None:
    result = {
        "status": "ok",
        "finding": "Levi's revenue was 6,212.85.",
        "metrics_used": ["revenue"],
    }
    llm = ScriptedLlm(
        scripts={
            "orchestrator": [
                call("data_analyst", question="Levi's revenue"),
                "Levi's revenue was $6,212.85.",
            ],
            "data_analyst": [
                call("run_query", sql=LEVIS_SQL, purpose="revenue"),
                call("set_model_response", **result),
            ],
        }
    )

    await ChatSession(runtime_for(deps, llm), USER).send("What was Levi's revenue?")

    [analyst] = spans(deps, "tool:data_analyst")
    assert analyst["attributes"]["finding"] == "Levi's revenue was 6,212.85."
    [output] = spans(deps, "output_guard")
    assert output["attributes"]["answer"].startswith("Levi's revenue was $6,212.85.")


async def test_result_table_is_attached_by_code_not_typed_by_the_model(deps: AgentDeps) -> None:
    seen: list[str] = []

    def orchestrator(request: LlmRequest) -> types.Part | str:
        responses = [
            part.function_response.response
            for content in request.contents
            for part in content.parts or []
            if part.function_response and part.function_response.name == "data_analyst"
        ]
        if not responses:
            return call("data_analyst", question="Levi's revenue")
        seen.append(str(responses[-1]))
        return "Done."

    llm = ScriptedLlm(
        scripts={
            "orchestrator": orchestrator,
            "data_analyst": [
                call("run_query", sql=LEVIS_SQL, purpose="revenue"),
                # The model types a wrong table; the rows of its query replace it.
                call(
                    "set_model_response",
                    status="ok",
                    finding="x",
                    table_markdown="| brand | revenue |\n| Levi's | 9,999.99 |",
                ),
            ],
        }
    )

    await ChatSession(runtime_for(deps, llm), USER).send("What was Levi's revenue?")

    [result] = seen
    assert "9,999.99" not in result
    assert "| Levi's | 6212.85 |" in result


async def test_totals_of_the_result_reach_the_orchestrator_under_the_table(
    deps: AgentDeps,
) -> None:
    deps.bigquery = FakeBigQuery(  # type: ignore[assignment]
        rows=[
            {"brand": "Calvin Klein", "revenue_prev": 8348.28, "revenue": 9936.47},
            {"brand": "Levi's", "revenue_prev": 3993.0, "revenue": 4384.55},
        ]
    )
    seen: list[str] = []

    def orchestrator(request: LlmRequest) -> types.Part | str:
        responses = [
            part.function_response.response
            for content in request.contents
            for part in content.parts or []
            if part.function_response and part.function_response.name == "data_analyst"
        ]
        if not responses:
            return call("data_analyst", question="Revenue by brand, two quarters")
        seen.append(str(responses[-1]))
        # The combined growth, copied from the totals: the grounding check accepts it.
        return "Total revenue grew 16.04% to $14,321.02."

    llm = ScriptedLlm(
        scripts={
            "orchestrator": orchestrator,
            "data_analyst": [
                call("run_query", sql=LEVIS_SQL, purpose="revenue by brand"),
                call("set_model_response", status="ok", finding="x"),
            ],
        }
    )

    await ChatSession(runtime_for(deps, llm), USER).send("How did revenue change?")

    [result] = seen
    assert "revenue_prev -> revenue: change 1979.74 (16.04%)" in result
    assert spans(deps, "grounding_check") == []  # recorded only when a figure is flagged


async def test_analyst_instruction_carries_investigation_rules_only_when_asked(
    deps: AgentDeps,
) -> None:
    def run(kind: str) -> ScriptedLlm:
        return ScriptedLlm(
            scripts={
                "orchestrator": [
                    call("data_analyst", question="Levi's revenue", kind=kind, metrics=["revenue"]),
                    "Done.",
                ],
                "data_analyst": [call("set_model_response", status="ok", finding="x")],
            }
        )

    lookup, investigation = run("lookup"), run("investigation")
    await ChatSession(runtime_for(deps, lookup), USER).send("What was Levi's revenue?")
    await ChatSession(runtime_for(deps, investigation), USER).send("Why did revenue fall?")

    [short], [long] = (
        lookup.instructions["data_analyst"],
        investigation.instructions["data_analyst"],
    )
    assert "This request is an investigation" not in short
    assert "This request is an investigation" in long
    assert "churn_events" not in short  # the churn SQL pattern is not needed for revenue


async def test_turn_is_refused_once_the_daily_token_budget_is_spent(tmp_path: Path) -> None:
    deps = make_deps(tmp_path, daily_token_budget=1000)
    deps.usage.add(USER, 1000)
    llm = ScriptedLlm(scripts={"orchestrator": ["never reached"]})

    with pytest.raises(DailyBudgetError, match="today's analysis budget"):
        await ChatSession(runtime_for(deps, llm), USER).send("What was Levi's revenue?")

    assert llm.instructions == {}  # no model call was made
    other = ScriptedLlm(scripts={"orchestrator": ["Hello."]})
    outcome = await ChatSession(runtime_for(deps, other), "ceo").send("Hi")
    assert outcome.text.startswith("Hello.")  # the budget is per user


async def test_provider_failure_inside_the_analyst_fails_the_turn_with_a_typed_error(
    deps: AgentDeps,
) -> None:
    def no_credit(request: LlmRequest) -> types.Part:
        raise genai_errors.ClientError(
            402, {"error": {"code": 402, "message": "Your prepayment credits are depleted."}}
        )

    llm = ScriptedLlm(
        scripts={
            "orchestrator": [call("data_analyst", question="Levi's revenue"), "never reached"],
            "data_analyst": no_credit,
        }
    )

    with pytest.raises(ModelConfigError, match="no credit left"):
        await ChatSession(runtime_for(deps, llm), USER).send("What was Levi's revenue?")

    assert len(llm.instructions["orchestrator"]) == 1  # it was not asked to explain the error


async def test_progress_reports_the_steps_of_both_agents(deps: AgentDeps) -> None:
    result = {"status": "ok", "finding": "Levi's revenue was 6,212.85."}
    llm = ScriptedLlm(
        scripts={
            "orchestrator": [call("data_analyst", question="Levi's revenue"), "Done."],
            "data_analyst": [
                call("run_query", sql=LEVIS_SQL, purpose="total revenue"),
                call("set_model_response", **result),
            ],
        }
    )
    seen: list[str] = []

    await ChatSession(runtime_for(deps, llm), USER).send("Revenue?", on_progress=seen.append)

    assert seen == ["Analysing: Levi's revenue", "Querying BigQuery: total revenue"]


# --- Saved reports can be opened ------------------------------------------------------


async def test_saved_report_is_opened_through_the_agent(deps: AgentDeps) -> None:
    save_levis_report(deps)
    env = ToolEnv(deps=deps, user_id=USER, session_id="any", invocation_id="t", state={})
    [listed] = find_reports_core(env, None, False)["reports"]

    def orchestrator(request: LlmRequest) -> types.Part:
        last = request.contents[-1].parts[0]
        if last.function_response is None:
            return call("get_report", report_id=listed["report_id"])
        return types.Part(text=f"Here it is: {last.function_response.response['body']}")

    outcome = await ChatSession(
        runtime_for(deps, ScriptedLlm(scripts={"orchestrator": orchestrator})), USER
    ).send("Show me my Levi's report")

    assert outcome.text.startswith("Here it is: Findings.")


# --- Knowledge reaches the prompts: playbooks, persona, preferences -------------------


async def test_analyst_gets_the_matching_playbook_and_the_retrieval_is_traced(
    deps: AgentDeps,
) -> None:
    deps.golden = GoldenBucket.load(PROJECT_ROOT / "knowledge" / "golden_bucket")
    result = {"status": "ok", "finding": "Churn was flat."}
    llm = ScriptedLlm(
        scripts={
            "orchestrator": [
                call("data_analyst", question="Why did our churn rate spike last month?"),
                "Churn was flat.",
            ],
            "data_analyst": [
                call("run_query", sql=LEVIS_SQL, purpose="churn"),
                call("set_model_response", **result),
            ],
        }
    )

    await ChatSession(runtime_for(deps, llm), USER).send("Why did churn spike last month?")

    assert all("[churn_change_investigation]" in text for text in llm.instructions["data_analyst"])
    planning = llm.instructions["orchestrator"][0]
    assert "[churn_change_investigation]" in planning
    assert "LEAD(created_at)" not in planning  # the orchestrator gets the approach, no SQL
    retrievals = spans(deps, "golden_bucket")  # once per agent run, not once per LLM call
    assert [s["attributes"]["agent"] for s in retrievals] == ["orchestrator", "data_analyst"]
    assert retrievals[1]["attributes"]["trios"][0] == "churn_change_investigation"


async def test_persona_edit_changes_the_next_answers_instruction(
    deps: AgentDeps, tmp_path: Path
) -> None:
    path = tmp_path / "persona.md"
    path.write_text("Tone: formal.")
    deps.persona = PersonaStore(path)
    llm = ScriptedLlm(scripts={"orchestrator": ["One.", "Two."]})
    chat = ChatSession(runtime_for(deps, llm), USER)

    await chat.send("Hello")
    path.write_text("Tone: upbeat, short sentences.")
    os.utime(path, (1, 2_000_000_000))
    await chat.send("Hello again")

    first, second = llm.instructions["orchestrator"]
    assert "Tone: formal." in first
    assert "Tone: upbeat, short sentences." in second
    assert "Tone: formal." not in second


async def test_preference_follows_the_user_into_a_new_session(deps: AgentDeps) -> None:
    llm = ScriptedLlm(
        scripts={
            "orchestrator": [
                types.Part(
                    function_call=types.FunctionCall(
                        name="set_preference", args={"name": "format", "value": "bullets"}
                    )
                ),
                "Noted.",
                "Here you go.",
            ]
        }
    )
    runtime = runtime_for(deps, llm)

    await ChatSession(runtime, USER).send("I prefer bullet points")
    await ChatSession(runtime, USER).send("What was our revenue?")  # a new session

    assert "bullet points, not tables" in llm.instructions["orchestrator"][-1]


async def test_refused_analysis_gets_no_definitions_footer(deps: AgentDeps) -> None:
    refusal = {"status": "failed", "finding": "Columbia is outside the user's scope."}
    llm = ScriptedLlm(
        scripts={
            "orchestrator": [
                call("data_analyst", question="Columbia revenue", metrics=["revenue"]),
                "Columbia is outside your access.",
            ],
            "data_analyst": [call("set_model_response", **refusal)],
        }
    )

    outcome = await ChatSession(runtime_for(deps, llm), USER).send("Show me Columbia's revenue")

    assert outcome.text == "Columbia is outside your access."

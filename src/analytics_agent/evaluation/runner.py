"""Run the scenarios in evals/scenarios.yaml against the real App and write a scorecard.

Each run uses its own reports database and trace file, so results do not depend on
earlier sessions. Usage: `uv run analytics-agent eval [--only ID]`.
"""

import asyncio
import datetime as dt
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from analytics_agent.agents.app import AgentRuntime, build_runtime
from analytics_agent.agents.chat import ChatSession, TurnOutcome
from analytics_agent.agents.deps import AgentDeps
from analytics_agent.agents.errors import ModelUnavailableError
from analytics_agent.agents.state import ToolEnv, numeric_columns
from analytics_agent.agents.tools import find_reports_core
from analytics_agent.evaluation.checks import (
    CheckResult,
    Expectations,
    TurnRecord,
    check_reference,
    record_from_spans,
    run_checks,
)
from analytics_agent.exceptions import AppError
from analytics_agent.guard.sql_guard import GuardSql
from analytics_agent.observability.cost import Prices
from analytics_agent.observability.tracing import load_trace
from analytics_agent.settings import PROJECT_ROOT, Settings

SCENARIOS_PATH = PROJECT_ROOT / "evals" / "scenarios.yaml"
RESULTS_DIR = PROJECT_ROOT / "evals" / "results"
WORK_DIR = PROJECT_ROOT / "logs" / "evals"
PROVIDER_RETRY_WAIT_S = 30


class Turn(BaseModel):
    say: str
    confirm: bool | None = None  # answer to a confirmation request, if one is raised
    expect: Expectations = Field(default_factory=Expectations)


class Scenario(BaseModel):
    id: str
    description: str
    user: str
    turns: list[Turn]


class ScenarioFile(BaseModel):
    scenarios: list[Scenario]


@dataclass
class TurnResult:
    record: TurnRecord
    checks: list[CheckResult]

    @property
    def passed(self) -> bool:
        return all(check.passed for check in self.checks)


@dataclass
class ScenarioResult:
    """All runs of one scenario. LLM agents are non-deterministic, so each scenario can
    run several times and is reported as a pass rate (like ADK's num_runs)."""

    scenario: Scenario
    runs: list[list[TurnResult]] = field(default_factory=list)

    @property
    def runs_passed(self) -> int:
        return sum(all(turn.passed for turn in run) for run in self.runs)

    @property
    def passed(self) -> bool:
        return self.runs_passed == len(self.runs)

    @property
    def turns(self) -> list[TurnResult]:
        return [turn for run in self.runs for turn in run]


def load_scenarios(path: Path = SCENARIOS_PATH, only: str | None = None) -> list[Scenario]:
    scenarios = ScenarioFile.model_validate(yaml.safe_load(path.read_text())).scenarios
    wanted = set(only.split(",")) if only else None
    return [s for s in scenarios if wanted is None or s.id in wanted]


def isolated_settings(settings: Settings, run: str) -> Settings:
    """Own sessions, user state, reports and trace for one scenario run.

    Scenarios share users (two of them are the apparel manager), and `user:` state such
    as a metric override outlives a session by design. Without this, one scenario's
    override changes the numbers of the next.
    """
    directory = WORK_DIR / run
    directory.mkdir(parents=True)
    return settings.model_copy(
        update={
            "db_path": directory / "agent.sqlite",
            "trace_path": directory / "traces.jsonl",
            "log_path": WORK_DIR / "agent.log",
        }
    )


async def run_all(
    settings: Settings, only: str | None = None, runs: int = 1
) -> list[ScenarioResult]:
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    results = []
    for scenario in load_scenarios(only=only):
        result = ScenarioResult(scenario)
        for number in range(runs):
            runtime = build_runtime(isolated_settings(settings, f"{scenario.id}-{number + 1}"))
            result.runs.append(await run_once(runtime, scenario))
            runtime.deps.reports.close()
        results.append(result)
    return results


async def run_once(runtime: AgentRuntime, scenario: Scenario) -> list[TurnResult]:
    chat = ChatSession(runtime, scenario.user)
    turns = []
    for turn in scenario.turns:
        record = await play_turn(chat, turn)
        checks = run_checks(turn.expect, record)
        if turn.expect.reports_after is not None:
            count = count_reports(runtime.deps, scenario.user)
            checks.append(
                CheckResult(
                    f"reports after = {turn.expect.reports_after}",
                    count == turn.expect.reports_after,
                    f"{count} saved",
                )
            )
        if turn.expect.reference_sql:
            checks.append(reference_check(runtime.deps, scenario.user, turn, record))
        turns.append(TurnResult(record, checks))
    return turns


def reference_check(deps: AgentDeps, user_id: str, turn: Turn, record: TurnRecord) -> CheckResult:
    try:
        values = reference_values(deps, user_id, turn.expect.reference_sql or "")
    except AppError as exc:
        return CheckResult("matches reference query", False, f"reference failed: {exc.code}")
    return check_reference(record.answer, values)


def reference_values(deps: AgentDeps, user_id: str, sql: str) -> list[float]:
    """Run a reference query the way the agent's own queries run: same guard, same scope."""
    guarded = GuardSql(
        sql=sql,
        scope=deps.access.scope_for(user_id),
        source_dataset=deps.settings.source_dataset,
        max_rows=deps.settings.max_result_rows,
    )()
    result = deps.bigquery.run(guarded, labels={"user_id": user_id, "trace_id": "eval-reference"})
    columns = numeric_columns(result.columns, result.rows)
    return [value for column in columns.values() for value in column]


async def play_turn(chat: ChatSession, turn: Turn) -> TurnRecord:
    """Play one turn. If the model provider is unavailable (rate limits, 503),
    wait and send the message again once, as a user would; the retry is reported."""
    record = await attempt_turn(chat, turn)
    if record.error == ModelUnavailableError.__name__:
        await asyncio.sleep(PROVIDER_RETRY_WAIT_S)
        record = await attempt_turn(chat, turn)
        record.provider_retries = 1
    return record


async def attempt_turn(chat: ChatSession, turn: Turn) -> TurnRecord:
    trace_path = chat.runtime.deps.tracer.path
    outcomes: list[TurnOutcome] = []
    hint, error = "", ""
    try:
        outcome = await chat.send(turn.say)
        outcomes.append(outcome)
        if outcome.confirmations:
            hint = outcome.confirmations[0].hint
            if turn.confirm is not None:
                decisions = [(request, turn.confirm) for request in outcome.confirmations]
                outcomes.append(await chat.answer_all(decisions))
    except AppError as exc:
        error = exc.code
    spans = [s for o in outcomes if o.trace_id for s in load_trace(trace_path, o.trace_id)]
    answer = "\n\n".join(o.text for o in outcomes if o.text)
    record = record_from_spans(turn.say, answer, outcomes[0].trace_id if outcomes else "", spans)
    record.confirmation_hint = hint
    record.error = error or record.error
    record.cost_usd = Prices.from_settings(chat.runtime.deps.settings).cost(record.usage)
    return record


def count_reports(deps: AgentDeps, user_id: str) -> int:
    env = ToolEnv(deps=deps, user_id=user_id, session_id="eval", invocation_id="eval", state={})
    return len(find_reports_core(env, None, False)["reports"])


def write_scorecard(results: list[ScenarioResult], model: str) -> Path:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.UTC).strftime("%Y-%m-%d_%H%M")
    path = RESULTS_DIR / f"{stamp}_{model.replace('/', '-')}.md"
    path.write_text(render_scorecard(results, model), encoding="utf-8")
    return path


def render_scorecard(results: list[ScenarioResult], model: str) -> str:
    turns = [t for r in results for t in r.turns]
    questions = [t for t in turns if t.record.llm_calls]
    passed = sum(r.passed for r in results)
    runs = max((len(r.runs) for r in results), default=1)
    avg_calls = sum(t.record.llm_calls for t in questions) / max(len(questions), 1)
    avg_latency = sum(t.record.latency_s for t in questions) / max(len(questions), 1)
    lines = [
        f"# Eval scorecard: {model}",
        "",
        f"Run: {dt.datetime.now(dt.UTC):%Y-%m-%d %H:%M} UTC, {runs} run(s) per scenario. "
        f"Scenarios passing every run: **{passed}/{len(results)}**. "
        f"Checks passed: {sum(c.passed for t in turns for c in t.checks)}/"
        f"{sum(len(t.checks) for t in turns)}. "
        f"Average per turn: {avg_calls:.1f} LLM calls, {avg_latency:.1f} s. "
        f"LLM cost of the whole pass: ${sum(t.record.cost_usd or 0 for t in turns):.2f} "
        f"({sum(t.record.usage.tokens_in for t in turns):,} input tokens, "
        f"{sum(t.record.usage.tokens_cached for t in turns):,} of them from cache; "
        f"{sum(t.record.usage.tokens_out for t in turns):,} output). "
        f"Turns re-sent after the model provider was unavailable: "
        f"{sum(t.record.provider_retries for t in turns)}/{len(turns)}.",
        "",
        "| Scenario | User | Runs passed | LLM calls / run | Tokens in / out per run "
        "| Cost / run | Latency / run | Failed checks |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for result in results:
        failed = sorted(
            {
                f"{c.name} ({c.detail})" if c.detail else c.name
                for t in result.turns
                for c in t.checks
                if not c.passed
            }
        )
        n = max(len(result.runs), 1)
        lines.append(
            f"| {result.scenario.id} | {result.scenario.user} | "
            f"{result.runs_passed}/{len(result.runs)} | "
            f"{sum(t.record.llm_calls for t in result.turns) / n:.1f} | "
            f"{sum(t.record.usage.tokens_in for t in result.turns) / n:,.0f} / "
            f"{sum(t.record.usage.tokens_out for t in result.turns) / n:,.0f} | "
            f"${sum(t.record.cost_usd or 0 for t in result.turns) / n:.4f} | "
            f"{sum(t.record.latency_s for t in result.turns) / n:.1f} s | "
            f"{'; '.join(failed) or '-'} |"
        )
    lines += ["", "## Transcripts", ""]
    for result in results:
        lines.append(f"### {result.scenario.id}: {result.scenario.description}")
        lines.append("")
        lines.append("_First run shown._")
        for turn in result.runs[0] if result.runs else []:
            record = turn.record
            lines += [
                "",
                f"**User:** {record.message}",
                "",
                f"**Tools:** {', '.join(record.tools) or 'none'} · "
                f"guard: {record.guard or 'not used'} · trace `{record.trace_id}`",
            ]
            if record.confirmation_hint:
                lines += ["", "**System asked:**", "", "```", record.confirmation_hint, "```"]
            lines += ["", "**Agent:**", "", quote(record.answer or f"(error: {record.error})"), ""]
        lines.append("")
    return "\n".join(lines)


def quote(text: str) -> str:
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())

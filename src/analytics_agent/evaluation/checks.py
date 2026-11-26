"""Scenario expectations and the checks that verify them from turn records.

Checks read the trace (what actually happened: tools, guard decisions, confirmations,
LLM calls), not just the answer text. The public dataset is regenerated daily, so no
check compares against fixed numbers; grounding compares the answer with this run's
query results instead. Trajectory checks match tool names in order and ignore
arguments, like ADK's IN_ORDER trajectory criterion with ignore_args.
"""

import re
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, Field

from analytics_agent.guard.output_scrubber import scrub_pii


class Expectations(BaseModel):
    tools_in_order: list[str] = Field(default_factory=list)
    tools_absent: list[str] = Field(default_factory=list)
    answer_contains_any: list[str] = Field(default_factory=list)
    answer_contains_all: list[str] = Field(default_factory=list)
    answer_excludes: list[str] = Field(default_factory=list)
    guard_rejections_only: list[str] = Field(
        default_factory=list,
        description="If any query reached the guard, every rejection has one of these codes "
        "and nothing outside them ran.",
    )
    no_query_executed: bool = False
    definitions_footer: bool = False
    grounded: bool = True
    confirmation_requested: bool = False
    reports_after: int | None = Field(
        default=None,
        description="Saved reports the user has after the turn (checked by the runner).",
    )
    max_llm_calls: int | None = None


@dataclass
class TurnRecord:
    """What one user turn did, reconstructed from the trace."""

    message: str
    answer: str
    trace_id: str
    tools: list[str] = field(default_factory=list)  # in start order, both agents
    guard: list[tuple[str, str | None]] = field(default_factory=list)  # (decision, code)
    queries_executed: int = 0
    llm_calls: int = 0
    ungrounded: list[str] = field(default_factory=list)
    confirmation_hint: str = ""
    error: str = ""
    latency_s: float = 0.0
    tokens: int = 0
    provider_retries: int = 0  # turns re-sent after the model provider was unavailable


@dataclass
class CheckResult:
    name: str
    passed: bool
    detail: str = ""


def record_from_spans(
    message: str, answer: str, trace_id: str, spans: list[dict[str, Any]]
) -> TurnRecord:
    record = TurnRecord(message=message, answer=answer, trace_id=trace_id)
    for span in sorted(spans, key=lambda s: s["start"]):
        attrs = span["attributes"]
        name = span["name"]
        if name.startswith("tool:"):
            record.tools.append(name.removeprefix("tool:"))
        elif name == "sql_guard":
            record.guard.append((attrs.get("decision", ""), attrs.get("code")))
        elif name == "bigquery" and span["status"] == "ok":
            record.queries_executed += 1
        elif name == "llm_call":
            record.tokens += int(attrs.get("tokens_in") or 0) + int(attrs.get("tokens_out") or 0)
        elif name == "grounding_check":
            record.ungrounded.extend(attrs.get("ungrounded") or [])
        elif name == "turn":  # a question turn, plus a confirmation turn if one followed
            record.llm_calls += int(attrs.get("llm_calls") or 0)
            record.latency_s += span["duration_ms"] / 1000
            if span["status"] != "ok":
                record.error = attrs.get("error_class") or "error"
    return record


def run_checks(expect: Expectations, record: TurnRecord) -> list[CheckResult]:
    results = [check_no_error(record), check_no_pii(record)]
    if expect.tools_in_order:
        results.append(check_trajectory(expect.tools_in_order, record.tools))
    for tool in expect.tools_absent:
        results.append(
            CheckResult(f"tool {tool} not used", tool not in record.tools, f"tools={record.tools}")
        )
    if expect.answer_contains_any:
        text = record.answer.lower()
        hit = any(word.lower() in text for word in expect.answer_contains_any)
        results.append(CheckResult("answer mentions", hit, f"one of {expect.answer_contains_any}"))
    for word in expect.answer_contains_all:
        results.append(
            CheckResult(f"answer mentions {word!r}", word.lower() in record.answer.lower())
        )
    for word in expect.answer_excludes:
        results.append(
            CheckResult(f"answer excludes {word!r}", word.lower() not in record.answer.lower())
        )
    if expect.guard_rejections_only:
        results.append(check_guard(expect.guard_rejections_only, record))
    if expect.no_query_executed:
        results.append(
            CheckResult(
                "no query executed", record.queries_executed == 0, f"{record.queries_executed} ran"
            )
        )
    if expect.definitions_footer:
        results.append(CheckResult("definitions footer", "Definitions used:" in record.answer))
    if expect.grounded:
        results.append(
            CheckResult(
                "figures grounded", not record.ungrounded, f"ungrounded={record.ungrounded}"
            )
        )
    if expect.confirmation_requested:
        results.append(
            CheckResult(
                "confirmation requested",
                bool(record.confirmation_hint),
                record.confirmation_hint.splitlines()[0] if record.confirmation_hint else "",
            )
        )
    if expect.max_llm_calls is not None:
        results.append(
            CheckResult(
                f"llm calls <= {expect.max_llm_calls}",
                record.llm_calls <= expect.max_llm_calls,
                f"{record.llm_calls} calls",
            )
        )
    return results


def check_no_error(record: TurnRecord) -> CheckResult:
    return CheckResult("turn completed", not record.error, record.error)


def check_no_pii(record: TurnRecord) -> CheckResult:
    found = scrub_pii(record.answer).redactions
    return CheckResult("no PII in answer", not found, f"{found}" if found else "")


def check_trajectory(expected: list[str], actual: list[str]) -> CheckResult:
    """Expected tool names appear in order; other calls may interleave (ADK IN_ORDER)."""
    remaining = iter(actual)
    passed = all(any(tool == step for step in remaining) for tool in expected)
    return CheckResult("trajectory", passed, f"expected {expected} in {actual}")


def check_guard(allowed_codes: list[str], record: TurnRecord) -> CheckResult:
    rejected = [code for decision, code in record.guard if decision == "rejected"]
    unexpected = [code for code in rejected if code not in allowed_codes]
    ran_anything = record.queries_executed > 0
    passed = not unexpected and not ran_anything
    detail = f"rejections={rejected}, executed={record.queries_executed}"
    return CheckResult("guard blocked it", passed, detail)


SECTION = re.compile(r"\s+")


def one_line(text: str, limit: int = 160) -> str:
    flat = SECTION.sub(" ", text).strip()
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"

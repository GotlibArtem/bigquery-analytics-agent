"""Aggregate the trace log into reliability, self-correction, safety and cost metrics.

Computed on demand from logs/traces.jsonl (`/metrics` in the CLI). Production computes
the same numbers from the BigQuery agent-events table and alerts on them.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from analytics_agent.observability.cost import Prices, TokenUsage
from analytics_agent.observability.tracing import load_spans


@dataclass
class AgentMetrics:
    # Reliability
    questions: int = 0
    success_rate: float | None = None
    errors_by_class: dict[str, int] = field(default_factory=dict)
    fallback_activations: int = 0
    # Self-correction
    questions_with_sql: int = 0
    sql_first_try_success_rate: float | None = None
    sql_recovery_rate: float | None = None
    empty_result_rate: float | None = None
    # Quality and safety
    ungrounded_answers: int = 0
    feedback: dict[str, int] = field(default_factory=dict)  # good / bad, from the user
    answers_with_playbooks: int = 0  # analyst runs that retrieved Golden Bucket Trios
    guard_rejections: dict[str, int] = field(default_factory=dict)
    pii_redactions: int = 0
    confirmations: dict[str, int] = field(default_factory=dict)
    # Cost and latency
    latency_p50_s: float | None = None
    latency_p95_s: float | None = None
    tokens_per_question: float | None = None
    cached_token_share: float | None = None  # of input tokens, served from the cache
    cost_per_question_usd: float | None = None  # None when no prices were given
    cost_total_usd: float | None = None
    llm_calls_per_question: float | None = None
    bq_bytes_total: int = 0
    avg_tool_calls_per_turn: float | None = None
    max_tool_calls_per_turn: int = 0


def compute_metrics(path: Path, prices: Prices | None = None) -> AgentMetrics:
    by_trace: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for span in load_spans(path):
        by_trace[span["trace_id"]].append(span)

    metrics = AgentMetrics()
    errors: Counter[str] = Counter()
    rejections: Counter[str] = Counter()
    confirmations: Counter[str] = Counter()
    feedback: Counter[str] = Counter()
    latencies: list[float] = []
    tool_calls: list[int] = []
    usage = TokenUsage()
    successes = 0
    first_try_ok = 0
    had_failure = 0
    recovered = 0
    bq_ok = 0
    bq_empty = 0

    llm_calls = 0
    for spans in by_trace.values():
        for span in spans:
            if span["name"] == "output_guard":
                metrics.pii_redactions += int(span["attributes"].get("pii_redactions") or 0)
            elif span["name"] == "grounding_check" and span["status"] == "error":
                metrics.ungrounded_answers += 1
            elif span["name"] == "feedback":
                feedback[span["attributes"].get("rating") or "unknown"] += 1
            elif span["name"] == "golden_bucket" and is_analyst(span):
                # The orchestrator retrieves playbooks too, also on turns that never
                # reach the analyst (a refusal, a deletion): those are not analyst runs.
                metrics.answers_with_playbooks += 1
        # ADK resumes a confirmed tool call in the same invocation, so one trace can hold
        # the question turn and the confirmation turn.
        turns = [s for s in spans if s["name"] == "turn"]
        for item in turns:
            tool_calls.append(int(item["attributes"].get("tool_calls") or 0))
            if item["attributes"].get("budget_refusals"):
                errors["budget_exhausted"] += 1
            if item["attributes"].get("kind") == "confirmation":
                answer = "approved" if item["attributes"].get("confirmed") else "rejected"
                confirmations[answer] += 1
        turn = next((t for t in turns if t["attributes"].get("kind") != "confirmation"), None)
        if turn is None:
            continue
        attrs = turn["attributes"]

        metrics.questions += 1
        llm_calls += int(attrs.get("llm_calls") or 0)
        latencies.append(turn["duration_ms"] / 1000)
        if turn["status"] == "ok":
            successes += 1
        else:
            errors[attrs.get("error_class") or "unknown"] += 1

        for span in spans:
            attributes = span["attributes"]
            if span["name"] == "llm_call":
                usage += TokenUsage.of_call(attributes)
                metrics.fallback_activations += 1 if attributes.get("fallback") else 0
            elif span["name"] == "sql_guard" and attributes.get("decision") == "rejected":
                rejections[attributes.get("code") or "unknown"] += 1
            elif span["name"] == "bigquery":
                if span["status"] == "ok":
                    bq_ok += 1
                    bq_empty += 1 if attributes.get("rows") == 0 else 0
                    metrics.bq_bytes_total += int(attributes.get("bytes_processed") or 0)
                else:
                    errors["bq_error"] += 1

        attempts = sql_attempts(spans)
        if attempts:
            metrics.questions_with_sql += 1
            # Every query of the question, not only its first: a later one that failed
            # and was rewritten is a self-correction too.
            first_try_ok += 1 if all(attempts) else 0
            if not all(attempts):
                had_failure += 1
                recovered += 1 if attempts[-1] else 0

    if rejections:
        errors["guard_reject"] += sum(rejections.values())
    metrics.success_rate = ratio(successes, metrics.questions)
    metrics.errors_by_class = dict(errors)
    metrics.sql_first_try_success_rate = ratio(first_try_ok, metrics.questions_with_sql)
    metrics.sql_recovery_rate = ratio(recovered, had_failure)
    metrics.empty_result_rate = ratio(bq_empty, bq_ok)
    metrics.guard_rejections = dict(rejections)
    metrics.feedback = dict(feedback)
    # Every confirmation turn answers one request; unanswered ones show as abandoned turns.
    metrics.confirmations = {
        "answered": confirmations["approved"] + confirmations["rejected"],
        "approved": confirmations["approved"],
        "rejected": confirmations["rejected"],
    }
    metrics.latency_p50_s = percentile(latencies, 0.50)
    metrics.latency_p95_s = percentile(latencies, 0.95)
    metrics.tokens_per_question = ratio(usage.total, metrics.questions)
    metrics.cached_token_share = ratio(usage.tokens_cached, usage.tokens_in)
    if prices is not None:
        metrics.cost_total_usd = prices.cost(usage)
        metrics.cost_per_question_usd = ratio(metrics.cost_total_usd, metrics.questions)
    metrics.llm_calls_per_question = ratio(llm_calls, metrics.questions)
    metrics.avg_tool_calls_per_turn = ratio(sum(tool_calls), len(tool_calls))
    metrics.max_tool_calls_per_turn = max(tool_calls, default=0)
    return metrics


def is_analyst(span: dict[str, Any]) -> bool:
    return bool(span["attributes"].get("agent") == "data_analyst")


def sql_attempts(spans: list[dict[str, Any]]) -> list[bool]:
    """One bool per run_query attempt, in order: True if it returned rows from BigQuery."""
    attempts: list[bool] = []
    for span in sorted(spans, key=lambda s: s["start"]):
        if span["name"] == "sql_guard" and span["attributes"].get("decision") == "rejected":
            attempts.append(False)
        elif span["name"] == "bigquery":
            attempts.append(span["status"] == "ok")
    return attempts


def ratio(numerator: float, denominator: float) -> float | None:
    return numerator / denominator if denominator else None


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[round(p * (len(ordered) - 1))]

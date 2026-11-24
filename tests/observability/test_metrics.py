import json
from pathlib import Path
from typing import Any

import pytest

from analytics_agent.observability.metrics import compute_metrics
from analytics_agent.observability.tracing import Tracer, load_trace


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def span(trace: str, name: str, status: str = "ok", duration_ms: int = 0, **attrs: Any) -> str:
    return json.dumps(
        {
            "trace_id": trace,
            "span_id": f"{trace}-{name}-{len(attrs)}",
            "parent_id": None,
            "name": name,
            "start": 0,
            "end": duration_ms / 1000,
            "status": status,
            "duration_ms": duration_ms,
            "attributes": attrs,
        }
    )


@pytest.fixture
def traces(tmp_path: Path) -> Path:
    lines = [
        # t1: first-try success, one fallback
        span("t1", "llm_call", fallback=False, tokens_in=1000, tokens_out=100),
        span("t1", "llm_call", fallback=True, tokens_in=500, tokens_out=50),
        span("t1", "sql_guard", decision="allowed"),
        span("t1", "bigquery", rows=3, bytes_processed=1_000_000),
        span(
            "t1",
            "turn",
            duration_ms=4000,
            kind="question",
            tool_calls=3,
            sql_failures=0,
            budget_exhausted=0,
            pii_redactions=0,
            confirmations_requested=0,
        ),
        # t2: guard rejection, then recovery with an empty result
        span("t2", "sql_guard", "error", decision="rejected", code="ForbiddenColumnError"),
        span("t2", "sql_guard", decision="allowed"),
        span("t2", "bigquery", rows=0, bytes_processed=3_000_000),
        span(
            "t2",
            "turn",
            duration_ms=8000,
            kind="question",
            tool_calls=5,
            sql_failures=1,
            budget_exhausted=0,
            pii_redactions=0,
            confirmations_requested=1,
        ),
        # t3: confirmation turn, user said no
        span(
            "t3",
            "turn",
            duration_ms=1000,
            kind="confirmation",
            confirmed=False,
            tool_calls=1,
            sql_failures=0,
            budget_exhausted=0,
            pii_redactions=0,
            confirmations_requested=0,
        ),
        # t4: model unavailable, budget exhausted
        span(
            "t4",
            "turn",
            "error",
            duration_ms=2000,
            kind="question",
            error_class="llm_error",
            tool_calls=12,
            sql_failures=3,
            budget_exhausted=1,
            pii_redactions=1,
            confirmations_requested=0,
        ),
    ]
    path = tmp_path / "traces.jsonl"
    path.write_text("\n".join(lines) + "\n")
    return path


def test_compute_metrics_reliability(traces: Path) -> None:
    metrics = compute_metrics(traces)

    assert metrics.questions == 3
    assert metrics.success_rate == pytest.approx(2 / 3)
    assert metrics.errors_by_class == {"llm_error": 1, "guard_reject": 1, "budget_exhausted": 1}
    assert metrics.fallback_activations == 1


def test_compute_metrics_self_correction(traces: Path) -> None:
    metrics = compute_metrics(traces)

    assert metrics.questions_with_sql == 2
    assert metrics.sql_first_try_success_rate == pytest.approx(0.5)
    assert metrics.sql_recovery_rate == pytest.approx(1.0)
    assert metrics.empty_result_rate == pytest.approx(0.5)


def test_compute_metrics_safety_and_cost(traces: Path) -> None:
    metrics = compute_metrics(traces)

    assert metrics.guard_rejections == {"ForbiddenColumnError": 1}
    assert metrics.pii_redactions == 1
    assert metrics.confirmations == {"requested": 1, "approved": 0, "rejected": 1}
    assert metrics.bq_bytes_total == 4_000_000
    assert metrics.tokens_per_question == pytest.approx(1650 / 3)
    assert metrics.max_tool_calls_per_turn == 12


def test_compute_metrics_latency_percentiles(traces: Path) -> None:
    metrics = compute_metrics(traces)

    assert metrics.latency_p50_s == pytest.approx(4.0)
    assert metrics.latency_p95_s == pytest.approx(8.0)


def test_compute_metrics_empty_log_is_zeroes(tmp_path: Path) -> None:
    metrics = compute_metrics(tmp_path / "missing.jsonl")

    assert metrics.questions == 0
    assert metrics.success_rate is None


def test_tracer_writes_turn_with_children_and_redacts(tmp_path: Path) -> None:
    clock = Clock()
    tracer = Tracer(tmp_path / "t.jsonl", clock=clock)
    turn = tracer.start_turn("s1", "ceo", "email me at jane@example.com")
    child = tracer.start_span("tool:run_query")
    clock.now += 1.5
    tracer.finish(child, rows=3)
    tracer.end_turn("ok", kind="question")

    spans = load_trace(tmp_path / "t.jsonl", turn.trace_id[:8])

    assert [s["name"] for s in spans] == ["turn", "tool:run_query"]
    assert spans[1]["parent_id"] == spans[0]["span_id"]
    assert spans[1]["duration_ms"] == 1500
    assert "jane@example.com" not in spans[0]["attributes"]["message"]

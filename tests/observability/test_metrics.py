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


def turn(trace: str, status: str = "ok", duration_ms: int = 1000, **attrs: Any) -> str:
    defaults = {"kind": "question", "llm_calls": 4, "tool_calls": 2, "budget_refusals": 0}
    return span(trace, "turn", status, duration_ms, **{**defaults, **attrs})


@pytest.fixture
def traces(tmp_path: Path) -> Path:
    lines = [
        # t1: first-try success, one fallback
        span("t1", "llm_call", fallback=False, tokens_in=1000, tokens_out=100),
        span("t1", "llm_call", fallback=True, tokens_in=500, tokens_out=50),
        span("t1", "sql_guard", decision="allowed"),
        span("t1", "bigquery", rows=3, bytes_processed=1_000_000),
        span("t1", "output_guard", pii_redactions=0),
        turn("t1", duration_ms=4000, llm_calls=4),
        # t2: guard rejection, recovery with an empty result, an ungrounded figure
        span("t2", "sql_guard", "error", decision="rejected", code="ForbiddenColumnError"),
        span("t2", "sql_guard", decision="allowed"),
        span("t2", "bigquery", rows=0, bytes_processed=3_000_000),
        span("t2", "grounding_check", "error", ungrounded=["$1.00"]),
        turn("t2", duration_ms=8000, llm_calls=6, tool_calls=5),
        # t3: a delete question and, in the same trace, its confirmation turn (user said no)
        turn("t3", duration_ms=1000, llm_calls=2, tool_calls=1),
        turn("t3", kind="confirmation", confirmed=False, llm_calls=1, tool_calls=1),
        # t4: model unavailable after the budget refused calls; a scrubber hit
        span("t4", "output_guard", "error", pii_redactions=1),
        turn(
            "t4",
            "error",
            2000,
            error_class="llm_error",
            llm_calls=8,
            tool_calls=10,
            budget_refusals=2,
        ),
    ]
    path = tmp_path / "traces.jsonl"
    path.write_text("\n".join(lines) + "\n")
    return path


def test_compute_metrics_reliability(traces: Path) -> None:
    metrics = compute_metrics(traces)

    assert metrics.questions == 4
    assert metrics.success_rate == pytest.approx(3 / 4)
    assert metrics.errors_by_class == {"llm_error": 1, "guard_reject": 1, "budget_exhausted": 1}
    assert metrics.fallback_activations == 1


def test_compute_metrics_self_correction(traces: Path) -> None:
    metrics = compute_metrics(traces)

    assert metrics.questions_with_sql == 2
    assert metrics.sql_first_try_success_rate == pytest.approx(0.5)
    assert metrics.sql_recovery_rate == pytest.approx(1.0)
    assert metrics.empty_result_rate == pytest.approx(0.5)


def test_compute_metrics_quality_safety_and_cost(traces: Path) -> None:
    metrics = compute_metrics(traces)

    assert metrics.ungrounded_answers == 1
    assert metrics.guard_rejections == {"ForbiddenColumnError": 1}
    assert metrics.pii_redactions == 1
    assert metrics.confirmations == {"answered": 1, "approved": 0, "rejected": 1}
    assert metrics.bq_bytes_total == 4_000_000
    assert metrics.tokens_per_question == pytest.approx(1650 / 4)
    assert metrics.llm_calls_per_question == pytest.approx(20 / 4)
    assert metrics.max_tool_calls_per_turn == 10


def test_compute_metrics_latency_percentiles(traces: Path) -> None:
    metrics = compute_metrics(traces)

    assert metrics.latency_p50_s == pytest.approx(4.0)
    assert metrics.latency_p95_s == pytest.approx(8.0)


def test_compute_metrics_empty_log_is_zeroes(tmp_path: Path) -> None:
    metrics = compute_metrics(tmp_path / "missing.jsonl")

    assert metrics.questions == 0
    assert metrics.success_rate is None


def test_tracer_writes_parented_spans_and_load_trace_orders_root_first(tmp_path: Path) -> None:
    clock = Clock()
    tracer = Tracer(tmp_path / "t.jsonl", clock=clock)
    root = tracer.start_span("e-1234abcd", "turn", None, message="hi")
    child = tracer.start_span("e-1234abcd", "tool:run_query", root.span_id)
    clock.now += 1.5
    tracer.finish(child, rows=3)
    tracer.finish(root)

    spans = load_trace(tmp_path / "t.jsonl", "e-1234")

    assert [s["name"] for s in spans] == ["turn", "tool:run_query"]
    assert spans[1]["parent_id"] == spans[0]["span_id"]
    assert spans[1]["duration_ms"] == 1500


def test_compute_metrics_query_failed_after_a_good_one_is_not_right_first_time(
    tmp_path: Path,
) -> None:
    path = tmp_path / "traces.jsonl"
    lines = [
        span("t1", "bigquery", rows=3, bytes_processed=1),
        span("t1", "bigquery", "error", code="QueryInvalidError"),
        span("t1", "bigquery", rows=2, bytes_processed=1, job="second"),
        turn("t1"),
    ]
    path.write_text("\n".join(lines) + "\n")

    metrics = compute_metrics(path)

    assert metrics.sql_first_try_success_rate == pytest.approx(0.0)
    assert metrics.sql_recovery_rate == pytest.approx(1.0)


def test_compute_metrics_playbooks_are_counted_for_analyst_runs_only(tmp_path: Path) -> None:
    path = tmp_path / "traces.jsonl"
    lines = [
        # A deletion: the orchestrator's retrieval matched "report", no analysis ran.
        span("t1", "golden_bucket", agent="orchestrator", trios=["quarterly_business_report"]),
        turn("t1"),
        span("t2", "golden_bucket", agent="orchestrator", trios=["revenue_change_drivers"]),
        span("t2", "golden_bucket", agent="data_analyst", trios=["revenue_change_drivers"]),
        turn("t2"),
    ]
    path.write_text("\n".join(lines) + "\n")

    assert compute_metrics(path).answers_with_playbooks == 1

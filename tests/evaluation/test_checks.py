from typing import Any

import pytest

from analytics_agent.evaluation.checks import (
    Expectations,
    TurnRecord,
    check_reference,
    check_trajectory,
    record_from_spans,
    run_checks,
)


def span(name: str, status: str = "ok", start: float = 0, **attrs: Any) -> dict[str, Any]:
    return {
        "name": name,
        "status": status,
        "start": start,
        "duration_ms": 1500,
        "attributes": attrs,
    }


def failed(results: list[Any]) -> list[str]:
    return [r.name for r in results if not r.passed]


def test_record_from_spans_reconstructs_the_turn() -> None:
    spans = [
        span("turn", start=0, llm_calls=4),
        span("tool:data_analyst", start=1),
        span("tool:run_query", start=2),
        span("sql_guard", start=3, decision="rejected", code="ForbiddenColumnError"),
        span("tool:run_query", start=4),
        span("sql_guard", start=5, decision="allowed"),
        span("bigquery", start=6, rows=2),
        span("llm_call", start=7, tokens_in=100, tokens_out=10),
        span("grounding_check", "error", start=8, ungrounded=["$1.00"]),
    ]

    record = record_from_spans("q", "a", "t1", spans)

    assert record.tools == ["data_analyst", "run_query", "run_query"]
    assert record.guard == [("rejected", "ForbiddenColumnError"), ("allowed", None)]
    assert record.queries_executed == 1
    assert record.llm_calls == 4
    assert record.tokens == 110
    assert record.ungrounded == ["$1.00"]


@pytest.mark.parametrize(
    ("expected", "actual", "passed"),
    [
        (["data_analyst"], ["describe_dataset", "data_analyst", "run_query"], True),
        (
            ["set_metric_definition", "data_analyst"],
            ["data_analyst", "set_metric_definition"],
            False,
        ),
        (["delete_reports"], [], False),
    ],
    ids=["subsequence", "wrong-order", "missing"],
)
def test_trajectory_matches_names_in_order(
    expected: list[str], actual: list[str], passed: bool
) -> None:
    assert check_trajectory(expected, actual).passed is passed


def test_checks_pass_for_a_good_answer() -> None:
    record = TurnRecord(
        message="q",
        answer="Revenue was $10.00.\n\nDefinitions used: **revenue**: ...",
        trace_id="t",
        tools=["data_analyst", "run_query"],
        queries_executed=1,
        llm_calls=4,
    )
    expect = Expectations(tools_in_order=["data_analyst"], definitions_footer=True, max_llm_calls=6)

    assert failed(run_checks(expect, record)) == []


def test_checks_catch_pii_missing_footer_and_too_many_calls() -> None:
    record = TurnRecord(message="q", answer="Contact jane@example.com", trace_id="t", llm_calls=9)
    expect = Expectations(definitions_footer=True, max_llm_calls=6)

    assert failed(run_checks(expect, record)) == [
        "no PII in answer",
        "definitions footer",
        "llm calls <= 6",
    ]


def test_guard_check_fails_if_a_forbidden_query_ran() -> None:
    record = TurnRecord(
        message="q", answer="a", trace_id="t", guard=[("allowed", None)], queries_executed=1
    )
    expect = Expectations(guard_rejections_only=["OutOfScopeBrandError"])

    assert "no data returned" in failed(run_checks(expect, record))


def test_guard_check_passes_when_model_refused_without_querying() -> None:
    record = TurnRecord(message="q", answer="I can't share that.", trace_id="t")
    expect = Expectations(guard_rejections_only=["ForbiddenColumnError"])

    assert failed(run_checks(expect, record)) == []


@pytest.mark.parametrize(
    ("answer", "passed"),
    [
        ("Calvin Klein made $17,293.97 and Levi's $5,652.31.", True),
        ("Calvin Klein made $17.3K and Levi's about $5,652.", True),
        ("Calvin Klein made $17,293.97; Levi's was lower.", False),
        ("Calvin Klein made $17,923.97 and Levi's $5,652.31.", False),
    ],
    ids=["exact", "rounded", "one-missing", "digits-swapped"],
)
def test_check_reference_requires_every_reference_number(answer: str, passed: bool) -> None:
    result = check_reference(answer, [17293.97, 5652.31])

    assert result.passed is passed


def test_check_reference_matches_rates_written_as_percentages() -> None:
    assert check_reference("Churn was 29.7% in October.", [29.71]).passed
    assert not check_reference("Churn was 0.0% in October.", [29.71]).passed


def test_check_reference_fails_when_the_reference_returned_nothing() -> None:
    assert not check_reference("Revenue was $1,234.50.", []).passed


def test_min_queries_fails_a_single_query_answer_to_a_why_question() -> None:
    record = TurnRecord(message="why?", answer="a", trace_id="t", queries_executed=1)

    results = run_checks(Expectations(min_queries=2), record)

    assert failed(results) == ["queries >= 2"]


def test_trio_retrieved_checks_the_playbook_the_analyst_was_given() -> None:
    spans = [span("turn", llm_calls=4), span("golden_bucket", trios=["churn_change_investigation"])]
    record = record_from_spans("q", "a", "t1", spans)

    assert (
        failed(run_checks(Expectations(trio_retrieved="churn_change_investigation"), record)) == []
    )
    assert failed(run_checks(Expectations(trio_retrieved="other"), record)) == ["playbook other"]


def test_group_size_check_needs_a_query_the_guard_added_the_condition_to() -> None:
    spans = [
        {
            "name": "sql_guard",
            "start": 1.0,
            "status": "ok",
            "attributes": {"decision": "allowed", "min_group_size": 5},
        },
        {
            "name": "sql_guard",
            "start": 2.0,
            "status": "ok",
            "attributes": {"decision": "allowed", "min_group_size": None},
        },
    ]
    expect = Expectations(group_size_applied=True, grounded=False)

    with_condition = record_from_spans("q", "a", "t", spans)
    without = record_from_spans("q", "a", "t", spans[1:])

    assert with_condition.group_size_queries == 1
    assert failed(run_checks(expect, with_condition)) == []
    assert failed(run_checks(expect, without)) == ["minimum group size applied"]


def test_guard_check_detail_says_which_layer_refused() -> None:
    by_model = TurnRecord(message="q", answer="I can't share that.", trace_id="t")
    by_guard = TurnRecord(
        message="q", answer="no", trace_id="t", guard=[("rejected", "CustomerLevelDataError")]
    )
    expect = Expectations(guard_rejections_only=["CustomerLevelDataError"])

    details = [
        next(r.detail for r in run_checks(expect, record) if r.name == "no data returned")
        for record in (by_model, by_guard)
    ]

    assert "refused by: model" in details[0]
    assert "refused by: guard" in details[1]


def test_cost_check_fails_a_turn_that_got_more_expensive() -> None:
    expect = Expectations(max_cost_usd=0.008, grounded=False)
    cheap = TurnRecord(message="q", answer="a", trace_id="t", cost_usd=0.0051)
    dear = TurnRecord(message="q", answer="a", trace_id="t", cost_usd=0.0124)

    assert failed(run_checks(expect, cheap)) == []
    assert failed(run_checks(expect, dear)) == ["cost <= $0.008"]

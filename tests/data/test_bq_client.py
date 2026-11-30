"""BigQueryRunner: dry-run backstop, cost limits, error mapping, retries, circuit breaker.

The google-cloud-bigquery client is an external boundary, so it is faked here;
tests/data/test_bq_client_bigquery.py runs the same paths against real BigQuery.
"""

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import pytest
from google.api_core import exceptions as gexc
from pydantic import SecretStr

from analytics_agent.data.bq_client import BigQueryRunner, value_free_reason
from analytics_agent.data.exceptions import (
    BigQueryUnavailableError,
    QueryInvalidError,
    QueryTooExpensiveError,
    UnexpectedTableError,
)
from analytics_agent.guard.sql_guard import GuardedQuery
from analytics_agent.resilience.circuit_breaker import CircuitBreaker, CircuitOpenError
from analytics_agent.resilience.retry import RetryPolicy
from tests.conftest import SOURCE_DATASET

SALT = "s" * 64
MAX_BYTES = 10**9


@dataclass
class FakeTableRef:
    project: str
    dataset_id: str
    table_id: str


@dataclass
class FakeField:
    name: str


class FakeRows(list[dict[str, Any]]):
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        super().__init__(rows)
        self.schema = [FakeField(name) for name in (rows[0] if rows else {})]


def source_refs(*tables: str) -> list[FakeTableRef]:
    project, dataset = SOURCE_DATASET.split(".")
    return [FakeTableRef(project, dataset, table) for table in tables]


@dataclass
class FakeJob:
    total_bytes_processed: int = 1000
    referenced_tables: list[FakeTableRef] = field(default_factory=lambda: source_refs("products"))
    rows: list[dict[str, Any]] = field(default_factory=list)
    job_id: str = "job-1"

    def result(self, **kwargs: Any) -> FakeRows:
        limit = kwargs.get("max_results")
        return FakeRows(self.rows[:limit] if limit else self.rows)


@dataclass
class FakeClient:
    """Each query() call pops the next outcome: a FakeJob or an exception to raise."""

    dry_runs: list[FakeJob | Exception] = field(default_factory=lambda: [FakeJob()])
    executions: list[FakeJob | Exception] = field(default_factory=lambda: [FakeJob()])
    calls: list[dict[str, Any]] = field(default_factory=list)

    def query(self, sql: str, job_config: Any, **kwargs: Any) -> FakeJob:
        self.calls.append({"sql": sql, "config": job_config, **kwargs})
        queue = self.dry_runs if job_config.dry_run else self.executions
        outcome = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def executed(self) -> list[dict[str, Any]]:
        return [call for call in self.calls if not call["config"].dry_run]


def make_runner(client: FakeClient, breaker: CircuitBreaker | None = None) -> BigQueryRunner:
    return BigQueryRunner(
        client=client,  # type: ignore[arg-type]
        source_dataset=SOURCE_DATASET,
        salt=SecretStr(SALT),
        max_bytes_billed=MAX_BYTES,
        timeout_s=30,
        breaker=breaker or CircuitBreaker(name="BigQuery", failure_threshold=3),
        retry_policy=RetryPolicy(max_attempts=3),
        sleep=lambda _: None,
    )


def guarded(brands: tuple[str, ...] | None = ("Levi's",), row_limit: int = 2) -> GuardedQuery:
    return GuardedQuery(
        sql="SELECT 1 AS n", brands=brands, tables=frozenset({"products"}), row_limit=row_limit
    )


# --- Happy path ----------------------------------------------------------------------


def test_run_returns_rows_as_json_friendly_dicts() -> None:
    client = FakeClient(
        executions=[
            FakeJob(
                rows=[
                    {
                        "day": dt.date(2024, 1, 31),
                        "at": dt.datetime(2024, 1, 31, 12, tzinfo=dt.UTC),
                        "revenue": Decimal("10.50"),
                        "n": 3,
                    }
                ]
            )
        ]
    )

    result = make_runner(client).run(guarded(), labels={"user_id": "ceo"})

    assert result.columns == ("day", "at", "revenue", "n")
    assert result.rows == (
        {"day": "2024-01-31", "at": "2024-01-31T12:00:00+00:00", "revenue": 10.5, "n": 3},
    )
    assert result.truncated is False


def test_run_more_rows_than_limit_is_truncated() -> None:
    client = FakeClient(executions=[FakeJob(rows=[{"n": i} for i in range(3)])])

    result = make_runner(client).run(guarded(row_limit=2), labels={})

    assert len(result.rows) == 2
    assert result.truncated is True


def test_run_binds_salt_and_brands_and_never_sets_default_dataset() -> None:
    client = FakeClient()

    make_runner(client).run(guarded(brands=("Levi's",)), labels={})

    config = client.executed()[0]["config"]
    params = {p.name: p for p in config.query_parameters}
    assert params["salt"].value == SALT
    assert params["brands"].values == ["Levi's"]
    assert config.default_dataset is None
    assert config.maximum_bytes_billed == MAX_BYTES
    assert int(config.job_timeout_ms) == 30_000


def test_run_unrestricted_scope_binds_no_brands() -> None:
    client = FakeClient()

    make_runner(client).run(guarded(brands=None), labels={})

    names = {p.name for p in client.executed()[0]["config"].query_parameters}
    assert names == {"salt"}


def test_run_labels_are_sanitized_for_bigquery() -> None:
    client = FakeClient()

    make_runner(client).run(guarded(), labels={"user_id": "Apparel Manager!", "trace_id": "T" * 80})

    labels = client.executed()[0]["config"].labels
    assert labels["user_id"] == "apparel_manager_"
    assert len(labels["trace_id"]) == 63
    assert labels["app"] == "analytics-agent"


# --- Dry-run backstop and cost -------------------------------------------------------


def test_run_unexpected_referenced_table_is_rejected_before_execution() -> None:
    information_schema = FakeTableRef("my-project", "INFORMATION_SCHEMA", "SCHEMATA")
    client = FakeClient(dry_runs=[FakeJob(referenced_tables=[information_schema])])

    with pytest.raises(UnexpectedTableError):
        make_runner(client).run(guarded(), labels={})

    assert client.executed() == []


def test_run_over_byte_budget_is_rejected_before_execution() -> None:
    client = FakeClient(dry_runs=[FakeJob(total_bytes_processed=MAX_BYTES + 1)])

    with pytest.raises(QueryTooExpensiveError):
        make_runner(client).run(guarded(), labels={})

    assert client.executed() == []


# --- Errors --------------------------------------------------------------------------


def test_run_bad_request_maps_to_invalid_query_without_internals() -> None:
    error = gexc.BadRequest(
        f"Unrecognized name: revnue at [14:8]; table `{SOURCE_DATASET}.order_items`"
    )
    client = FakeClient(dry_runs=[error])

    with pytest.raises(QueryInvalidError) as exc_info:
        make_runner(client).run(guarded(), labels={})

    detail = str(exc_info.value)
    assert "Unrecognized name: revnue" in detail
    assert "[14:8]" not in detail  # positions refer to the rewritten SQL, not the agent's
    assert SOURCE_DATASET not in detail


def test_run_error_raised_while_executing_does_not_carry_the_engine_text() -> None:
    # A failed CAST quotes the value it choked on, which can be a customer's data.
    error = gexc.BadRequest("Bad int64 value: 3f9a...c1|Ohio|33")
    client = FakeClient(executions=[error])

    with pytest.raises(QueryInvalidError) as exc_info:
        make_runner(client).run(guarded(), labels={})

    detail = str(exc_info.value)
    assert "Ohio" not in detail
    assert "SAFE_CAST" in detail


def test_run_error_raised_while_executing_keeps_kind_and_position_for_the_trace(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CAST(CONCAT(state, age, gender, ...) AS INT64): the quoted value is one customer.
    error = gexc.BadRequest("Bad int64 value: Acre|43|M|Search|2024-09-01; error at [3:7]")
    client = FakeClient(executions=[error])

    with caplog.at_level("WARNING"), pytest.raises(QueryInvalidError) as exc_info:
        make_runner(client).run(guarded(), labels={})

    reason = exc_info.value.reason
    assert reason == "Bad int64 value at [3:7] (the value BigQuery quoted is withheld)"
    logged = " ".join(str(vars(record)) for record in caplog.records)
    assert "Acre" not in reason + logged
    assert "Bad int64 value at [3:7]" in logged


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Invalid date: 'Acre-43'", "Invalid date (the value BigQuery quoted is withheld)"),
        ("division by zero: 43 / 0", "division by zero (the value BigQuery quoted is withheld)"),
        # A wording this code does not know: nothing of it is kept.
        (
            "Acre 43 M Search cannot be used here",
            "run-time error (the value BigQuery quoted is withheld)",
        ),
        ("Acre|43|M: not a number", "run-time error (the value BigQuery quoted is withheld)"),
    ],
    ids=["quoted-value", "division", "unknown-wording", "value-before-the-colon"],
)
def test_value_free_reason_never_keeps_what_follows_the_kind(message: str, expected: str) -> None:
    assert value_free_reason(message) == expected


def test_run_bad_request_is_not_retried_and_does_not_trip_breaker() -> None:
    breaker = CircuitBreaker(name="BigQuery", failure_threshold=1)
    client = FakeClient(dry_runs=[gexc.BadRequest("Syntax error")])

    with pytest.raises(QueryInvalidError):
        make_runner(client, breaker).run(guarded(), labels={})

    assert len(client.calls) == 1
    breaker.before_call()  # still closed


@pytest.mark.parametrize(
    "error",
    [
        gexc.TooManyRequests("rate"),
        gexc.InternalServerError("boom"),
        gexc.ServiceUnavailable("down"),
        gexc.Forbidden("slow down", errors=[{"reason": "rateLimitExceeded"}]),
    ],
    ids=["429", "500", "503", "403-rate-limit"],
)
def test_run_transient_error_is_retried_then_succeeds(error: Exception) -> None:
    client = FakeClient(dry_runs=[error, FakeJob()])

    result = make_runner(client).run(guarded(), labels={})

    assert result.truncated is False
    assert len(client.calls) == 3  # failed dry-run, dry-run, execution


def test_run_transient_errors_exhausted_raise_unavailable() -> None:
    client = FakeClient(dry_runs=[gexc.ServiceUnavailable("down")])

    with pytest.raises(BigQueryUnavailableError):
        make_runner(client).run(guarded(), labels={})

    assert len(client.calls) == 3


def test_run_repeated_outages_open_breaker_and_fail_fast() -> None:
    breaker = CircuitBreaker(name="BigQuery", failure_threshold=2)
    client = FakeClient(dry_runs=[gexc.ServiceUnavailable("down")])
    runner = make_runner(client, breaker)
    for _ in range(2):
        with pytest.raises(BigQueryUnavailableError):
            runner.run(guarded(), labels={})
    calls_before = len(client.calls)

    with pytest.raises(CircuitOpenError):
        runner.run(guarded(), labels={})

    assert len(client.calls) == calls_before  # no call reached BigQuery


def test_run_quota_exceeded_is_not_retried() -> None:
    client = FakeClient(dry_runs=[gexc.Forbidden("quota", errors=[{"reason": "quotaExceeded"}])])

    with pytest.raises(BigQueryUnavailableError):
        make_runner(client).run(guarded(), labels={})

    assert len(client.calls) == 1


def test_runner_rejects_weak_salt() -> None:
    with pytest.raises(ValueError):
        BigQueryRunner(
            client=FakeClient(),  # type: ignore[arg-type]
            source_dataset=SOURCE_DATASET,
            salt=SecretStr(""),
            max_bytes_billed=MAX_BYTES,
            timeout_s=30,
        )

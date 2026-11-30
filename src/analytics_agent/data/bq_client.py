"""BigQuery runner for guarded queries.

Extends the BigQueryRunner provided with the assignment with what production use needs:
dry-run first (syntax, cost and referenced-table backstop), query parameters for the
salt and brands, byte and time limits, job labels, bounded retries with backoff, a
circuit breaker, JSON-friendly results and error messages without internals.
See analytics_agent/data/__init__.py for the executor requirements this implements.
"""

import base64
import concurrent.futures
import datetime as dt
import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import requests
from google.api_core import exceptions as gexc
from google.cloud import bigquery
from pydantic import SecretStr

from analytics_agent.data.exceptions import (
    BigQueryUnavailableError,
    QueryInvalidError,
    QueryTooExpensiveError,
    UnexpectedTableError,
)
from analytics_agent.exceptions import AppError
from analytics_agent.guard.sql_guard import GuardedQuery
from analytics_agent.resilience.circuit_breaker import CircuitBreaker
from analytics_agent.resilience.retry import RetryPolicy, call_with_retry
from analytics_agent.settings import MIN_SALT_LENGTH, Settings

logger = logging.getLogger(__name__)

type JsonValue = str | int | float | bool | list[JsonValue] | dict[str, JsonValue] | None

SOURCE_TABLES = ("products", "order_items", "orders", "users")
TRANSIENT_ERRORS: tuple[type[Exception], ...] = (
    gexc.TooManyRequests,
    gexc.InternalServerError,
    gexc.BadGateway,
    gexc.ServiceUnavailable,
    gexc.GatewayTimeout,
    gexc.DeadlineExceeded,
    concurrent.futures.TimeoutError,
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
)
TRANSIENT_403_REASONS = frozenset({"rateLimitExceeded", "backendError"})
POSITION_PATTERN = re.compile(r"\s*at \[\d+:\d+\]")
LABEL_PATTERN = re.compile(r"[^a-z0-9_-]")
MAX_ERROR_LENGTH = 300


@dataclass(frozen=True)
class QueryResult:
    columns: tuple[str, ...]
    rows: tuple[dict[str, JsonValue], ...]
    truncated: bool  # more rows exist than row_limit
    bytes_processed: int
    job_id: str | None
    duration_ms: int


class BigQueryRunner:
    def __init__(
        self,
        client: bigquery.Client,
        source_dataset: str,
        salt: SecretStr,
        max_bytes_billed: int,
        timeout_s: float,
        breaker: CircuitBreaker | None = None,
        retry_policy: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if len(salt.get_secret_value()) < MIN_SALT_LENGTH:
            raise ValueError(f"salt must be at least {MIN_SALT_LENGTH} characters")
        self.client = client
        self.source_dataset = source_dataset
        self.salt = salt
        self.max_bytes_billed = max_bytes_billed
        self.timeout_s = timeout_s
        self.breaker = breaker or CircuitBreaker(name="BigQuery")
        self.retry_policy = retry_policy or RetryPolicy()
        self.sleep = sleep
        project, dataset = source_dataset.split(".")
        self.allowed_tables = frozenset((project, dataset, table) for table in SOURCE_TABLES)

    @classmethod
    def from_settings(cls, settings: Settings) -> "BigQueryRunner":
        return cls(
            client=bigquery.Client(project=settings.gcp_project),
            source_dataset=settings.source_dataset,
            salt=settings.pseudonym_salt,
            max_bytes_billed=settings.max_bytes_billed,
            timeout_s=settings.query_timeout_s,
        )

    def run(self, query: GuardedQuery, labels: Mapping[str, str]) -> QueryResult:
        """Dry-run, check, execute. Raises only AppError subclasses."""
        self.breaker.before_call()
        try:
            result = call_with_retry(
                lambda: self.run_once(query, labels),
                self.retry_policy,
                is_transient,
                sleep=self.sleep,
            )
        except AppError:
            self.breaker.record_success()  # BigQuery answered; the query was the problem
            raise
        except Exception as exc:
            error = map_error(exc, self.source_dataset)
            if isinstance(error, BigQueryUnavailableError):
                self.breaker.record_failure()
            else:
                self.breaker.record_success()
            logger.warning(
                "bq_query_failed", extra={"error": type(exc).__name__, "code": error.code}
            )
            raise error from exc
        self.breaker.record_success()
        return result

    def run_once(self, query: GuardedQuery, labels: Mapping[str, str]) -> QueryResult:
        started = time.monotonic()
        params = self.query_parameters(query)

        dry = self.client.query(
            query.sql,
            job_config=bigquery.QueryJobConfig(
                dry_run=True, use_query_cache=False, query_parameters=params
            ),
            job_retry=None,
            timeout=self.timeout_s,
        )
        self.check_referenced_tables(dry.referenced_tables)
        bytes_processed = int(dry.total_bytes_processed or 0)
        self.check_cost(bytes_processed)

        # The dry run has already compiled the query, so its errors (syntax, names, types)
        # are about the SQL. An error from here on depends on the data: BigQuery quotes
        # the offending value ("Bad int64 value: ..."), which may be a customer's. The
        # agent gets a fixed message instead of the engine's text.
        try:
            job = self.client.query(
                query.sql,
                job_config=bigquery.QueryJobConfig(
                    query_parameters=params,
                    maximum_bytes_billed=self.max_bytes_billed,
                    job_timeout_ms=int(self.timeout_s * 1000),
                    labels=sanitize_labels(labels),
                ),
                job_retry=None,
                timeout=self.timeout_s,
            )
            rows = job.result(
                max_results=query.row_limit + 1, timeout=self.timeout_s + 5, job_retry=None
            )
        except gexc.BadRequest as exc:
            if "bytes billed" in str(exc):
                raise
            error = QueryInvalidError(RUNTIME_ERROR_MESSAGE)
            error.reason = value_free_reason(getattr(exc, "message", str(exc)))
            logger.warning("bigquery_query_failed_at_run_time", extra={"reason": error.reason})
            raise error from exc
        columns = tuple(field.name for field in rows.schema)
        records = [{key: to_jsonable(value) for key, value in row.items()} for row in rows]

        result = QueryResult(
            columns=columns,
            rows=tuple(records[: query.row_limit]),
            truncated=len(records) > query.row_limit,
            bytes_processed=bytes_processed,
            job_id=job.job_id,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        logger.info(
            "bq_query_executed",
            extra={
                "job_id": result.job_id,
                "bytes_processed": bytes_processed,
                "rows": len(result.rows),
                "duration_ms": result.duration_ms,
            },
        )
        return result

    def query_parameters(
        self, query: GuardedQuery
    ) -> list[bigquery.ScalarQueryParameter | bigquery.ArrayQueryParameter]:
        params: list[bigquery.ScalarQueryParameter | bigquery.ArrayQueryParameter] = [
            bigquery.ScalarQueryParameter("salt", "STRING", self.salt.get_secret_value())
        ]
        if query.brands is not None:
            params.append(bigquery.ArrayQueryParameter("brands", "STRING", list(query.brands)))
        return params

    def check_referenced_tables(self, refs: list[Any]) -> None:
        """Backstop for guard bugs: the query may only touch the four source tables."""
        for ref in refs or []:
            if (ref.project, ref.dataset_id, ref.table_id) not in self.allowed_tables:
                logger.error(
                    "bq_unexpected_table",
                    extra={"dataset": ref.dataset_id, "table": ref.table_id},
                )
                raise UnexpectedTableError(
                    "The query reads data outside the allowed tables and was blocked."
                )

    def check_cost(self, bytes_processed: int) -> None:
        if bytes_processed > self.max_bytes_billed:
            raise QueryTooExpensiveError(
                f"The query would scan {bytes_processed / 1e6:,.0f} MB, above the "
                f"{self.max_bytes_billed / 1e6:,.0f} MB limit. Aggregate or filter more, "
                "for example by a narrower date range."
            )


# A run-time failure quotes the value it choked on, and that value is row data: with
# CAST(CONCAT(state, age, gender) AS INT64) it is one customer's attributes. Only the
# kind of failure, when it is one of these, and the position in the query are kept.
VALUE_START = re.compile(r"[:\"'`]")
KNOWN_FAILURE = re.compile(
    r"(Bad \w+ value|Invalid \w+(?: \w+){0,2}|division by zero|Could not cast literal"
    r"|Could not parse|Failed to parse input string|\w+ overflow)",
    re.IGNORECASE,
)
QUERY_POSITION = re.compile(r"\[\d+:\d+\]")


def value_free_reason(message: str) -> str:
    kind = VALUE_START.split(message, maxsplit=1)[0].strip()
    position = QUERY_POSITION.search(message)
    parts = [
        kind if KNOWN_FAILURE.fullmatch(kind) else "run-time error",
        f"at {position.group(0)}" if position else "",
        "(the value BigQuery quoted is withheld)",
    ]
    return " ".join(part for part in parts if part)


RUNTIME_ERROR_MESSAGE = (
    "BigQuery rejected the query while running it: a value could not be converted or "
    "computed (for example CAST of a non-numeric string, or a division by zero). "
    "Use SAFE_CAST and SAFE_DIVIDE."
)


def is_transient(exc: Exception) -> bool:
    if isinstance(exc, gexc.Forbidden):
        return error_reason(exc) in TRANSIENT_403_REASONS
    return isinstance(exc, TRANSIENT_ERRORS)


def map_error(exc: Exception, source_dataset: str) -> AppError:
    if is_transient(exc):
        return BigQueryUnavailableError(
            "BigQuery is temporarily unavailable or rate-limited. Try again shortly."
        )
    if isinstance(exc, gexc.Forbidden):
        if error_reason(exc) == "quotaExceeded":
            return BigQueryUnavailableError("BigQuery quota is exhausted. Try again later.")
        return BigQueryUnavailableError("BigQuery access is misconfigured for this agent.")
    if isinstance(exc, gexc.BadRequest | gexc.NotFound):
        message = clean_message(getattr(exc, "message", str(exc)), source_dataset)
        if "bytes billed" in message:
            return QueryTooExpensiveError(
                "The query scans too much data. Aggregate or filter more."
            )
        return QueryInvalidError(f"BigQuery rejected the query: {message}")
    return BigQueryUnavailableError("BigQuery call failed unexpectedly. Try again shortly.")


def error_reason(exc: gexc.GoogleAPICallError) -> str | None:
    errors = getattr(exc, "errors", None) or []
    first = errors[0] if errors else {}
    return first.get("reason") if isinstance(first, dict) else None


def clean_message(message: str, source_dataset: str) -> str:
    """First line only, no physical names, no positions (they point into the rewritten SQL)."""
    line = message.strip().splitlines()[0] if message.strip() else "unknown error"
    line = POSITION_PATTERN.sub("", line)
    line = line.replace(f"{source_dataset}.", "").replace(source_dataset, "source")
    return line[:MAX_ERROR_LENGTH]


def sanitize_labels(labels: Mapping[str, str]) -> dict[str, str]:
    """BigQuery labels: lowercase letters, digits, '_' and '-', at most 63 characters."""
    clean = {"app": "analytics-agent"}
    for key, value in labels.items():
        clean[LABEL_PATTERN.sub("_", key.lower())[:63]] = LABEL_PATTERN.sub("_", value.lower())[:63]
    return clean


def to_jsonable(value: Any) -> JsonValue:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dt.datetime | dt.date | dt.time):
        return value.isoformat()
    if isinstance(value, bytes):
        return base64.b64encode(value).decode()
    if isinstance(value, list | tuple):
        return [to_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if value is None or isinstance(value, str | int | float | bool):
        return value
    return str(value)

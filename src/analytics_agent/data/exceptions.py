"""BigQuery execution errors. Messages are safe to show to the LLM and the user."""

from analytics_agent.exceptions import AppError


class QueryInvalidError(AppError):
    """BigQuery rejected the SQL (syntax, unknown column, type error). The agent can fix it."""

    # For the operator's trace, when the message above is generic: what kind of failure
    # and where in the query, never the value BigQuery quotes (it comes from a row).
    reason: str = ""


class QueryTooExpensiveError(AppError):
    """The dry-run estimate is above the byte budget. The agent should aggregate or filter."""


class UnexpectedTableError(AppError):
    """The dry-run reads a table outside the source tables: a guard bug, never run it."""


class BigQueryUnavailableError(AppError):
    """BigQuery is unreachable, rate-limited or out of quota after retries."""

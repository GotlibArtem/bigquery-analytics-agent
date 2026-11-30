"""BigQueryRunner against real BigQuery. Run with: uv run pytest -m integration."""

import pytest
from google.cloud import bigquery
from pydantic import SecretStr

from analytics_agent.access.scope import AccessScope
from analytics_agent.data.bq_client import BigQueryRunner
from analytics_agent.data.exceptions import (
    QueryInvalidError,
    QueryTooExpensiveError,
    UnexpectedTableError,
)
from analytics_agent.guard.sql_guard import GuardedQuery, GuardSql
from tests.conftest import SOURCE_DATASET

pytestmark = pytest.mark.integration


def make_runner(max_bytes_billed: int = 10**9) -> BigQueryRunner:
    return BigQueryRunner(
        client=bigquery.Client(),
        source_dataset=SOURCE_DATASET,
        salt=SecretStr("integration-test-salt-" + "x" * 32),
        max_bytes_billed=max_bytes_billed,
        timeout_s=30,
    )


def guard(sql: str, scope: AccessScope, max_rows: int = 200) -> GuardedQuery:
    return GuardSql(sql=sql, scope=scope, source_dataset=SOURCE_DATASET, max_rows=max_rows)()


def test_run_manager_query_returns_only_own_brands(manager_scope: AccessScope) -> None:
    query = guard(
        "SELECT p.brand, ROUND(SUM(oi.sale_price), 2) AS revenue "
        "FROM order_items oi JOIN products p ON p.id = oi.product_id "
        "WHERE oi.status NOT IN ('Cancelled', 'Returned') GROUP BY 1 ORDER BY 1",
        manager_scope,
    )

    result = make_runner().run(query, labels={"user_id": manager_scope.user_id})

    assert result.columns == ("brand", "revenue")
    assert {row["brand"] for row in result.rows} == {"Calvin Klein", "Levi's"}
    assert all(isinstance(row["revenue"], float) for row in result.rows)
    assert result.bytes_processed > 0
    assert result.job_id


def test_run_all_four_tables_pass_referenced_table_backstop(ceo_scope: AccessScope) -> None:
    query = guard(
        "SELECT c.country, COUNT(DISTINCT o.order_id) AS orders "
        "FROM orders o JOIN customers c USING (customer_key) "
        "JOIN order_items oi ON oi.order_id = o.order_id "
        "JOIN products p ON p.id = oi.product_id GROUP BY 1",
        ceo_scope,
    )

    result = make_runner().run(query, labels={})

    assert result.rows


def test_run_row_limit_marks_truncation(manager_scope: AccessScope) -> None:
    query = guard("SELECT id, name FROM products ORDER BY id", manager_scope, max_rows=5)

    result = make_runner().run(query, labels={})

    assert len(result.rows) == 5
    assert result.truncated is True


def test_run_information_schema_is_blocked_by_dry_run_backstop() -> None:
    # Simulates a guard bug: SQL that the guard would never emit.
    query = GuardedQuery(
        sql="SELECT schema_name FROM INFORMATION_SCHEMA.SCHEMATA",
        brands=None,
        tables=frozenset(),
        row_limit=10,
    )

    with pytest.raises(UnexpectedTableError):
        make_runner().run(query, labels={})


def test_run_over_byte_budget_is_rejected(manager_scope: AccessScope) -> None:
    query = guard("SELECT COUNT(*) AS n FROM order_items", manager_scope)

    with pytest.raises(QueryTooExpensiveError):
        make_runner(max_bytes_billed=1).run(query, labels={})


def test_run_unknown_column_returns_clean_fixable_error(manager_scope: AccessScope) -> None:
    query = guard("SELECT revnue FROM order_items", manager_scope)

    with pytest.raises(QueryInvalidError) as exc_info:
        make_runner().run(query, labels={})

    detail = str(exc_info.value)
    assert "revnue" in detail
    assert SOURCE_DATASET not in detail
    assert " at [" not in detail


def test_run_failed_cast_of_customer_attributes_keeps_them_out_of_the_reason(
    ceo_scope: AccessScope,
) -> None:
    # BigQuery answers "Bad int64 value: Acre|43|M|Search": one customer's attributes.
    query = guard(
        "SELECT COUNT(DISTINCT customer_key) AS customers FROM customers "
        "WHERE CAST(CONCAT(state, '|', CAST(age AS STRING), '|', gender, '|', traffic_source) "
        "AS INT64) > 0",
        ceo_scope,
    )

    with pytest.raises(QueryInvalidError) as exc_info:
        make_runner().run(query, labels={})

    reason = exc_info.value.reason
    assert reason.startswith("Bad int64 value")
    assert reason.endswith("(the value BigQuery quoted is withheld)")
    assert "|" not in reason + str(exc_info.value)

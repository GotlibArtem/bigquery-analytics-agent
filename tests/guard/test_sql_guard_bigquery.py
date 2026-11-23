"""Guard output against real BigQuery: valid SQL, scoping and pseudonymization hold.

Run with: uv run pytest -m integration (needs ADC + a billing project).
"""

import pandas as pd
import pytest
from google.cloud import bigquery

from analytics_agent.access.scope import AccessScope
from analytics_agent.guard.sql_guard import GuardedQuery, GuardSql
from tests.conftest import SOURCE_DATASET

pytestmark = pytest.mark.integration

TEST_SALT = "integration-test-salt"


@pytest.fixture(scope="module")
def client() -> bigquery.Client:
    return bigquery.Client()


def run(client: bigquery.Client, guarded: GuardedQuery, dry_run: bool = False) -> pd.DataFrame:
    params: list[bigquery.ScalarQueryParameter | bigquery.ArrayQueryParameter] = [
        bigquery.ScalarQueryParameter("salt", "STRING", TEST_SALT)
    ]
    if guarded.brands is not None:
        params.append(bigquery.ArrayQueryParameter("brands", "STRING", list(guarded.brands)))
    config = bigquery.QueryJobConfig(
        query_parameters=params, dry_run=dry_run, maximum_bytes_billed=10**9
    )
    job = client.query(guarded.sql, job_config=config)
    return pd.DataFrame() if dry_run else job.result().to_dataframe()


def guard(sql: str, scope: AccessScope) -> GuardedQuery:
    return GuardSql(sql=sql, scope=scope, source_dataset=SOURCE_DATASET, max_rows=200)()


@pytest.mark.parametrize("scope_fixture", ["manager_scope", "ceo_scope"])
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT p.brand, SUM(oi.sale_price) AS revenue FROM order_items oi "
        "JOIN products p ON p.id = oi.product_id "
        "WHERE oi.status NOT IN ('Cancelled', 'Returned') GROUP BY 1",
        "SELECT c.country, COUNT(DISTINCT o.customer_key) AS buyers FROM orders o "
        "JOIN customers c USING (customer_key) GROUP BY 1",
        "WITH m AS (SELECT DATE_TRUNC(DATE(created_at), QUARTER) AS q, COUNT(*) AS n "
        "FROM order_items GROUP BY 1) SELECT q, n FROM m ORDER BY q",
    ],
    ids=["revenue-by-brand", "buyers-by-country", "agent-cte"],
)
def test_guarded_sql_passes_bigquery_dry_run(
    client: bigquery.Client, sql: str, scope_fixture: str, request: pytest.FixtureRequest
) -> None:
    scope: AccessScope = request.getfixturevalue(scope_fixture)

    run(client, guard(sql, scope), dry_run=True)  # raises on invalid SQL


def test_manager_sees_only_own_brands(client: bigquery.Client, manager_scope: AccessScope) -> None:
    result = run(client, guard("SELECT DISTINCT brand FROM products", manager_scope))

    assert set(result["brand"]) == {"Calvin Klein", "Levi's"}


def test_manager_items_belong_only_to_own_brands(
    client: bigquery.Client, manager_scope: AccessScope
) -> None:
    sql = (
        "SELECT COUNT(*) AS items, COUNTIF(p.id IS NULL) AS foreign_items "
        "FROM order_items oi LEFT JOIN products p ON p.id = oi.product_id"
    )

    result = run(client, guard(sql, manager_scope))

    assert result.loc[0, "items"] > 0
    assert result.loc[0, "foreign_items"] == 0


def test_customer_keys_are_consistent_pseudonyms(
    client: bigquery.Client, manager_scope: AccessScope
) -> None:
    sql = (
        "SELECT COUNT(*) AS item_rows, COUNTIF(c.customer_key IS NULL) AS unmatched, "
        "MIN(LENGTH(oi.customer_key)) AS key_len "
        "FROM order_items oi LEFT JOIN customers c USING (customer_key)"
    )

    result = run(client, guard(sql, manager_scope))

    assert result.loc[0, "unmatched"] == 0
    assert result.loc[0, "key_len"] == 64  # hex SHA-256, not a raw user id

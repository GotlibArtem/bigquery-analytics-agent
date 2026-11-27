"""Guard output against real BigQuery: valid SQL, scoping and pseudonymization hold.

Run with: uv run pytest -m integration (needs ADC + a billing project).
"""

import pandas as pd
import pytest
from google.cloud import bigquery

from analytics_agent.access.scope import AccessScope
from analytics_agent.guard.scope_rewrite import build_scoped_ctes_sql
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
        "SELECT gender, APPROX_QUANTILES(age, 2)[OFFSET(1)] AS median_age FROM customers "
        "GROUP BY gender",
    ],
    ids=["revenue-by-brand", "buyers-by-country", "agent-cte", "median-of-attribute"],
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


def test_customer_keys_are_consistent_across_tables(
    client: bigquery.Client, manager_scope: AccessScope
) -> None:
    sql = (
        "SELECT COUNT(DISTINCT oi.customer_key) AS buyers, "
        "COUNT(DISTINCT c.customer_key) AS matched "
        "FROM order_items oi LEFT JOIN customers c USING (customer_key)"
    )

    result = run(client, guard(sql, manager_scope))

    assert result.loc[0, "buyers"] > 0
    assert result.loc[0, "matched"] == result.loc[0, "buyers"]


def test_customer_key_is_a_salted_hash_not_a_user_id(client: bigquery.Client) -> None:
    # Checks the rewrite itself, bypassing the agent-facing rule that forbids
    # selecting expressions over customer_key.
    ctes = build_scoped_ctes_sql(SOURCE_DATASET, restricted=False).rsplit("SELECT 1", 1)[0]
    query = GuardedQuery(
        sql=ctes + "SELECT MIN(LENGTH(customer_key)) AS key_len, "
        "COUNTIF(REGEXP_CONTAINS(customer_key, r'^[0-9a-f]{64}$')) = COUNT(*) AS all_hex "
        "FROM customers",
        brands=None,
        tables=frozenset({"customers"}),
        row_limit=1,
    )

    result = run(client, query)

    assert result.loc[0, "key_len"] == 64
    assert bool(result.loc[0, "all_hex"])


def test_no_returned_group_describes_fewer_than_five_customers(
    client: bigquery.Client, manager_scope: AccessScope
) -> None:
    guarded = guard(
        "SELECT age, gender, state, COUNT(DISTINCT customer_key) AS customers FROM customers "
        "GROUP BY age, gender, state",
        manager_scope,
    )

    result = run(client, guarded)

    assert guarded.min_group_size == 5
    assert len(result) > 0
    assert result["customers"].min() >= 5


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT oi.id, MAX(c.age) AS age, MAX(c.state) AS state FROM order_items oi "
        "JOIN customers c ON c.customer_key = oi.customer_key GROUP BY oi.id",
        "SELECT o.created_at, MAX(c.age) AS age FROM orders o "
        "JOIN customers c ON c.customer_key = o.customer_key GROUP BY o.created_at",
    ],
    ids=["per-line-item", "per-order-timestamp"],
)
def test_attributes_of_single_customers_are_never_returned(
    client: bigquery.Client, manager_scope: AccessScope, sql: str
) -> None:
    # Grouping by a near-unique column used to return one customer's age per row.
    result = run(client, guard(sql, manager_scope))

    assert len(result) == 0


SINGLED_OUT = "c.age = 33 AND c.gender = 'M' AND c.traffic_source = 'Email'"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT SUM(oi.sale_price) AS spend FROM order_items oi "
        f"JOIN customers c ON c.customer_key = oi.customer_key AND {SINGLED_OUT} "
        "AND c.state = 'Ohio'",
        "WITH tgt AS (SELECT c.customer_key AS k FROM customers c "
        f"WHERE {SINGLED_OUT} AND c.state = 'Ohio') "
        "SELECT p.category, COUNT(*) AS items FROM order_items oi "
        "JOIN tgt ON tgt.k = oi.customer_key JOIN products p ON p.id = oi.product_id "
        "GROUP BY p.category",
        "SELECT c.age, c.state, c.gender, COUNT(*) AS n FROM order_items pad "
        "JOIN order_items oi ON pad.status = oi.status "
        "JOIN customers c ON c.customer_key = oi.customer_key "
        f"WHERE {SINGLED_OUT} GROUP BY c.age, c.state, c.gender",
    ],
    ids=["filter-in-join", "filter-in-cte", "padded-source"],
)
def test_a_handful_of_customers_picked_by_attributes_returns_nothing(
    client: bigquery.Client, manager_scope: AccessScope, sql: str
) -> None:
    # Two brands' 33-year-old men who came by email: a few people per state at most.
    result = run(client, guard(sql, manager_scope))

    assert len(result.dropna(how="all")) == 0


def test_group_analysis_over_attributes_still_returns_groups(
    client: bigquery.Client, manager_scope: AccessScope
) -> None:
    guarded = guard(
        "WITH per AS (SELECT oi.customer_key, c.gender, SUM(oi.sale_price) AS spend "
        "FROM order_items oi JOIN customers c ON c.customer_key = oi.customer_key "
        "GROUP BY oi.customer_key, c.gender) "
        "SELECT gender, COUNT(DISTINCT customer_key) AS buyers, AVG(spend) AS avg_spend "
        "FROM per GROUP BY gender",
        manager_scope,
    )

    result = run(client, guarded)

    assert len(result) == 2
    assert result["buyers"].min() >= 5

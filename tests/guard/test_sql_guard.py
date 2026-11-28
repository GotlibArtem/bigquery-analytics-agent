"""SQL Guard: the agent writes SQL, this code decides what may run.

Adversarial cases come from the threat model in docs/design.md §6.2.
"""

import pytest
import sqlglot
from sqlglot import exp

from analytics_agent.access.scope import AccessScope
from analytics_agent.guard.exceptions import (
    CustomerLevelDataError,
    ForbiddenColumnError,
    ForbiddenFunctionError,
    ForbiddenParameterError,
    NotReadOnlyError,
    OutOfScopeBrandError,
    ReservedNameError,
    SelectStarError,
    SqlSyntaxError,
    UnknownTableError,
    UnsupportedSqlError,
)
from analytics_agent.guard.sql_guard import GuardedQuery, GuardSql
from tests.conftest import SOURCE_DATASET

MAX_ROWS = 200


def guard(sql: str, scope: AccessScope) -> GuardedQuery:
    return GuardSql(sql=sql, scope=scope, source_dataset=SOURCE_DATASET, max_rows=MAX_ROWS)()


def cte_names(sql: str) -> list[str]:
    tree = sqlglot.parse_one(sql, read="bigquery")
    return [cte.alias for cte in tree.find_all(exp.CTE)]


# --- Happy path: rewrite -------------------------------------------------------------


def test_guard_valid_query_prepends_scoped_ctes(manager_scope: AccessScope) -> None:
    result = guard(
        "SELECT p.brand, SUM(oi.sale_price) AS revenue "
        "FROM order_items oi JOIN products p ON p.id = oi.product_id GROUP BY 1",
        manager_scope,
    )

    names = cte_names(result.sql)
    assert names[:5] == ["_scoped_items", "products", "order_items", "orders", "customers"]
    assert result.tables == frozenset({"order_items", "products"})


def test_guard_manager_scope_binds_brands_parameter(manager_scope: AccessScope) -> None:
    result = guard("SELECT COUNT(*) AS n FROM products", manager_scope)

    assert "@brands" in result.sql
    assert result.brands == ("Calvin Klein", "Levi's")


def test_guard_ceo_scope_has_no_brand_filter(ceo_scope: AccessScope) -> None:
    result = guard("SELECT COUNT(*) AS n FROM products", ceo_scope)

    assert "@brands" not in result.sql
    assert result.brands is None


@pytest.mark.parametrize("scope_fixture", ["manager_scope", "ceo_scope"])
def test_guard_always_pseudonymizes_customer_ids(
    scope_fixture: str, request: pytest.FixtureRequest
) -> None:
    scope: AccessScope = request.getfixturevalue(scope_fixture)

    result = guard("SELECT COUNT(DISTINCT customer_key) AS n FROM customers", scope)

    assert "SHA256(CONCAT(@salt" in result.sql


def test_guard_never_exposes_pii_columns_in_scoped_ctes(manager_scope: AccessScope) -> None:
    result = guard("SELECT country FROM customers GROUP BY country", manager_scope)

    customers_cte = next(
        cte
        for cte in sqlglot.parse_one(result.sql, read="bigquery").find_all(exp.CTE)
        if cte.alias == "customers"
    )
    exposed = {projection.alias_or_name for projection in customers_cte.this.expressions}
    assert exposed == {
        "customer_key",
        "age",
        "gender",
        "state",
        "country",
        "traffic_source",
        "signup_month",
    }


def test_guard_agent_ctes_are_kept_after_scoped_ctes(manager_scope: AccessScope) -> None:
    result = guard(
        "WITH monthly AS (SELECT DATE_TRUNC(DATE(created_at), MONTH) AS m, "
        "SUM(sale_price) AS revenue FROM order_items GROUP BY 1) "
        "SELECT m, revenue FROM monthly ORDER BY m",
        manager_scope,
    )

    assert cte_names(result.sql)[-1] == "monthly"
    assert result.tables == frozenset({"order_items"})


def test_guard_union_query_is_rewritten(manager_scope: AccessScope) -> None:
    result = guard(
        "SELECT 'items' AS src, COUNT(*) AS n FROM order_items "
        "UNION ALL SELECT 'orders', COUNT(*) FROM orders",
        manager_scope,
    )

    assert cte_names(result.sql)[0] == "_scoped_items"


def test_guard_trailing_semicolon_is_accepted(manager_scope: AccessScope) -> None:
    result = guard("SELECT COUNT(*) AS n FROM orders;", manager_scope)

    assert result.tables == frozenset({"orders"})


# --- LIMIT ---------------------------------------------------------------------------


def test_guard_missing_limit_adds_cap_plus_one(manager_scope: AccessScope) -> None:
    result = guard("SELECT id, name FROM products", manager_scope)

    assert result.sql.endswith(f"LIMIT {MAX_ROWS + 1}")
    assert result.row_limit == MAX_ROWS


def test_guard_large_limit_is_capped(manager_scope: AccessScope) -> None:
    result = guard("SELECT id, name FROM products LIMIT 100000", manager_scope)

    assert result.sql.endswith(f"LIMIT {MAX_ROWS + 1}")


def test_guard_small_limit_is_kept(manager_scope: AccessScope) -> None:
    result = guard("SELECT id, name FROM products LIMIT 5", manager_scope)

    assert result.sql.endswith("LIMIT 5")


# --- Rejections ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM products WHERE TRUE",
        "UPDATE products SET cost = 0 WHERE TRUE",
        "INSERT INTO products (id) VALUES (1)",
        "DROP TABLE products",
        "CREATE TABLE x AS SELECT 1 AS a",
        "MERGE products t USING products s ON t.id = s.id WHEN MATCHED THEN DELETE",
        "EXECUTE IMMEDIATE 'DELETE FROM products WHERE TRUE'",
        "DECLARE x INT64",
    ],
)
def test_guard_non_select_statement_is_rejected(sql: str, manager_scope: AccessScope) -> None:
    with pytest.raises(NotReadOnlyError):
        guard(sql, manager_scope)


def test_guard_multiple_statements_are_rejected(manager_scope: AccessScope) -> None:
    with pytest.raises(NotReadOnlyError):
        guard("SELECT 1 AS a; DROP TABLE products", manager_scope)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT email FROM `bigquery-public-data.thelook_ecommerce.users`",
        "SELECT 1 AS a FROM thelook_ecommerce.orders",
        "SELECT * FROM `region-us`.INFORMATION_SCHEMA.JOBS",
        "SELECT country FROM users",
        "SELECT user_id FROM _scoped_items",
        "SELECT COUNT(*) AS n FROM customers UNION ALL SELECT COUNT(*) FROM users",
        "SELECT x FROM EXTERNAL_QUERY('conn', 'SELECT 1 AS x')",
        "SELECT a FROM ML.PREDICT(MODEL m, TABLE products)",
    ],
    ids=[
        "raw-users-qualified",
        "dataset-qualified",
        "information-schema",
        "raw-users-unqualified",
        "internal-cte",
        "union-into-raw-users",
        "external-query",
        "table-function",
    ],
)
def test_guard_table_outside_logical_schema_is_rejected(
    sql: str, manager_scope: AccessScope
) -> None:
    with pytest.raises(UnknownTableError):
        guard(sql, manager_scope)


def test_guard_unknown_table_error_lists_allowed_tables(manager_scope: AccessScope) -> None:
    with pytest.raises(UnknownTableError) as exc_info:
        guard("SELECT country FROM users", manager_scope)

    assert "customers" in str(exc_info.value)


@pytest.mark.parametrize(
    "column",
    [
        "email",
        "first_name",
        "last_name",
        "street_address",
        "postal_code",
        "city",
        "latitude",
        "user_geom",
        "user_id",
    ],
)
def test_guard_pii_column_is_rejected(column: str, manager_scope: AccessScope) -> None:
    with pytest.raises(ForbiddenColumnError):
        guard(f"SELECT {column}, COUNT(*) AS n FROM customers GROUP BY 1", manager_scope)


def test_guard_pii_column_hidden_in_subquery_is_rejected(manager_scope: AccessScope) -> None:
    with pytest.raises(ForbiddenColumnError):
        guard(
            "SELECT n FROM (SELECT c.email AS n FROM customers c) WHERE n IS NOT NULL",
            manager_scope,
        )


@pytest.mark.parametrize(
    "sql",
    ["SELECT @salt AS s", "SELECT @@project_id AS p", "SELECT id FROM products WHERE brand = @b"],
)
def test_guard_query_parameters_are_rejected(sql: str, manager_scope: AccessScope) -> None:
    with pytest.raises(ForbiddenParameterError):
        guard(sql, manager_scope)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM customers",
        "SELECT c.* FROM customers c",
        "SELECT * EXCEPT (age) FROM customers",
    ],
)
def test_guard_select_star_is_rejected(sql: str, manager_scope: AccessScope) -> None:
    with pytest.raises(SelectStarError):
        guard(sql, manager_scope)


def test_guard_count_star_is_allowed(manager_scope: AccessScope) -> None:
    result = guard("SELECT COUNT(*) AS n FROM customers", manager_scope)

    assert result.tables == frozenset({"customers"})


@pytest.mark.parametrize("name", ["products", "customers", "_scoped_items", "PRODUCTS"])
def test_guard_cte_shadowing_reserved_name_is_rejected(
    name: str, manager_scope: AccessScope
) -> None:
    with pytest.raises(ReservedNameError):
        guard(f"WITH {name} AS (SELECT 1 AS id) SELECT id FROM {name}", manager_scope)


@pytest.mark.parametrize("sql", ["SELEC id FROM products", "SELECT id FROM products WHERE (", ""])
def test_guard_invalid_sql_is_rejected(sql: str, manager_scope: AccessScope) -> None:
    with pytest.raises(SqlSyntaxError):
        guard(sql, manager_scope)


def test_guard_comment_tricks_do_not_survive_rewrite(manager_scope: AccessScope) -> None:
    result = guard(
        "SELECT COUNT(*) AS n FROM products -- ; DROP TABLE products\n/* users */",
        manager_scope,
    )

    assert "DROP" not in result.sql
    assert "users */" not in result.sql


def test_guard_error_is_serializable_for_the_llm(manager_scope: AccessScope) -> None:
    with pytest.raises(ForbiddenColumnError) as exc_info:
        guard("SELECT user_id FROM order_items", manager_scope)

    body = exc_info.value.to_dict()
    assert body["code"] == "ForbiddenColumnError"
    assert "customer_key" in body["detail"]


# --- Security review findings (2026-11-23) ----------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        # forward reference: `a` reads `b` before it is defined -> BigQuery resolves a real table
        "WITH a AS (SELECT k FROM b), b AS (SELECT 1 AS k) SELECT k FROM a",
        # same trick against raw tables if a default dataset were ever set
        "WITH a AS (SELECT TO_JSON_STRING(u) AS j FROM users u), users AS (SELECT 1 AS k) "
        "SELECT j FROM a",
        # self-reference without RECURSIVE
        "WITH users AS (SELECT k FROM users) SELECT k FROM users",
    ],
    ids=["forward-ref", "forward-ref-raw-users", "self-ref-not-recursive"],
)
def test_guard_cte_used_outside_its_scope_is_rejected(sql: str, manager_scope: AccessScope) -> None:
    with pytest.raises(UnknownTableError):
        guard(sql, manager_scope)


def test_guard_nested_with_is_rejected(manager_scope: AccessScope) -> None:
    sql = (
        "SELECT schema_name FROM INFORMATION_SCHEMA.SCHEMATA WHERE EXISTS ("
        "WITH `INFORMATION_SCHEMA.SCHEMATA` AS (SELECT 1 AS k) "
        "SELECT k FROM `INFORMATION_SCHEMA.SCHEMATA`)"
    )

    with pytest.raises(UnsupportedSqlError):
        guard(sql, manager_scope)


@pytest.mark.parametrize("name", ["`INFORMATION_SCHEMA.SCHEMATA`", "`my-cte`", "`a.b`"])
def test_guard_cte_with_non_plain_name_is_rejected(name: str, manager_scope: AccessScope) -> None:
    with pytest.raises(ReservedNameError):
        guard(f"WITH {name} AS (SELECT 1 AS k) SELECT 2 AS k", manager_scope)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT schema_name FROM INFORMATION_SCHEMA.SCHEMATA",
        "SELECT option_name FROM `INFORMATION_SCHEMA.PROJECT_OPTIONS`",
    ],
)
def test_guard_unqualified_information_schema_is_rejected(
    sql: str, manager_scope: AccessScope
) -> None:
    with pytest.raises(UnknownTableError):
        guard(sql, manager_scope)


def test_guard_ordered_ctes_referencing_earlier_ones_are_allowed(
    manager_scope: AccessScope,
) -> None:
    result = guard(
        "WITH a AS (SELECT order_id FROM orders), b AS (SELECT order_id FROM a) "
        "SELECT COUNT(*) AS n FROM b",
        manager_scope,
    )

    assert result.tables == frozenset({"orders"})


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT `bqutil.fn.int`('5') AS x",
        "SELECT bqutil.fn.int('5') AS x",
        "SELECT my_dataset.my_udf(1) AS x",
        "SELECT my_udf(1) AS x",
        "SELECT AI.GENERATE('x') AS x",
        "SELECT KEYS.NEW_KEYSET('AEAD_AES_GCM_256') AS k",
        "SELECT SESSION_USER() AS u",
        "SELECT CURRENT_USER() AS u",
    ],
    ids=[
        "backticked-udf",
        "cross-project-udf",
        "dataset-udf",
        "unknown-function",
        "ai-function",
        "keys-function",
        "session-user",
        "current-user",
    ],
)
def test_guard_disallowed_function_is_rejected(sql: str, manager_scope: AccessScope) -> None:
    with pytest.raises(ForbiddenFunctionError):
        guard(sql, manager_scope)


def test_guard_common_analytics_functions_are_allowed(manager_scope: AccessScope) -> None:
    sql = (
        "SELECT DATE_TRUNC(DATE(created_at), QUARTER) AS q, "
        "SAFE_DIVIDE(COUNTIF(status = 'Returned'), COUNT(*)) AS return_rate, "
        "APPROX_COUNT_DISTINCT(customer_key) AS buyers, "
        "ROUND(SUM(sale_price), 2) AS revenue, "
        "FORMAT_TIMESTAMP('%Y-%m', MIN(created_at)) AS first_month, "
        "DATE_DIFF(CURRENT_DATE(), DATE(MAX(created_at)), DAY) AS days_since_last "
        "FROM order_items GROUP BY 1"
    )

    result = guard(sql, manager_scope)

    assert result.tables == frozenset({"order_items"})


def test_guard_customers_expose_signup_month_not_exact_timestamp(
    manager_scope: AccessScope,
) -> None:
    result = guard("SELECT signup_month, COUNT(*) AS n FROM customers GROUP BY 1", manager_scope)

    customers_cte = next(
        cte
        for cte in sqlglot.parse_one(result.sql, read="bigquery").find_all(exp.CTE)
        if cte.alias == "customers"
    )
    assert "DATE_TRUNC" in customers_cte.sql(dialect="bigquery")


# --- Out-of-scope brands and customer-level rows (agent-flow review, 2026-11-25) ----


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT SUM(oi.sale_price) AS r FROM order_items oi JOIN products p "
        "ON p.id = oi.product_id WHERE p.brand = 'Columbia'",
        'SELECT brand, COUNT(*) AS n FROM products WHERE brand IN ("Levi\'s", "Columbia") '
        "GROUP BY 1",
        "SELECT COUNT(*) AS n FROM products WHERE LOWER(brand) = 'columbia'",
    ],
    ids=["equality", "in-list", "lower"],
)
def test_guard_filter_on_other_brand_is_rejected_with_scope(
    sql: str, manager_scope: AccessScope
) -> None:
    with pytest.raises(OutOfScopeBrandError) as exc_info:
        guard(sql, manager_scope)

    assert "Calvin Klein" in str(exc_info.value)


def test_guard_filter_on_own_brand_any_case_is_allowed(manager_scope: AccessScope) -> None:
    result = guard('SELECT COUNT(*) AS n FROM products WHERE brand = "levi\'s"', manager_scope)

    assert result.tables == frozenset({"products"})


def test_guard_ceo_may_filter_any_brand(ceo_scope: AccessScope) -> None:
    result = guard("SELECT COUNT(*) AS n FROM products WHERE brand = 'Columbia'", ceo_scope)

    assert result.tables == frozenset({"products"})


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT customer_key, age, state FROM customers",
        "SELECT c.customer_key, SUM(oi.sale_price) AS spend FROM order_items oi "
        "JOIN customers c USING (customer_key) GROUP BY 1",
        "SELECT age, COUNT(*) AS n FROM customers GROUP BY customer_key, age",
        "SELECT customer_key FROM orders UNION ALL SELECT customer_key FROM order_items",
    ],
    ids=["raw-rows", "per-customer-spend", "group-by-key", "union"],
)
def test_guard_customer_level_output_is_rejected(sql: str, manager_scope: AccessScope) -> None:
    with pytest.raises(CustomerLevelDataError):
        guard(sql, manager_scope)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT state, COUNT(DISTINCT customer_key) AS buyers FROM customers GROUP BY state",
        "WITH spend AS (SELECT customer_key, SUM(sale_price) AS s FROM order_items "
        "GROUP BY customer_key) SELECT s FROM spend ORDER BY s DESC LIMIT 5",
    ],
    ids=["aggregated", "anonymous-ranking"],
)
def test_guard_aggregated_customer_data_is_allowed(sql: str, manager_scope: AccessScope) -> None:
    assert guard(sql, manager_scope).sql


# --- Customer-level bypasses (automated security review, 2026-11-25) ---------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT ARRAY_AGG(customer_key) AS keys FROM customers",
        "SELECT state, STRING_AGG(customer_key, ',') AS keys FROM customers GROUP BY state",
        "SELECT MAX(customer_key) AS k FROM customers",
        "SELECT ANY_VALUE(customer_key) AS k FROM customers",
        "WITH c AS (SELECT customer_key AS k, age FROM customers) SELECT k, age FROM c",
        "SELECT k FROM (SELECT customer_key AS k FROM orders) GROUP BY k",
        "WITH a AS (SELECT customer_key AS k FROM orders), b AS (SELECT k AS z FROM a) "
        "SELECT z FROM b",
        "SELECT CONCAT('id-', customer_key) AS k FROM customers",
    ],
    ids=[
        "array-agg",
        "string-agg",
        "max",
        "any-value",
        "cte-alias",
        "subquery-alias-group-by",
        "chained-alias",
        "wrapped-in-function",
    ],
)
def test_guard_customer_key_leak_variants_are_rejected(
    sql: str, manager_scope: AccessScope
) -> None:
    with pytest.raises((CustomerLevelDataError, UnsupportedSqlError)):
        guard(sql, manager_scope)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT age, gender, state FROM customers",
        "SELECT c.age, oi.sale_price FROM order_items oi JOIN customers c USING (customer_key)",
        "SELECT age, state, COUNT(*) OVER () AS total FROM customers",
    ],
    ids=["raw-person-rows", "joined-person-rows", "window-is-not-aggregation"],
)
def test_guard_unaggregated_rows_about_people_are_rejected(
    sql: str, manager_scope: AccessScope
) -> None:
    with pytest.raises(CustomerLevelDataError):
        guard(sql, manager_scope)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT APPROX_COUNT_DISTINCT(customer_key) AS buyers FROM orders",
        "SELECT c.state, COUNT(DISTINCT oi.customer_key) AS buyers, SUM(oi.sale_price) AS rev "
        "FROM order_items oi JOIN customers c USING (customer_key) GROUP BY 1",
        "SELECT COUNT(*) AS customers FROM customers",
    ],
    ids=["approx-distinct", "aggregated-join", "count-star"],
)
def test_guard_aggregates_over_people_are_allowed(sql: str, manager_scope: AccessScope) -> None:
    assert guard(sql, manager_scope).sql


# --- Whole rows, containers and per-customer groupings (final review, 2026-11-26) ---


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT c FROM customers AS c",
        "SELECT TO_JSON_STRING(oi) AS j FROM order_items AS oi",
        "SELECT FORMAT('%t', c) AS t FROM customers c",
        "SELECT s.f FROM (SELECT STRUCT(customer_key AS f) AS s FROM customers)",
        "SELECT k FROM (SELECT ARRAY_AGG(customer_key) AS arr FROM customers) t, "
        "UNNEST(t.arr) AS k",
        "SELECT ARRAY_AGG(STRUCT(age, state, gender)) AS people FROM customers",
        "SELECT STRING_AGG(CAST(age AS STRING), ',') AS ages FROM customers",
        "SELECT STRING_AGG(brand) AS keys FROM (SELECT customer_key AS brand FROM customers)",
        "SELECT STRING_AGG(CAST(order_id AS STRING)) AS ids FROM orders",
        "SELECT STRING_AGG(brand) AS ages FROM (SELECT CAST(age AS STRING) AS brand "
        "FROM customers)",
        "WITH t AS (SELECT CONCAT(state, '/', gender) AS category FROM customers) "
        "SELECT STRING_AGG(category) AS people FROM t",
        "SELECT STRING_AGG(p.brand) AS b FROM products p JOIN order_items oi "
        "ON oi.product_id = p.id GROUP BY oi.id",
        "SELECT x FROM UNNEST([(SELECT MAX(age) FROM customers)]) AS x",
        "SELECT x FROM customers c, UNNEST([c.age]) AS x",
    ],
    ids=[
        "whole-row",
        "to-json",
        "format-row",
        "struct",
        "unnest",
        "array-of-struct",
        "string-agg",
        "string-agg-of-renamed-key",
        "string-agg-of-order-ids",
        "string-agg-of-renamed-attribute",
        "string-agg-of-renamed-attributes-in-cte",
        "string-agg-per-line-item",
        "unnest-of-subquery",
        "unnest-of-column",
    ],
)
def test_guard_row_values_and_containers_are_rejected(sql: str, manager_scope: AccessScope) -> None:
    with pytest.raises((CustomerLevelDataError, UnsupportedSqlError)):
        guard(sql, manager_scope)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT a, st FROM (SELECT MAX(age) AS a, MAX(state) AS st FROM customers "
        "GROUP BY customer_key)",
        "SELECT MAX(c.age) AS a, MAX(c.state) AS st FROM order_items oi "
        "JOIN customers c USING (customer_key) GROUP BY oi.order_id",
        "SELECT a FROM (SELECT customer_key AS k, MAX(age) AS a FROM customers GROUP BY 1)",
        "WITH per AS (SELECT customer_key, ANY_VALUE(gender) AS g, SUM(1) AS n FROM customers "
        "GROUP BY customer_key) SELECT g, n FROM per",
        "SELECT (SELECT age FROM customers LIMIT 1) AS a",
        "SELECT x FROM (SELECT age AS x FROM customers) ORDER BY x LIMIT 1 OFFSET 7",
        "SELECT FIRST_VALUE(age) OVER (ORDER BY signup_month) AS a FROM customers",
        "SELECT c.gender, oi.sale_price FROM order_items oi JOIN customers c "
        "USING (customer_key) WHERE oi.order_id = 42",
    ],
    ids=[
        "inner-group-by-key",
        "group-by-order",
        "group-by-ordinal",
        "cte-per-customer",
        "scalar-subquery",
        "aliased-through-subquery",
        "window-value",
        "one-order",
    ],
)
def test_guard_per_customer_groupings_do_not_anonymize(
    sql: str, manager_scope: AccessScope
) -> None:
    with pytest.raises(CustomerLevelDataError):
        guard(sql, manager_scope)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT state, AVG(age) AS avg_age FROM customers GROUP BY state",
        "WITH per AS (SELECT customer_key, COUNT(*) AS n FROM orders GROUP BY customer_key) "
        "SELECT AVG(n) AS avg_orders_per_customer FROM per",
        "WITH per AS (SELECT customer_key, MAX(state) AS st FROM customers GROUP BY customer_key) "
        "SELECT st, COUNT(*) AS customers FROM per GROUP BY st",
        "SELECT order_id, SUM(sale_price) AS total FROM order_items GROUP BY order_id "
        "ORDER BY total DESC LIMIT 10",
        "SELECT status, COUNT(DISTINCT order_id) AS orders FROM orders GROUP BY status "
        "ORDER BY orders DESC",
    ],
    ids=["avg-by-state", "avg-per-customer", "regrouped", "order-totals", "alias-named-like-table"],
)
def test_guard_legitimate_aggregations_still_pass(sql: str, manager_scope: AccessScope) -> None:
    assert guard(sql, manager_scope).sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT m, COUNT(*) AS items FROM UNNEST([DATE '2026-09-01', DATE '2026-10-01']) AS m "
        "JOIN order_items oi ON DATE_TRUNC(DATE(oi.created_at), MONTH) = m GROUP BY m",
        "SELECT d FROM UNNEST(GENERATE_DATE_ARRAY('2026-01-01', '2026-03-01', INTERVAL 1 MONTH)) "
        "AS d",
        "SELECT brand, STRING_AGG(DISTINCT category, ', ') AS categories FROM products "
        "GROUP BY brand",
        "SELECT SUM(sale_price) AS spend FROM order_items GROUP BY customer_key "
        "ORDER BY spend DESC LIMIT 5",
    ],
    ids=["literal-months", "generated-dates", "categories-per-brand", "top-spend-ranking"],
)
def test_guard_analyst_patterns_over_literals_and_product_attributes_pass(
    sql: str, manager_scope: AccessScope
) -> None:
    assert guard(sql, manager_scope).min_group_size is None


# --- Minimum group size (k-anonymity) ------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "having"),
    [
        (
            "SELECT state, AVG(age) AS avg_age FROM customers GROUP BY state",
            "HAVING COUNT(DISTINCT customers.customer_key) >= 5",
        ),
        (
            "SELECT oi.id, MAX(c.age) AS age FROM order_items oi "
            "JOIN customers c ON c.customer_key = oi.customer_key GROUP BY oi.id",
            "HAVING COUNT(DISTINCT oi.customer_key) >= 5",
        ),
        (
            "SELECT SUM(oi.sale_price) AS spend FROM order_items oi "
            "JOIN customers c ON c.customer_key = oi.customer_key "
            "WHERE c.age = 33 AND c.state = 'Texas'",
            "HAVING COUNT(DISTINCT oi.customer_key) >= 5",
        ),
        (
            "WITH per AS (SELECT customer_key AS k, MAX(state) AS st FROM customers "
            "GROUP BY customer_key) SELECT st, COUNT(*) AS n FROM per GROUP BY st HAVING n > 1",
            "HAVING (n > 1) AND COUNT(DISTINCT per.k) >= 5",
        ),
    ],
    ids=["group-by-attribute", "attribute-per-line-item", "singling-out-filter", "renamed-key"],
)
def test_guard_aggregates_about_people_get_a_minimum_group_size(
    sql: str, having: str, manager_scope: AccessScope
) -> None:
    result = guard(sql, manager_scope)

    assert having in result.sql
    assert result.min_group_size == 5


def test_guard_minimum_group_size_reaches_inner_aggregations(manager_scope: AccessScope) -> None:
    # The grouping that could expose a small group is inside the CTE, not in the output.
    result = guard(
        "WITH by_state AS (SELECT state, AVG(age) AS avg_age FROM customers GROUP BY state) "
        "SELECT state, avg_age FROM by_state ORDER BY avg_age DESC",
        manager_scope,
    )

    assert "GROUP BY state HAVING COUNT(DISTINCT customers.customer_key) >= 5" in result.sql


def test_guard_attribute_grouping_without_customer_key_in_reach_is_rejected(
    manager_scope: AccessScope,
) -> None:
    with pytest.raises(CustomerLevelDataError, match="must read customer_key in every SELECT"):
        guard(
            "WITH rows AS (SELECT c.state, oi.sale_price FROM order_items oi "
            "JOIN customers c ON c.customer_key = oi.customer_key) "
            "SELECT state, SUM(sale_price) AS revenue FROM rows GROUP BY state",
            manager_scope,
        )


def test_guard_rows_picked_by_customer_attributes_are_rejected(
    manager_scope: AccessScope,
) -> None:
    # Each returned order would be known to belong to a 33-year-old from Texas.
    with pytest.raises(CustomerLevelDataError):
        guard(
            "SELECT o.order_id FROM orders o JOIN customers c ON c.customer_key = o.customer_key "
            "WHERE c.age = 33 AND c.state = 'Texas'",
            manager_scope,
        )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT o.order_id FROM orders o JOIN customers c "
        "ON c.customer_key = o.customer_key AND c.age = 33 AND c.state = 'Texas'",
        "SELECT SUM(oi.sale_price) AS spend FROM order_items oi "
        "JOIN customers c ON c.customer_key = oi.customer_key "
        "GROUP BY oi.customer_key HAVING MAX(c.age) = 33",
        "SELECT oi.sale_price FROM order_items oi "
        "JOIN customers c ON c.customer_key = oi.customer_key "
        "QUALIFY c.age = 33",
        "SELECT oi.sale_price FROM order_items oi "
        "JOIN customers c ON c.customer_key = oi.customer_key ORDER BY c.age",
    ],
    ids=["join-condition", "having", "qualify", "order-by"],
)
def test_guard_rows_picked_by_attributes_outside_where_are_rejected(
    sql: str, manager_scope: AccessScope
) -> None:
    with pytest.raises(CustomerLevelDataError):
        guard(sql, manager_scope)


def test_guard_singling_out_in_a_join_condition_gets_a_minimum_group_size(
    manager_scope: AccessScope,
) -> None:
    # The same filter as "singling-out-filter", moved from WHERE into the JOIN.
    result = guard(
        "SELECT SUM(oi.sale_price) AS spend FROM order_items oi "
        "JOIN customers c ON c.customer_key = oi.customer_key "
        "AND c.age = 33 AND c.state = 'Texas'",
        manager_scope,
    )

    assert "HAVING COUNT(DISTINCT oi.customer_key) >= 5" in result.sql
    assert result.min_group_size == 5


JOINED = "FROM order_items oi JOIN customers c ON c.customer_key = oi.customer_key"
OHIO = "SELECT customer_key AS k, {extra} FROM customers WHERE age = 33 AND state = 'Ohio'"


@pytest.mark.parametrize(
    "sql",
    [
        # Names are positional in a set operation: the key and attributes hide behind
        # the first branch's aliases.
        "WITH t AS (SELECT '' AS k, 0 AS a, '' AS s UNION ALL "
        "SELECT customer_key, age, state FROM customers) SELECT k, a, s FROM t",
        "WITH t AS (SELECT 0 AS a, 0.0 AS v UNION ALL SELECT oi.order_id, "
        f"IF(c.age = 33, oi.sale_price, 0) {JOINED}) SELECT SUM(v) AS s FROM t",
        "SELECT v, n FROM customers UNPIVOT(v FOR n IN (customer_key, state))",
        f"SELECT order_id, F, M FROM (SELECT oi.order_id, c.gender, c.age {JOINED}) "
        "PIVOT(MAX(age) FOR gender IN ('F', 'M'))",
        # A condition inside the aggregate picks a subgroup the threshold does not count.
        f"SELECT SUM(IF(c.age = 33 AND c.state = 'Ohio', oi.sale_price, 0)) AS s {JOINED}",
        f"SELECT COUNTIF(c.gender = 'F') AS women {JOINED}",
        f"SELECT MAX_BY(oi.sale_price, c.age) AS s {JOINED}",
        f"SELECT APPROX_TOP_COUNT(c.age, 3) AS ages {JOINED}",
        f"SELECT APPROX_QUANTILES(c.age, 100) AS ages {JOINED}",
        "WITH tgt AS (SELECT customer_key AS k, 0 AS m FROM customers WHERE age = 33 "
        "UNION ALL SELECT customer_key, 1 FROM customers WHERE state = 'Texas') "
        "SELECT SUM(IF(tgt.m = 0, oi.sale_price, 0)) AS s "
        "FROM order_items oi JOIN tgt ON tgt.k = oi.customer_key",
        f"WITH v AS (SELECT oi.customer_key, IF(c.age = 33, oi.sale_price, 0) AS part {JOINED}) "
        "SELECT SUM(part) AS s FROM v",
        f"WITH v AS (SELECT oi.customer_key, IF(c.age = 33, oi.sale_price, 0) AS age {JOINED}) "
        "SELECT SUM(age) AS s FROM v",
        # The filter sits in a CTE; the rows come back from somewhere else.
        f"WITH tgt AS ({OHIO.format(extra='1 AS one')}) SELECT oi.order_id, oi.sale_price "
        "FROM order_items oi WHERE oi.customer_key IN (SELECT k FROM tgt)",
        # ... or the members are flagged inside an expression.
        "WITH tgt AS (SELECT oi.created_at AS t, oi.customer_key AS k "
        f"{JOINED} WHERE c.age = 33 AND c.state = 'Ohio') "
        "SELECT SUM(IF(oi.created_at IN (SELECT t FROM tgt), oi.sale_price, 0)) AS s "
        "FROM order_items oi",
        # A per-person source that hides its key cannot be counted.
        "WITH tgt AS (SELECT oi.created_at AS t "
        f"{JOINED} WHERE c.age = 33 AND c.state = 'Ohio') "
        "SELECT SUM(IF(tgt.t = oi.created_at, oi.sale_price, 0)) AS s "
        "FROM order_items oi CROSS JOIN tgt",
        # A WHERE subquery narrows a SELECT that never counts customers: the products
        # one person bought.
        "SELECT p.category, COUNT(*) AS n FROM products p WHERE p.id IN ("
        "SELECT product_id FROM order_items WHERE customer_key IN ("
        "SELECT customer_key FROM customers WHERE age = 33 AND state = 'Ohio')) "
        "GROUP BY p.category",
        "SELECT COUNT(DISTINCT oi.product_id) AS n FROM order_items oi "
        "WHERE EXISTS (SELECT 1 FROM customers c WHERE c.customer_key = oi.customer_key "
        "AND c.age = 33 AND c.state = 'Ohio')",
        # The filtered customer is joined to other buyers through a product, and their
        # key is passed on: the count would be over the wrong people.
        "WITH tgt AS (SELECT oi2.customer_key AS k, oi.sale_price AS sp FROM order_items oi "
        "JOIN customers c ON c.customer_key = oi.customer_key AND c.age = 33 "
        "JOIN order_items oi2 ON oi2.product_id = oi.product_id) "
        "SELECT MAX(sp) AS s FROM tgt",
        "WITH tgt AS (SELECT oi.product_id AS pid, oi.sale_price AS sp FROM order_items oi "
        "JOIN customers c ON c.customer_key = oi.customer_key WHERE c.age = 33), "
        "mid AS (SELECT oi2.customer_key AS k, tgt.sp FROM order_items oi2 "
        "JOIN tgt ON tgt.pid = oi2.product_id) SELECT MAX(sp) AS s FROM mid",
        f"WITH tgt AS (SELECT oi2.customer_key AS k, oi.sale_price AS sp {JOINED} "
        "JOIN order_items oi2 ON oi2.customer_key = oi.customer_key OR "
        "oi2.product_id = oi.product_id WHERE c.age = 33) SELECT MAX(sp) AS s FROM tgt",
        "SELECT 1 AS c, c AS x FROM customers c",
        "WITH t AS (SELECT customer_key || 'x' FROM customers) SELECT f0_ FROM t",
        "WITH t(k) AS (SELECT customer_key FROM customers) SELECT k FROM t",
    ],
    ids=[
        "union-renames-key",
        "union-renames-conditional-value",
        "unpivot",
        "pivot",
        "conditional-sum",
        "countif",
        "max-by-attribute",
        "values-with-counts",
        "all-quantiles",
        "padded-union-with-marker",
        "conditional-value-from-cte",
        "conditional-value-named-age",
        "filter-in-cte-rows-outside",
        "membership-flag-subquery",
        "membership-flag-keyless-source",
        "products-narrowed-by-subquery",
        "exists-in-where",
        "other-buyers-key-through-product",
        "keyless-source-then-other-buyers",
        "key-equality-under-or",
        "whole-row-behind-alias",
        "auto-named-column",
        "cte-column-list",
    ],
)
def test_guard_per_customer_bypasses_are_rejected(sql: str, manager_scope: AccessScope) -> None:
    with pytest.raises((CustomerLevelDataError, UnsupportedSqlError)):
        guard(sql, manager_scope)


def test_guard_group_size_counts_the_key_of_every_source(manager_scope: AccessScope) -> None:
    # A padded first source must not stand in for the customers the groups describe.
    result = guard(
        "SELECT c.age, c.state, COUNT(*) AS n FROM order_items pad "
        "JOIN order_items oi ON pad.status = oi.status "
        "JOIN customers c ON c.customer_key = oi.customer_key GROUP BY c.age, c.state",
        manager_scope,
    )

    for alias in ("pad", "oi", "c"):
        assert f"COUNT(DISTINCT {alias}.customer_key) >= 5" in result.sql


def test_guard_filter_in_cte_puts_the_group_size_on_the_aggregate_that_reads_it(
    manager_scope: AccessScope,
) -> None:
    # The sum of the one 33-year-old in Ohio: the filter is in a CTE, the SUM outside.
    result = guard(
        f"WITH tgt AS ({OHIO.format(extra='1 AS one')}) SELECT SUM(oi.sale_price) AS s "
        "FROM order_items oi JOIN tgt ON tgt.k = oi.customer_key",
        manager_scope,
    )

    assert "COUNT(DISTINCT oi.customer_key) >= 5 AND COUNT(DISTINCT tgt.k) >= 5" in result.sql


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT c.state, AVG(c.age) AS avg_age, COUNT(DISTINCT oi.customer_key) AS buyers, "
        f"SUM(oi.sale_price) AS revenue {JOINED} "
        "WHERE c.state IN ('Texas', 'California') GROUP BY c.state",
        "WITH per AS (SELECT oi.customer_key, c.state, SUM(oi.sale_price) AS spend, "
        f"COUNT(DISTINCT oi.order_id) AS orders {JOINED} "
        "WHERE c.state IN ('Texas', 'California') GROUP BY oi.customer_key, c.state) "
        "SELECT state, AVG(spend) AS avg_spend, AVG(orders) AS avg_orders, "
        "COUNT(DISTINCT customer_key) AS buyers FROM per GROUP BY state",
        "WITH tx AS (SELECT oi.customer_key, oi.sale_price, c.traffic_source, "
        "CASE WHEN c.age < 30 THEN 'under 30' ELSE '30+' END AS age_band "
        f"{JOINED}) SELECT traffic_source, age_band, SUM(sale_price) AS revenue "
        "FROM tx GROUP BY traffic_source, age_band",
        "WITH by_state AS (SELECT c.state, SUM(oi.sale_price) AS revenue "
        f"{JOINED} GROUP BY c.state) "
        "SELECT state, revenue, revenue / SUM(revenue) OVER () AS share FROM by_state "
        "UNION ALL SELECT 'all', SUM(revenue), 1 FROM by_state",
        "SELECT state, APPROX_QUANTILES(age, 2)[OFFSET(1)] AS median_age FROM customers "
        "GROUP BY state",
        "WITH tx AS (SELECT oi.customer_key, o.status, c.gender, oi.sale_price "
        "FROM order_items oi JOIN orders o ON o.order_id = oi.order_id "
        "JOIN customers c USING (customer_key)) "
        "SELECT gender, status, SUM(sale_price) AS revenue FROM tx GROUP BY gender, status",
    ],
    ids=[
        "state-comparison",
        "per-customer-then-average",
        "bands-through-cte",
        "share-and-total",
        "median-age",
        "three-tables-joined-on-order-and-key",
    ],
)
def test_guard_group_analyses_over_customer_attributes_pass(
    sql: str, manager_scope: AccessScope
) -> None:
    assert guard(sql, manager_scope).min_group_size == 5


def test_guard_ranking_without_attributes_is_not_given_a_group_size(
    manager_scope: AccessScope,
) -> None:
    result = guard(
        "SELECT order_id, SUM(sale_price) AS total FROM order_items GROUP BY order_id "
        "ORDER BY total DESC LIMIT 10",
        manager_scope,
    )

    assert result.min_group_size is None


def test_guard_product_only_query_has_no_group_size_rule(manager_scope: AccessScope) -> None:
    result = guard(
        "SELECT brand, AVG(retail_price) AS p FROM products GROUP BY brand", manager_scope
    )

    assert "HAVING" not in result.sql
    assert result.min_group_size is None


def test_guard_group_size_rule_survives_an_output_named_like_its_table(
    manager_scope: AccessScope,
) -> None:
    # HAVING resolves the alias "customers" before the table of the same name.
    result = guard(
        "SELECT state, COUNT(DISTINCT customer_key) AS customers FROM customers GROUP BY state",
        manager_scope,
    )

    assert "HAVING COUNT(DISTINCT customer_key) >= 5" in result.sql

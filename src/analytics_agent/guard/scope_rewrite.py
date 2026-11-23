"""Scoped CTEs that replace logical table names with brand-filtered, PII-free data.

Client rule: customer and order data is visible only through purchases of in-scope products.
Query parameters bound at execution time:
  @brands - ARRAY<STRING>, only for restricted scopes
  @salt   - STRING secret for customer pseudonyms (bound by the executor, never by the agent)
"""

import re

from analytics_agent.guard.logical_schema import LOGICAL_TABLES

SCOPED_ITEMS_CTE = "_scoped_items"
RESERVED_NAMES: frozenset[str] = frozenset({SCOPED_ITEMS_CTE, *LOGICAL_TABLES})
CTE_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

DATASET_PATTERN = re.compile(r"^[a-z][a-z0-9-]{4,61}[a-z0-9]\.[A-Za-z0-9_]{1,1024}$")

CUSTOMER_KEY = "TO_HEX(SHA256(CONCAT(@salt, CAST({column} AS STRING))))"

SCOPED_CTES_TEMPLATE = """
WITH
  {scoped_items} AS (
    SELECT oi.* FROM `{dataset}.order_items` oi
    JOIN `{dataset}.products` p ON p.id = oi.product_id
    {item_filter}),
  products AS (
    SELECT {product_columns}
    FROM `{dataset}.products`
    {product_filter}),
  order_items AS (
    SELECT id, order_id, product_id, status, created_at, shipped_at, delivered_at,
           returned_at, sale_price, {item_customer_key} AS customer_key
    FROM {scoped_items}),
  orders AS (
    SELECT order_id, status, created_at, shipped_at, delivered_at, returned_at,
           {order_customer_key} AS customer_key
    FROM `{dataset}.orders`
    WHERE order_id IN (SELECT order_id FROM {scoped_items})),
  customers AS (
    SELECT {user_customer_key} AS customer_key,
           age, gender, state, country, traffic_source,
           DATE_TRUNC(DATE(created_at), MONTH) AS signup_month
    FROM `{dataset}.users`
    WHERE id IN (SELECT user_id FROM {scoped_items}))
SELECT 1
"""


def build_scoped_ctes_sql(dataset: str, restricted: bool) -> str:
    """Return `WITH <scoped CTEs> SELECT 1`; the caller grafts the CTEs onto the agent query."""
    if not DATASET_PATTERN.match(dataset):
        raise ValueError(f"Invalid source dataset: {dataset!r}")

    return SCOPED_CTES_TEMPLATE.format(
        dataset=dataset,
        scoped_items=SCOPED_ITEMS_CTE,
        item_filter="WHERE p.brand IN UNNEST(@brands)" if restricted else "",
        product_filter="WHERE brand IN UNNEST(@brands)" if restricted else "",
        product_columns=", ".join(LOGICAL_TABLES["products"].column_names),
        item_customer_key=CUSTOMER_KEY.format(column="user_id"),
        order_customer_key=CUSTOMER_KEY.format(column="user_id"),
        user_customer_key=CUSTOMER_KEY.format(column="id"),
    )

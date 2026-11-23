# /// script
# requires-python = ">=3.12"
# dependencies = ["google-cloud-bigquery>=3.25", "db-dtypes", "pandas"]
# ///
"""Smoke test: BigQuery access + schema exploration of thelook_ecommerce.

Prints only metadata and aggregates — no raw PII rows.
"""

import os
import sys

import pandas as pd
from google.cloud import bigquery

DATASET = "bigquery-public-data.thelook_ecommerce"
TABLES = ["orders", "order_items", "products", "users"]
pd.set_option("display.width", 200)
pd.set_option("display.max_columns", 20)

client = bigquery.Client(project=os.environ.get("GOOGLE_CLOUD_PROJECT"))
print(f"Billing project: {client.project}\n")

# 1. Schemas (metadata API — free)
for name in TABLES:
    t = client.get_table(f"{DATASET}.{name}")
    print(f"=== {name}: {t.num_rows:,} rows, {t.num_bytes / 1e6:.1f} MB ===")
    for f in t.schema:
        desc = f" — {f.description}" if f.description else ""
        print(f"  {f.name:<24} {f.field_type:<10}{desc}")
    print()


def q(sql: str) -> pd.DataFrame:
    dry = client.query(sql, job_config=bigquery.QueryJobConfig(dry_run=True, use_query_cache=False))
    print(f"-- dry-run: {dry.total_bytes_processed / 1e6:.1f} MB")
    cfg = bigquery.QueryJobConfig(maximum_bytes_billed=2 * 10**9)
    return client.query(sql, job_config=cfg).result().to_dataframe()


# 2. Candidate "ownership" dimensions for per-user product scoping
print("=== products: cardinality of scoping dimensions ===")
print(
    q(f"""
SELECT COUNT(*) AS products,
       COUNT(DISTINCT brand) AS brands,
       COUNT(DISTINCT category) AS categories,
       COUNT(DISTINCT department) AS departments,
       COUNT(DISTINCT distribution_center_id) AS dcs
FROM `{DATASET}.products`""").to_string(index=False),
    "\n",
)

print("=== top categories by revenue ===")
print(
    q(f"""
SELECT p.department, p.category, COUNT(DISTINCT p.brand) AS brands,
       ROUND(SUM(oi.sale_price)) AS revenue
FROM `{DATASET}.order_items` oi JOIN `{DATASET}.products` p ON p.id = oi.product_id
WHERE oi.status NOT IN ('Cancelled', 'Returned')
GROUP BY 1, 2 ORDER BY revenue DESC LIMIT 15""").to_string(index=False),
    "\n",
)

# 3. Time range + statuses (relevant for "last month" / "Q1" questions)
print("=== orders: time range and statuses ===")
print(
    q(f"""
SELECT status, COUNT(*) AS orders, MIN(created_at) AS first, MAX(created_at) AS last
FROM `{DATASET}.orders` GROUP BY 1 ORDER BY 2 DESC""").to_string(index=False),
    "\n",
)

# 4. Small-group risk for PII (k-anonymity): how many cities have < 10 users
print("=== users: geography granularity ===")
print(
    q(f"""
WITH c AS (SELECT country, state, city, COUNT(*) n FROM `{DATASET}.users` GROUP BY 1, 2, 3)
SELECT COUNT(DISTINCT country) AS countries, COUNT(*) AS cities,
       COUNTIF(n < 10) AS cities_lt_10_users, COUNTIF(n = 1) AS cities_with_1_user
FROM c""").to_string(index=False)
)

print("\nOK", file=sys.stderr)

"""Product catalogue (brands, categories, departments) for canonical report tagging.

A fixed, trusted query written by us, not by the agent, so it does not go through the
SQL guard. It reads only the products table, which holds no customer data.
"""

import datetime as dt
from dataclasses import dataclass

from google.cloud import bigquery

from analytics_agent.reports.entities import Catalogue

CATALOGUE_SQL = """
SELECT 'brand' AS kind, brand AS value FROM `{dataset}.products` WHERE brand IS NOT NULL
UNION DISTINCT
SELECT 'category', category FROM `{dataset}.products` WHERE category IS NOT NULL
UNION DISTINCT
SELECT 'department', department FROM `{dataset}.products` WHERE department IS NOT NULL
"""


def load_catalogue(client: bigquery.Client, source_dataset: str, timeout_s: float) -> Catalogue:
    job = client.query(
        CATALOGUE_SQL.format(dataset=source_dataset),
        job_config=bigquery.QueryJobConfig(maximum_bytes_billed=10**8),
        timeout=timeout_s,
    )
    values: dict[str, set[str]] = {"brand": set(), "category": set(), "department": set()}
    for row in job.result(timeout=timeout_s):
        values[row["kind"]].add(row["value"])
    return Catalogue(
        brands=frozenset(values["brand"]),
        categories=frozenset(values["category"]),
        departments=frozenset(values["department"]),
    )


@dataclass(frozen=True)
class DataBounds:
    first_order: dt.date
    last_order: dt.date


BOUNDS_SQL = (
    "SELECT DATE(MIN(created_at)) AS first, DATE(MAX(created_at)) AS last FROM `{dataset}.orders`"
)


def load_data_bounds(client: bigquery.Client, source_dataset: str, timeout_s: float) -> DataBounds:
    """Date range of the data, so the agent writes explicit periods without probing."""
    job = client.query(
        BOUNDS_SQL.format(dataset=source_dataset),
        job_config=bigquery.QueryJobConfig(maximum_bytes_billed=10**8),
        timeout=timeout_s,
    )
    row = next(iter(job.result(timeout=timeout_s)))
    return DataBounds(first_order=row["first"], last_order=row["last"])

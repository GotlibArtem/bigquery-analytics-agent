"""Logical, PII-free schema exposed to the agent (products, order_items, orders, customers).

This is the only schema the agent ever sees. The guard rewrites each logical table into a
brand-scoped CTE over the physical dataset (see scope_rewrite.py).
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class LogicalColumn:
    name: str
    type: str
    description: str


@dataclass(frozen=True)
class LogicalTable:
    name: str
    description: str
    columns: tuple[LogicalColumn, ...]

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(column.name for column in self.columns)


C = LogicalColumn

LOGICAL_TABLES: dict[str, LogicalTable] = {
    table.name: table
    for table in (
        LogicalTable(
            name="products",
            description="Product catalogue, limited to the user's brands.",
            columns=(
                C("id", "INTEGER", "Product id"),
                C("name", "STRING", "Product name"),
                C("brand", "STRING", "Brand"),
                C("category", "STRING", "Category, e.g. Jeans, Outerwear & Coats"),
                C("department", "STRING", "Men or Women"),
                C("retail_price", "FLOAT", "List price"),
                C("cost", "FLOAT", "Unit cost"),
                C("sku", "STRING", "Stock keeping unit"),
                C("distribution_center_id", "INTEGER", "Distribution center id"),
            ),
        ),
        LogicalTable(
            name="order_items",
            description="Line items of in-scope products. One row per item sold.",
            columns=(
                C("id", "INTEGER", "Line item id"),
                C("order_id", "INTEGER", "Order id"),
                C("product_id", "INTEGER", "Product id"),
                C("customer_key", "STRING", "Pseudonymous customer id"),
                C("status", "STRING", "Shipped, Complete, Processing, Cancelled, Returned"),
                C("created_at", "TIMESTAMP", "Item ordered at (UTC)"),
                C("shipped_at", "TIMESTAMP", "Shipped at (UTC)"),
                C("delivered_at", "TIMESTAMP", "Delivered at (UTC)"),
                C("returned_at", "TIMESTAMP", "Returned at (UTC)"),
                C("sale_price", "FLOAT", "Price paid for this item"),
            ),
        ),
        LogicalTable(
            name="orders",
            description="Orders that contain at least one in-scope item.",
            columns=(
                C("order_id", "INTEGER", "Order id"),
                C("customer_key", "STRING", "Pseudonymous customer id"),
                C("status", "STRING", "Shipped, Complete, Processing, Cancelled, Returned"),
                C("created_at", "TIMESTAMP", "Order placed at (UTC)"),
                C("shipped_at", "TIMESTAMP", "Shipped at (UTC)"),
                C("delivered_at", "TIMESTAMP", "Delivered at (UTC)"),
                C("returned_at", "TIMESTAMP", "Returned at (UTC)"),
            ),
        ),
        LogicalTable(
            name="customers",
            description="Customers who bought at least one in-scope item. No direct identifiers.",
            columns=(
                C("customer_key", "STRING", "Pseudonymous customer id"),
                C("age", "INTEGER", "Age"),
                C("gender", "STRING", "M or F"),
                C("state", "STRING", "State / region"),
                C("country", "STRING", "Country"),
                C("traffic_source", "STRING", "Acquisition channel, e.g. Search, Email"),
                C("signup_month", "DATE", "First day of the month the account was created (UTC)"),
            ),
        ),
    )
}

JOIN_KEYS: tuple[str, ...] = (
    "order_items.product_id = products.id",
    "order_items.order_id = orders.order_id",
    "customer_key joins order_items, orders and customers",
)

# Columns that exist in the physical tables but are never exposed.
# The value is the hint returned to the agent.
FORBIDDEN_COLUMNS: dict[str, str] = {
    "user_id": "use customer_key (a pseudonymous id) instead",
    "first_name": "personal names are not available",
    "last_name": "personal names are not available",
    "email": "contact details are not available",
    "street_address": "addresses are not available; aggregate by state or country",
    "postal_code": "postal codes are not available; aggregate by state or country",
    "city": "city is too granular (re-identification risk); aggregate by state or country",
    "latitude": "coordinates are not available; aggregate by state or country",
    "longitude": "coordinates are not available; aggregate by state or country",
    "user_geom": "coordinates are not available; aggregate by state or country",
}

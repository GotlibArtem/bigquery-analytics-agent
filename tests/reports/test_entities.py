import pytest

from analytics_agent.reports.entities import Catalogue, extract_entities
from analytics_agent.reports.models import Entity, EntityKind


@pytest.fixture
def catalogue() -> Catalogue:
    return Catalogue(
        brands=frozenset({"Levi's", "Calvin Klein", "Columbia"}),
        categories=frozenset({"Jeans", "Outerwear & Coats"}),
        departments=frozenset({"Men", "Women"}),
    )


def test_extract_entities_equality_filter_returns_canonical_brand(catalogue: Catalogue) -> None:
    sql = (
        "SELECT SUM(sale_price) AS r FROM order_items oi JOIN products p "
        "ON p.id = oi.product_id WHERE LOWER(p.brand) = 'x' OR p.brand = 'levi\\'s'"
    )

    entities = extract_entities([sql], catalogue)

    assert entities == frozenset({Entity(EntityKind.BRAND, "Levi's")})


def test_extract_entities_in_list_returns_all_known_values(catalogue: Catalogue) -> None:
    sql = (
        "SELECT category, COUNT(*) AS n FROM products "
        "WHERE category IN ('Jeans', 'Outerwear & Coats', 'Socks') AND department = 'Women' "
        "GROUP BY 1"
    )

    entities = extract_entities([sql], catalogue)

    assert entities == frozenset(
        {
            Entity(EntityKind.CATEGORY, "Jeans"),
            Entity(EntityKind.CATEGORY, "Outerwear & Coats"),
            Entity(EntityKind.DEPARTMENT, "Women"),
        }
    )


def test_extract_entities_merges_across_queries(catalogue: Catalogue) -> None:
    entities = extract_entities(
        [
            "SELECT 1 AS a FROM products WHERE brand = 'Columbia'",
            "SELECT 1 AS a FROM products WHERE brand = 'Calvin Klein'",
        ],
        catalogue,
    )

    assert {entity.value for entity in entities} == {"Columbia", "Calvin Klein"}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1 AS a FROM products WHERE name = 'Columbia'",  # not an entity column
        "SELECT 1 AS a FROM products WHERE brand = 'Nonexistent Brand'",  # not in catalogue
        "SELECT 1 AS a FROM products WHERE brand LIKE '%Levi%'",  # not an exact filter
        "this is not sql (",
    ],
    ids=["other-column", "unknown-value", "like", "unparsable"],
)
def test_extract_entities_ignores_non_entity_filters(sql: str, catalogue: Catalogue) -> None:
    assert extract_entities([sql], catalogue) == frozenset()


def test_extract_entities_double_quoted_string_is_recognised(catalogue: Catalogue) -> None:
    sql = 'SELECT 1 AS a FROM products WHERE brand = "Levi\'s"'

    assert extract_entities([sql], catalogue) == frozenset({Entity(EntityKind.BRAND, "Levi's")})

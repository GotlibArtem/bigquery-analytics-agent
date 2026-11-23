"""Tag reports with the business entities they are about, from the SQL filters behind them.

"Delete all reports mentioning Levi's" then matches structured tags instead of fuzzy text.
Only exact filters (`=`, `IN`) on brand / category / department count, and only values that
exist in the product catalogue, so tags are canonical and free of LLM spelling variants.
"""

from collections.abc import Iterable
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from analytics_agent.reports.models import Entity, EntityKind

ENTITY_COLUMNS: dict[str, EntityKind] = {kind.value: kind for kind in EntityKind}


@dataclass(frozen=True)
class Catalogue:
    brands: frozenset[str]
    categories: frozenset[str]
    departments: frozenset[str]

    def resolve(self, kind: EntityKind, value: str) -> Entity | None:
        values = {
            EntityKind.BRAND: self.brands,
            EntityKind.CATEGORY: self.categories,
            EntityKind.DEPARTMENT: self.departments,
        }[kind]
        wanted = value.strip().casefold()
        for canonical in values:
            if canonical.casefold() == wanted:
                return Entity(kind=kind, value=canonical)
        return None


def extract_entities(sql_queries: Iterable[str], catalogue: Catalogue) -> frozenset[Entity]:
    entities: set[Entity] = set()
    for sql in sql_queries:
        try:
            tree = sqlglot.parse_one(sql, read="bigquery")
        except SqlglotError:
            continue
        for kind, literal in entity_filters(tree):
            entity = catalogue.resolve(kind, literal)
            if entity is not None:
                entities.add(entity)
    return frozenset(entities)


def entity_filters(tree: exp.Expr) -> Iterable[tuple[EntityKind, str]]:
    """Yield (kind, value) for `col = 'v'`, `'v' = col` and `col IN ('a', 'b')`."""
    for node in tree.find_all(exp.EQ):
        for column, other in ((node.this, node.expression), (node.expression, node.this)):
            kind = entity_kind(column)
            if kind and isinstance(other, exp.Literal) and other.is_string:
                yield kind, other.this
    for in_node in tree.find_all(exp.In):
        kind = entity_kind(in_node.this)
        if kind:
            for item in in_node.expressions:
                if isinstance(item, exp.Literal) and item.is_string:
                    yield kind, item.this


def entity_kind(node: exp.Expr | None) -> EntityKind | None:
    if isinstance(node, exp.Column):
        return ENTITY_COLUMNS.get(node.name.lower())
    return None

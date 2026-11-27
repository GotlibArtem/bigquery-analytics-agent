"""The guard's rules about individual customers.

Two kinds of data are tracked through the query by output name (and by position through
UNION): the customer key, and customer attributes (age, gender, state, ...).

Always:
- nothing computed from the customer key is returned, except distinct counts;
- a computed column may not take the name of the key or of an attribute, and columns
  BigQuery names itself (f0_) may not be referenced, so a name always tells its origin.

Once a query mentions a customer attribute anywhere ("touched"), it is treated as a
question about a group of people, and six population rules apply:
- O: the result rows may not be per customer or per order;
- K: every SELECT that collapses per-person rows gets
  `HAVING COUNT(DISTINCT key) >= k` for the key of *every* source it reads, and every
  per-person source must expose its key. A filter, a join or a padded source can then
  shrink or widen a group, but not hide how many customers it describes;
- A: inside an aggregate an attribute may only be the measured column itself
  of a plain statistic (AVG(age)), never part of a condition
  (SUM(IF(age = 33, ...))): a condition picks a
  subgroup the HAVING above does not count;
- S: a per-person subquery may only be a source (FROM / JOIN), where rule K counts its
  key. In an expression it could flag members of a subgroup; in WHERE (IN, EXISTS) it
  could narrow a SELECT over other rows, such as the products one customer bought,
  without that SELECT ever counting customers;
- J: a SELECT that keeps per-person rows and reads several per-person sources must join
  them on the customer key (or on order_id): otherwise it could filter one customer,
  join other customers through a product, and pass their key on as "the" key;
- U: per-person rows may not be combined with UNION / INTERSECT / EXCEPT: branches with
  different filters and a marker column would mix a subgroup into a larger group.

What this does not stop is differencing across queries (two allowed aggregates whose
difference is one customer). Production enforces group sizes in the engine (BigQuery
aggregation threshold policy on the authorized views); see docs/design.md.
"""

import re

from sqlglot import exp

from analytics_agent.guard.exceptions import CustomerLevelDataError, UnsupportedSqlError
from analytics_agent.guard.lineage import (
    KEY_COUNTERS,
    PERSON_ATTRIBUTES,
    PersonLevels,
    derived_names,
    keys_in_reach,
    named_projections,
    outer_selects,
    references,
    source_key,
    sources,
)

CUSTOMER_LEVEL_HINT = (
    "Results may not list individual customers (re-identification risk). Aggregate them, "
    "e.g. COUNT(DISTINCT customer_key), or return only the measures of a ranking."
)
CONDITION_HINT = (
    "Inside an aggregate a customer attribute may only be the measured column of a plain "
    "statistic (AVG(age), COUNT(DISTINCT state), or a median written as "
    "APPROX_QUANTILES(age, 2)[OFFSET(1)]), not part of a condition (COUNTIF, "
    "SUM(IF(...)), SUM(CASE ...)). Put the condition in WHERE, or GROUP BY the attribute "
    "and read the split from the rows."
)
SUBQUERY_HINT = (
    "In a query about customer attributes, a subquery over customer or order rows may "
    "only be used in FROM / JOIN, not in WHERE (IN, EXISTS) or inside an expression. "
    "Make it a CTE that keeps customer_key and JOIN it."
)
SET_OPERATION_HINT = (
    "In a query about customer attributes, UNION / INTERSECT / EXCEPT may only combine "
    "aggregated results. Aggregate each part first, or use one SELECT with CASE."
)
JOIN_HINT = (
    "In a query about customer attributes, a SELECT that keeps customer or order rows "
    "must join its customer and order sources to each other on customer_key (or on "
    "order_id), with qualified column names: a.customer_key = b.customer_key. To relate "
    "customers through something else (a product), aggregate each side first."
)
ORDER_TABLES = frozenset({"orders", "order_items"})
RESERVED_OUTPUT_NAMES = frozenset({"customer_key", *PERSON_ATTRIBUTES})
AUTO_NAME = re.compile(r"^f\d+_$")
# Aggregates that return one number about the group; APPROX_TOP_COUNT and the like
# return the values themselves with their counts.
MEASURES: tuple[type[exp.Expr], ...] = (
    exp.Avg,
    exp.Min,
    exp.Max,
    exp.Sum,
    exp.Count,
    exp.ApproxDistinct,
    exp.Stddev,
    exp.StddevPop,
    exp.StddevSamp,
    exp.Variance,
    exp.VariancePop,
)
TRANSPARENT: tuple[type[exp.Expr], ...] = (exp.Distinct, exp.Cast, exp.TryCast, exp.Paren)


class PeopleRules:
    def __init__(self, tree: exp.Expr, min_group_size: int) -> None:
        self.tree = tree
        self.min_group_size = min_group_size
        self.key_names = derived_names(tree, {"customer_key"})
        self.levels = PersonLevels(tree, self.key_names)
        self.person_names = self.levels.person_names()
        self.ctes = {cte.alias.lower(): cte.this for cte in tree.find_all(exp.CTE)}
        self.touched = any(
            column.name.lower() in self.person_names for column in tree.find_all(exp.Column)
        )

    def check(self) -> None:
        self.check_names()
        self.check_outputs()
        if self.touched:
            self.check_aggregate_arguments()
            self.check_subqueries()
            self.check_set_operations()
            self.check_joins()

    def check_names(self) -> None:
        for column in self.tree.find_all(exp.Column):
            if AUTO_NAME.match(column.name.lower()):
                raise UnsupportedSqlError(
                    f"'{column.name}' is a column BigQuery named itself. Give the "
                    "expression an alias and use that."
                )
        # At person level a reserved name must be the column itself, also by position in
        # a set operation: `0 AS age UNION ALL SELECT IF(...)` would relabel anything.
        for select, name, projection in named_projections(self.tree):
            source = projection.unalias()
            same = isinstance(source, exp.Column) and source.name.lower() == name
            if name in RESERVED_OUTPUT_NAMES and not same and self.levels.is_person_level(select):
                raise UnsupportedSqlError(
                    f"'{name}' is the name of a customer column. Give the computed "
                    "column a different alias."
                )

    def check_outputs(self) -> None:
        for select in outer_selects(self.tree):
            for projection in select.expressions:
                if references(projection, self.key_names, KEY_COUNTERS):
                    raise CustomerLevelDataError(CUSTOMER_LEVEL_HINT)
            if self.touched and self.levels.is_person_level(select):
                raise CustomerLevelDataError(CUSTOMER_LEVEL_HINT)

    def check_aggregate_arguments(self) -> None:
        for aggregate in self.tree.find_all(exp.AggFunc):
            measured = aggregate.this
            while isinstance(measured, TRANSPARENT):
                inner = measured.expressions if isinstance(measured, exp.Distinct) else None
                measured = inner[0] if inner and len(inner) == 1 else measured.this
            for column in aggregate.find_all(exp.Column):
                name = column.name.lower()
                if name not in self.person_names:
                    continue
                if name in PERSON_ATTRIBUTES and column is measured and is_statistic(aggregate):
                    continue
                raise CustomerLevelDataError(CONDITION_HINT)

    def check_subqueries(self) -> None:
        for select in self.tree.find_all(exp.Select):
            if self.levels.is_person_level(select) and not is_source(select):
                raise CustomerLevelDataError(SUBQUERY_HINT)

    def check_set_operations(self) -> None:
        for operation in self.tree.find_all(exp.SetOperation):
            if self.levels.is_person_level(operation):
                raise CustomerLevelDataError(SET_OPERATION_HINT)

    def check_joins(self) -> None:
        for select in self.tree.find_all(exp.Select):
            if self.levels.collapses(select):
                continue  # rule K counts every source's key there
            people = [s for s in sources(select) if self.levels.source_is_person_level(s)]
            if len(people) > 1 and not self.joined_on_key(select, people):
                raise CustomerLevelDataError(JOIN_HINT)

    def joined_on_key(self, select: exp.Select, people: list[exp.Expr]) -> bool:
        """True if key equalities (ON / WHERE, joined by AND, or USING) link all sources."""
        keys: dict[str, set[str]] = {}
        for source in people:
            name = source_key(source, self.key_names, self.ctes)
            if name is None:
                return False
            columns = {name.lower()}
            if isinstance(source, exp.Table) and source.name.lower() in ORDER_TABLES:
                columns.add("order_id")
            keys[source.alias_or_name.lower()] = columns
        groups = {alias: {alias} for alias in keys}

        def link(left: str, right: str) -> None:
            merged = groups[left] | groups[right]
            for alias in merged:
                groups[alias] = merged

        conditions = [select.args.get("where"), *(j.args.get("on") for j in joins_of(select))]
        for condition in conditions:
            for left, right in key_equalities(condition):
                left_source, right_source = left.table.lower(), right.table.lower()
                if left.name.lower() in keys.get(
                    left_source, ()
                ) and right.name.lower() in keys.get(right_source, ()):
                    link(left_source, right_source)
        for join in joins_of(select):
            alias = join.this.alias_or_name.lower()
            for column in join.args.get("using") or []:
                for other, columns in keys.items():
                    if alias in keys and column.name.lower() in columns & keys[alias]:
                        link(alias, other)
        return len(next(iter(groups.values()))) == len(keys)

    def apply_thresholds(self) -> int:
        """Add the group-size condition (rule K). Returns how many SELECTs it changed."""
        if not self.touched:
            return 0
        changed = 0
        for select in list(self.tree.find_all(exp.Select)):
            reads_people = any(
                self.levels.source_is_person_level(source) for source in sources(select)
            )
            if not reads_people or not self.levels.collapses(select):
                continue
            keys = keys_in_reach(select, self.key_names, self.ctes, self.levels)
            if not keys:
                raise CustomerLevelDataError(missing_key_hint(self.min_group_size))
            conditions: list[exp.Expr] = [
                exp.GTE(
                    this=exp.Count(this=exp.Distinct(expressions=[key])),
                    expression=exp.Literal.number(self.min_group_size),
                )
                for key in keys
            ]
            having = select.args.get("having")
            if having is not None:
                conditions.insert(0, exp.paren(having.this))
            select.set("having", exp.Having(this=exp.and_(*conditions)))
            changed += 1
        return changed


def is_statistic(aggregate: exp.Expr) -> bool:
    """One number about the group: a plain statistic, or one quantile picked out of
    APPROX_QUANTILES (a median). The whole array of quantiles would be the values."""
    if isinstance(aggregate, exp.ApproxQuantiles):
        subscript = aggregate.parent
        return isinstance(subscript, exp.Bracket) and subscript.this is aggregate
    return isinstance(aggregate, MEASURES)


def missing_key_hint(min_group_size: int) -> str:
    return (
        "A query that groups or filters by customer attributes must read customer_key in "
        "every SELECT that aggregates customer or order rows (join customers, or keep "
        f"customer_key in each CTE it reads), so groups of fewer than {min_group_size} "
        "customers can be left out."
    )


def joins_of(select: exp.Select) -> list[exp.Join]:
    return list(select.args.get("joins") or [])


def key_equalities(condition: exp.Expr | None) -> list[tuple[exp.Column, exp.Column]]:
    """`a.x = b.y` terms that must hold for a row to pass: reached through AND only."""
    if condition is None:
        return []
    node = condition.this if isinstance(condition, exp.Where | exp.Paren) else condition
    if isinstance(node, exp.And):
        return key_equalities(node.this) + key_equalities(node.expression)
    if isinstance(node, exp.Paren):
        return key_equalities(node)
    left, right = (node.this, node.expression) if isinstance(node, exp.EQ) else (None, None)
    if (
        isinstance(left, exp.Column)
        and isinstance(right, exp.Column)
        and left.table
        and right.table
    ):
        return [(left, right)]
    return []


def is_source(select: exp.Select) -> bool:
    """True if this SELECT is the query itself or a source of another one: a CTE, or a
    subquery in FROM / JOIN (also as a branch of a set operation there)."""
    child: exp.Expr = select
    parent = select.parent
    while parent is not None:
        if isinstance(parent, exp.CTE | exp.From):
            return True
        if isinstance(parent, exp.Join):
            return parent.this is child
        if isinstance(parent, exp.Select):
            return False
        child, parent = parent, parent.parent
    return True

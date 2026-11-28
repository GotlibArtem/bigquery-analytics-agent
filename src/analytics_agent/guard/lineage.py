"""Follow customer data through a query: which names still are the customer key, which
SELECTs still have one row per person, and where a group-size rule can be attached.

Used by the SQL guard for the rules about individual customers (sql_guard.py).
"""

from sqlglot import exp

from analytics_agent.guard.exceptions import UnsupportedSqlError

KEY_COUNTERS: tuple[type[exp.Expr], ...] = (exp.Count, exp.ApproxDistinct)
PER_PERSON_GROUP_KEYS = frozenset({"order_id"})  # an order belongs to one customer
PERSON_TABLES = frozenset({"customers", "orders", "order_items"})
PERSON_ATTRIBUTES = ("age", "gender", "state", "country", "traffic_source", "signup_month")


def keys_in_reach(
    select: exp.Select, key_names: set[str], ctes: dict[str, exp.Expr], levels: "PersonLevels"
) -> list[exp.Column]:
    """The customer key of every source of this SELECT that has one.

    Empty if a per-person source hides its key: the size of a group cannot be known then.
    HAVING resolves output aliases before table names, so a source whose name is also an
    output alias (`COUNT(...) AS customers FROM customers`) cannot be used qualified.
    """
    own = sources(select)
    outputs = {projection.alias.lower() for projection in select.expressions if projection.alias}
    keys: list[exp.Column] = []
    for source in own:
        column = source_key(source, key_names, ctes)
        alias = source.alias_or_name
        if column is not None and column.lower() not in outputs:
            if alias and alias.lower() not in outputs:
                keys.append(exp.column(column, table=alias))
                continue
            if len(own) == 1:  # the bare name is unambiguous with a single source
                keys.append(exp.column(column))
                continue
        if levels.source_is_person_level(source):
            return []
    return keys


def source_key(source: exp.Expr, key_names: set[str], ctes: dict[str, exp.Expr]) -> str | None:
    if isinstance(source, exp.Table):
        name = source.name.lower()
        if name in ctes:
            return key_output(ctes[name], key_names)
        return "customer_key" if name in PERSON_TABLES else None
    if isinstance(source, exp.Subquery):
        return key_output(source.this, key_names)
    return None


def key_output(query: exp.Expr, key_names: set[str]) -> str | None:
    """The output column of a query that still is the customer key, if it has one."""
    if not isinstance(query, exp.Query):
        return None
    return next((name for name in query.named_selects if name.lower() in key_names), None)


def outer_selects(tree: exp.Expr) -> list[exp.Select]:
    """The SELECTs that produce the result rows. Unknown shapes fail closed."""
    if isinstance(tree, exp.Select):
        return [tree]
    if isinstance(tree, exp.SetOperation):
        return outer_selects(tree.this) + outer_selects(tree.expression)
    if isinstance(tree, exp.Subquery):
        return outer_selects(tree.this)
    raise UnsupportedSqlError("Unsupported query shape. Write a plain SELECT.")


def named_projections(tree: exp.Expr) -> list[tuple[exp.Select, str, exp.Expr]]:
    """Every projection with the name its value is known by downstream.

    In a set operation the columns of all branches take the names of the first one, so
    each later branch is also listed under those names, by position.
    """
    pairs = [
        (select, projection.alias_or_name.lower(), projection)
        for select in tree.find_all(exp.Select)
        for projection in select.expressions
    ]
    for operation in tree.find_all(exp.SetOperation):
        first, *rest = outer_selects(operation)
        names = [projection.alias_or_name.lower() for projection in first.expressions]
        for branch in rest:
            pairs.extend(
                (branch, name, projection)
                for name, projection in zip(names, branch.expressions, strict=False)
            )
    return pairs


def derived_names(tree: exp.Expr, seeds: set[str]) -> set[str]:
    """Output names computed from the key columns, to a fixpoint across all SELECTs.

    Any expression over the key, except a distinct count, is still a key.
    """
    names = set(seeds)
    pairs = named_projections(tree)
    changed = True
    while changed:
        changed = False
        for _, name, projection in pairs:
            if name and name not in names and references(projection, names, KEY_COUNTERS):
                names.add(name)
                changed = True
    return names


def group_columns(select: exp.Select) -> set[str]:
    """Column names in GROUP BY, with ordinals (GROUP BY 1) resolved to the projection."""
    group = select.args.get("group")
    if not group:
        return set()
    names: set[str] = set()
    for item in group.expressions:
        if isinstance(item, exp.Literal) and item.is_int:
            index = int(item.this) - 1
            if 0 <= index < len(select.expressions):
                item = select.expressions[index]
        names |= {column.name.lower() for column in item.find_all(exp.Column)}
    return names


class PersonLevels:
    """Which SELECTs still have one row per customer (or per order, or finer)."""

    def __init__(self, tree: exp.Expr, key_names: set[str]) -> None:
        self.tree = tree
        self.per_person_keys = key_names | PER_PERSON_GROUP_KEYS
        self.ctes = {cte.alias.lower(): cte.this for cte in tree.find_all(exp.CTE)}
        self.cache: dict[int, bool] = {}

    def collapses(self, select: exp.Select) -> bool:
        """Aggregated, and not merely grouped per customer or per order."""
        return is_aggregated(select) and not (group_columns(select) & self.per_person_keys)

    def is_person_level(self, node: exp.Expr | None) -> bool:
        if isinstance(node, exp.Subquery):
            return self.is_person_level(node.this)
        if isinstance(node, exp.SetOperation):
            return self.is_person_level(node.this) or self.is_person_level(node.expression)
        if not isinstance(node, exp.Select):
            return False
        if id(node) not in self.cache:
            self.cache[id(node)] = False  # recursive CTEs: assume not, then compute
            self.cache[id(node)] = not self.collapses(node) and (
                any(self.source_is_person_level(source) for source in sources(node))
                or any(
                    self.is_person_level(nested)
                    for projection in node.expressions
                    for nested in projection.find_all(exp.Select)
                )
            )
        return self.cache[id(node)]

    def source_is_person_level(self, source: exp.Expr) -> bool:
        if isinstance(source, exp.Table):
            name = source.name.lower()
            if name in self.ctes:
                return self.is_person_level(self.ctes[name])
            return name in PERSON_TABLES
        return self.is_person_level(source)

    def person_names(self) -> set[str]:
        """Person attributes and the output names derived from them at person level."""
        names = set(PERSON_ATTRIBUTES)
        pairs = [
            (name, projection)
            for select, name, projection in named_projections(self.tree)
            if self.is_person_level(select)
        ]
        changed = True
        while changed:
            changed = False
            for name, projection in pairs:
                if name and name not in names and references(projection, names, ()):
                    names.add(name)
                    changed = True
        return names


def sources(select: exp.Select) -> list[exp.Expr]:
    """Tables and subqueries in this SELECT's own FROM and JOINs."""
    found: list[exp.Expr] = []
    from_clause = select.args.get("from_") or select.args.get("from")
    if from_clause is not None:
        found.append(from_clause.this)
    found.extend(join.this for join in select.args.get("joins") or [])
    return found


def references(expr: exp.Expr, names: set[str], allowed: tuple[type[exp.Expr], ...]) -> bool:
    """True if expr uses one of names outside an `allowed` wrapper (e.g. COUNT)."""
    for column in expr.find_all(exp.Column):
        if column.name.lower() in names and not wrapped_by(column, expr, allowed):
            return True
    return False


def wrapped_by(node: exp.Expr, root: exp.Expr, wrappers: tuple[type[exp.Expr], ...]) -> bool:
    current = node.parent
    while current is not None:
        if isinstance(current, wrappers):
            return True
        if current is root:
            return False
        current = current.parent
    return False


def is_aggregated(select: exp.Select) -> bool:
    """GROUP BY, or an aggregate that collapses rows (window functions do not)."""
    if select.args.get("group"):
        return True
    return any(
        not wrapped_by(agg, projection, (exp.Window,))
        for projection in select.expressions
        for agg in projection.find_all(exp.AggFunc)
    )

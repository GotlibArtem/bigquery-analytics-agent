"""Validate agent SQL (read-only, allowed tables/columns) and rewrite into brand-scoped CTEs.

The LLM writes SQL against the logical schema; this module decides what actually runs.
The security boundary is the table allow-list (resolved with BigQuery's CTE scoping rules),
the function allow-list and the scoped CTEs: whatever the agent writes, it can only read
rows and columns the CTEs expose for the caller's brands.
"""

from collections.abc import Callable
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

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
from analytics_agent.guard.logical_schema import FORBIDDEN_COLUMNS, LOGICAL_TABLES
from analytics_agent.guard.scope_rewrite import (
    CTE_NAME_PATTERN,
    RESERVED_NAMES,
    build_scoped_ctes_sql,
)
from analytics_agent.service import BaseService

DIALECT = "bigquery"
ALLOWED_TABLES_HINT = f"Allowed tables: {', '.join(LOGICAL_TABLES)}."
WRITE_NODES: tuple[type[exp.Expr], ...] = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Create,
    exp.Drop,
    exp.Alter,
    exp.Command,
)
# Built-ins that reveal the caller's identity or reach models / keys / external systems.
FORBIDDEN_FUNCTIONS: tuple[type[exp.Expr], ...] = (exp.SessionUser, exp.CurrentUser)
FORBIDDEN_FUNCTION_PREFIXES = ("AI", "ML")
KEY_COUNTERS: tuple[type[exp.Expr], ...] = (exp.Count, exp.ApproxDistinct)
PERSON_ATTRIBUTES = ("age", "gender", "state", "country", "traffic_source", "signup_month")
CUSTOMER_LEVEL_HINT = (
    "Results may not list individual customers (re-identification risk). Aggregate them, "
    "e.g. COUNT(DISTINCT customer_key), or return only the measures of a ranking."
)


@dataclass(frozen=True)
class GuardedQuery:
    sql: str  # rewritten SQL; references @salt and, for restricted scopes, @brands
    brands: tuple[str, ...] | None  # value for @brands; None = unrestricted (no filter)
    tables: frozenset[str]  # logical tables the agent query reads
    row_limit: int  # rows to show; the SQL fetches one extra to detect truncation


@dataclass(frozen=True)
class AgentCtes:
    names: tuple[str, ...]  # lower-cased, in definition order
    recursive: bool


@dataclass
class GuardSql(BaseService[GuardedQuery]):
    sql: str
    scope: AccessScope
    source_dataset: str
    max_rows: int

    def get_validators(self) -> list[Callable[[], None]]:
        return [self.validate_max_rows]

    def validate_max_rows(self) -> None:
        if self.max_rows < 1:
            raise ValueError("max_rows must be positive")

    def act(self) -> GuardedQuery:
        tree = self.parse()
        self.check_read_only(tree)
        self.check_no_parameters(tree)
        agent_ctes = self.check_ctes(tree)
        tables = self.check_tables(tree, agent_ctes)
        self.check_functions(tree)
        self.check_columns(tree)
        self.check_no_star(tree)
        self.check_brand_scope(tree)
        self.check_customer_level(tree)
        self.apply_row_limit(tree)
        self.graft_scoped_ctes(tree)

        brands = None if self.scope.brands is None else tuple(sorted(self.scope.brands))
        return GuardedQuery(
            sql=tree.sql(dialect=DIALECT, comments=False),
            brands=brands,
            tables=frozenset(tables),
            row_limit=self.max_rows,
        )

    # --- Parsing -----------------------------------------------------------------------

    def parse(self) -> exp.Expr:
        try:
            statements = [s for s in sqlglot.parse(self.sql, read=DIALECT) if s is not None]
        except (ParseError, TokenError) as exc:
            raise SqlSyntaxError(f"SQL could not be parsed: {first_line(exc)}") from exc
        if not statements:
            raise SqlSyntaxError("Empty query. Write a single SELECT statement.")
        if len(statements) > 1:
            raise NotReadOnlyError("Only one statement is allowed. Write a single SELECT.")
        return statements[0]

    # --- Checks ------------------------------------------------------------------------

    def check_read_only(self, tree: exp.Expr) -> None:
        if not isinstance(tree, exp.Query) or tree.find(*WRITE_NODES):
            raise NotReadOnlyError("Read-only access: only a single SELECT statement is allowed.")

    def check_no_parameters(self, tree: exp.Expr) -> None:
        if tree.find(exp.Parameter, exp.Placeholder, exp.SessionParameter):
            raise ForbiddenParameterError(
                "Query parameters and system variables (@name, @@name, ?) are not allowed. "
                "Use literal values."
            )

    def check_ctes(self, tree: exp.Expr) -> AgentCtes:
        """Allow WITH only at the top level, with plain, non-reserved names.

        Nested WITH would need full scope resolution to check safely; agents rarely need it.
        """
        top = tree.args.get(with_key(tree))
        if any(node is not top for node in tree.find_all(exp.With)):
            raise UnsupportedSqlError(
                "WITH is only allowed at the top level of the query. "
                "Move nested CTEs to the top-level WITH."
            )
        if top is None:
            return AgentCtes(names=(), recursive=False)

        names: list[str] = []
        for cte in top.expressions:
            name = cte.alias
            if not CTE_NAME_PATTERN.match(name):
                raise ReservedNameError(
                    f"CTE name '{name}' is not allowed. Use letters, digits and underscores."
                )
            if name.lower() in RESERVED_NAMES:
                raise ReservedNameError(
                    f"CTE name '{name}' is reserved. Choose a different name for your CTE."
                )
            names.append(name.lower())
        return AgentCtes(names=tuple(names), recursive=bool(top.args.get("recursive")))

    def check_tables(self, tree: exp.Expr, agent_ctes: AgentCtes) -> set[str]:
        """Resolve every table reference the way BigQuery does.

        A CTE is visible to the main query and to CTEs defined after it (and to itself only
        under WITH RECURSIVE). Anything else must be one of the logical tables.
        """
        used: set[str] = set()
        for table in tree.find_all(exp.Table):
            if not isinstance(table.this, exp.Identifier):
                raise UnknownTableError(f"Table functions are not allowed. {ALLOWED_TABLES_HINT}")
            if table.args.get("db") or table.args.get("catalog") or "." in table.name:
                raise UnknownTableError(
                    f"Use logical table names without dataset or project prefixes. "
                    f"{ALLOWED_TABLES_HINT}"
                )
            name = table.name.lower()
            if name in visible_ctes(table, agent_ctes):
                continue
            if name not in LOGICAL_TABLES:
                raise UnknownTableError(f"Unknown table '{table.name}'. {ALLOWED_TABLES_HINT}")
            table.set("this", exp.to_identifier(name))
            used.add(name)
        return used

    def check_functions(self, tree: exp.Expr) -> None:
        """Only built-in functions sqlglot recognises; no UDFs, remote or model functions."""
        for func in tree.find_all(exp.Func):
            parent = func.parent
            qualified = isinstance(parent, exp.Dot) and parent.expression is func
            if (
                isinstance(func, exp.Anonymous)
                or qualified
                or isinstance(func, FORBIDDEN_FUNCTIONS)
                or type(func).__name__.startswith(FORBIDDEN_FUNCTION_PREFIXES)
            ):
                raise ForbiddenFunctionError(
                    f"Function '{func.sql(dialect=DIALECT).split('(')[0]}' is not allowed. "
                    "Use standard BigQuery SQL functions only."
                )

    def check_columns(self, tree: exp.Expr) -> None:
        """Fast, explainable refusal for known PII names.

        Not a security boundary (the scoped CTEs never expose these columns); it gives the
        agent and the user a clear reason instead of a BigQuery "unrecognized name" error.
        """
        for column in tree.find_all(exp.Column):
            hint = FORBIDDEN_COLUMNS.get(column.name.lower())
            if hint:
                raise ForbiddenColumnError(f"Column '{column.name}' is not available: {hint}.")

    def check_no_star(self, tree: exp.Expr) -> None:
        for star in tree.find_all(exp.Star):
            if not isinstance(star.parent, exp.Count):
                raise SelectStarError(
                    "SELECT * is not allowed. List the columns you need explicitly."
                )

    def check_brand_scope(self, tree: exp.Expr) -> None:
        """Explicit refusal for filters on brands outside the scope.

        Not a security boundary (the scoped CTEs return no such rows anyway); it turns a
        misleading empty result, and the probing queries it triggers, into a clear answer.
        """
        if self.scope.brands is None:
            return
        allowed = {brand.casefold() for brand in self.scope.brands}
        outside = sorted({v for v in brand_literals(tree) if v.casefold() not in allowed})
        if outside:
            raise OutOfScopeBrandError(
                f"Brand '{outside[0]}' is outside this user's access scope. "
                f"Available brands: {', '.join(sorted(self.scope.brands))}."
            )

    def check_customer_level(self, tree: exp.Expr) -> None:
        """The result may not identify or describe individual customers.

        Lineage is followed through CTEs and subqueries by output name (conservatively:
        a name derived from customer data anywhere counts everywhere):
        - customer key: anything computed from customer_key, except COUNT / COUNT(DISTINCT)
          / APPROX_COUNT_DISTINCT, may not be returned or grouped on in the outer SELECT
          (this also blocks ARRAY_AGG, STRING_AGG, MIN/MAX, ANY_VALUE and aliases);
        - person attributes (age, gender, state, ...) from a non-aggregated level must be
          aggregated in the outer SELECT: no one-row-per-person results.
        Group sizes are not checked here: production applies BigQuery's aggregation
        threshold policy (k distinct customers per group) at the engine.
        """
        selects = outer_selects(tree)
        key_names = derived_names(tree, {"customer_key"}, key_lineage=True)
        person_names = derived_names(tree, set(PERSON_ATTRIBUTES), key_lineage=False)
        for select in selects:
            group = select.args.get("group")
            grouped_on = {c.name.lower() for c in group.find_all(exp.Column)} if group else set()
            if grouped_on & key_names:
                raise CustomerLevelDataError(CUSTOMER_LEVEL_HINT)
            for projection in select.expressions:
                if references(projection, key_names, KEY_COUNTERS):
                    raise CustomerLevelDataError(CUSTOMER_LEVEL_HINT)
                if not is_aggregated(select) and references(
                    projection, person_names, (exp.AggFunc,)
                ):
                    raise CustomerLevelDataError(CUSTOMER_LEVEL_HINT)

    # --- Rewrite -----------------------------------------------------------------------

    def apply_row_limit(self, tree: exp.Expr) -> None:
        cap = self.max_rows + 1
        limit = tree.args.get("limit")
        current = limit.expression if isinstance(limit, exp.Limit) else None
        if isinstance(current, exp.Literal) and current.is_int and int(current.this) <= cap:
            return
        tree.set("limit", exp.Limit(expression=exp.Literal.number(cap)))

    def graft_scoped_ctes(self, tree: exp.Expr) -> None:
        scoped_sql = build_scoped_ctes_sql(
            self.source_dataset, restricted=not self.scope.is_unrestricted
        )
        scoped = sqlglot.parse_one(scoped_sql, read=DIALECT)
        key = with_key(tree)
        scoped_with: exp.With = scoped.args[key]
        agent_with: exp.With | None = tree.args.get(key)

        ctes = list(scoped_with.expressions)
        recursive = False
        if agent_with is not None:
            ctes.extend(agent_with.expressions)
            recursive = bool(agent_with.args.get("recursive"))
        tree.set(key, exp.With(expressions=ctes, recursive=recursive))


def brand_literals(tree: exp.Expr) -> set[str]:
    """String literals compared with a brand column: =, IN, also under LOWER/UPPER."""
    values: set[str] = set()
    for node in tree.find_all(exp.EQ):
        for side, other in ((node.this, node.expression), (node.expression, node.this)):
            if is_brand_column(side) and isinstance(other, exp.Literal) and other.is_string:
                values.add(other.this)
    for in_node in tree.find_all(exp.In):
        if is_brand_column(in_node.this):
            values.update(
                item.this
                for item in in_node.expressions
                if isinstance(item, exp.Literal) and item.is_string
            )
    return values


def is_brand_column(node: exp.Expr | None) -> bool:
    if isinstance(node, exp.Lower | exp.Upper):
        node = node.this
    return isinstance(node, exp.Column) and node.name.lower() == "brand"


def outer_selects(tree: exp.Expr) -> list[exp.Select]:
    """The SELECTs that produce the result rows. Unknown shapes fail closed."""
    if isinstance(tree, exp.Select):
        return [tree]
    if isinstance(tree, exp.SetOperation):
        return outer_selects(tree.this) + outer_selects(tree.expression)
    if isinstance(tree, exp.Subquery):
        return outer_selects(tree.this)
    raise UnsupportedSqlError("Unsupported query shape. Write a plain SELECT.")


def derived_names(tree: exp.Expr, seeds: set[str], key_lineage: bool) -> set[str]:
    """Output names computed from the seed columns, to a fixpoint across all SELECTs.

    key_lineage: any expression over the key except a distinct count stays a key.
    Otherwise (person attributes): only non-aggregated levels pass the attribute on.
    """
    names = set(seeds)
    selects = list(tree.find_all(exp.Select))
    changed = True
    while changed:
        changed = False
        for select in selects:
            if not key_lineage and is_aggregated(select):
                continue
            stop = KEY_COUNTERS if key_lineage else (exp.AggFunc,)
            for projection in select.expressions:
                name = projection.alias_or_name.lower()
                if name and name not in names and references(projection, names, stop):
                    names.add(name)
                    changed = True
    return names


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


def visible_ctes(table: exp.Table, agent_ctes: AgentCtes) -> set[str]:
    """Agent CTE names a table reference may resolve to, per BigQuery scoping."""
    enclosing = table.find_ancestor(exp.CTE)
    if enclosing is None:
        return set(agent_ctes.names)
    position = agent_ctes.names.index(enclosing.alias.lower())
    visible = set(agent_ctes.names[:position])
    if agent_ctes.recursive:
        visible.add(agent_ctes.names[position])
    return visible


def with_key(tree: exp.Expr) -> str:
    """sqlglot renamed the WITH arg from `with` to `with_`; support both."""
    return "with_" if "with_" in type(tree).arg_types else "with"


def first_line(exc: Exception) -> str:
    return str(exc).splitlines()[0] if str(exc) else type(exc).__name__

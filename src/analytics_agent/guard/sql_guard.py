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
    ForbiddenColumnError,
    ForbiddenFunctionError,
    ForbiddenParameterError,
    NotReadOnlyError,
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

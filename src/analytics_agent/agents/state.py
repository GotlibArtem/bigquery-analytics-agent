"""ADK session-state keys and the per-call tool environment.

State scopes (ADK prefixes):
  (none)  session: survives the conversation, e.g. executed queries for save_report
  user:   all sessions of the user: metric overrides (the client wants them to stick)
  temp:   one invocation only: definitions used in the current turn
Lists that several tool calls append to are stored as one key per call (see below).
Identity is never stored in model-writable state: it is the invocation's user_id.
"""

import datetime as dt
import math
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

from google.adk.agents.invocation_context import InvocationContext
from google.adk.tools.tool_context import ToolContext

from analytics_agent.access.scope import AccessScope
from analytics_agent.agents.deps import AgentDeps

# One state key per query / per analyst call. Parallel tool calls each write their own
# state delta, and ADK merges deltas key by key, so a shared list would lose entries.
MAX_TABLE_ROWS = 15  # rows of a result attached to the analyst's answer
QUERY_PREFIX = "query:"
REPORTED_AT = "queries_reported_at"
METRIC_OVERRIDES = "user:metric_overrides"
DEFINITIONS_PREFIX = "temp:definitions_used:"
DELETION_PENDING_PREFIX = "temp:deletion_pending:"  # + root invocation id (one user turn)

MAX_NUMBERS_PER_COLUMN = 200


class StateLike(Protocol):
    """What tools need from state: ADK's State in production, a dict in tests."""

    def get(self, key: str, default: Any = None) -> Any: ...
    def __getitem__(self, key: str) -> Any: ...
    def __setitem__(self, key: str, value: Any) -> None: ...


def root_invocation_id(ctx: InvocationContext) -> str:
    """The user turn an invocation belongs to; AgentTool runs record their parent."""
    parent: str | None = getattr(ctx, "_parent_invocation_id", None)
    return parent or ctx.invocation_id


@dataclass
class ToolEnv:
    deps: AgentDeps
    user_id: str
    session_id: str
    invocation_id: str  # root invocation = one user turn
    state: StateLike
    call_id: str | None = None
    run_id: str = ""  # the agent run the tool was called in (the analyst's nested run)

    @classmethod
    def from_tool_context(cls, deps: AgentDeps, tool_context: ToolContext) -> "ToolEnv":
        return cls(
            deps=deps,
            user_id=tool_context.user_id,
            session_id=tool_context.session.id,
            # ADK keeps the invocation context private; it is the only way to learn
            # which user turn a nested AgentTool run belongs to.
            invocation_id=root_invocation_id(tool_context._invocation_context),
            state=tool_context.state,
            call_id=tool_context.function_call_id,
            run_id=tool_context._invocation_context.invocation_id,
        )

    @property
    def scope(self) -> AccessScope:
        return self.deps.access.scope_for(self.user_id)

    @property
    def metric_overrides(self) -> dict[str, str]:
        return dict(self.state.get(METRIC_OVERRIDES) or {})


def state_items(state: StateLike) -> dict[str, Any]:
    """All visible state as a dict (ADK State exposes to_dict(); tests pass a dict)."""
    to_dict = getattr(state, "to_dict", None)
    return dict(to_dict()) if callable(to_dict) else dict(state)  # type: ignore[call-overload]


def record_query(
    state: StateLike,
    invocation_id: str,
    call_id: str | None,
    sql: str,
    purpose: str,
    columns: tuple[str, ...],
    rows: tuple[dict[str, Any], ...],
    run_id: str = "",
    totals: str = "",
    min_group_size: int = 0,
) -> None:
    state[f"{QUERY_PREFIX}{call_id or uuid.uuid4().hex}"] = {
        "invocation_id": invocation_id,
        "run_id": run_id,
        "table": markdown_table(columns, rows),
        "totals": totals,
        "min_group_size": min_group_size,
        "sql": sql,
        "purpose": purpose,
        "row_count": len(rows),
        "numbers": numeric_columns(columns, rows),
        "at": dt.datetime.now(dt.UTC).isoformat(timespec="microseconds"),
    }


def markdown_table(columns: tuple[str, ...], rows: tuple[dict[str, Any], ...]) -> str:
    """The first rows of a result as a Markdown table, values as BigQuery returned them."""
    if not rows:
        return ""
    lines = ["| " + " | ".join(columns) + " |", "|" + " --- |" * len(columns)]
    for row in rows[:MAX_TABLE_ROWS]:
        lines.append("| " + " | ".join(cell_text(row.get(column)) for column in columns) + " |")
    if len(rows) > MAX_TABLE_ROWS:
        lines.append(f"(first {MAX_TABLE_ROWS} of {len(rows)} rows)")
    return "\n".join(lines)


def cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float):
        return f"{value:.2f}" if abs(value) >= 0.01 or value == 0 else f"{value:.4g}"
    return str(value).replace("|", "/").replace("\n", " ")


def run_queries(state: StateLike, run_id: str) -> list[dict[str, Any]]:
    """Successful queries of one analyst run, oldest first."""
    return [query for query in all_queries(state) if query.get("run_id") == run_id]


def numeric_columns(
    columns: tuple[str, ...], rows: tuple[dict[str, Any], ...]
) -> dict[str, list[float]]:
    result: dict[str, list[float]] = {}
    for column in columns:
        values = [
            float(row[column])
            for row in rows
            if isinstance(row.get(column), int | float)
            and not isinstance(row.get(column), bool)
            and math.isfinite(float(row[column]))
        ]
        if values:
            result[column] = values[:MAX_NUMBERS_PER_COLUMN]
    return result


def all_queries(state: StateLike) -> list[dict[str, Any]]:
    """Queries run in this session, oldest first."""
    entries = [
        value
        for key, value in state_items(state).items()
        if key.startswith(QUERY_PREFIX) and isinstance(value, dict)
    ]
    return sorted(entries, key=lambda entry: entry["at"])


def queries_since_report(state: StateLike) -> list[dict[str, Any]]:
    reported_at = state.get(REPORTED_AT) or ""
    return [query for query in all_queries(state) if query["at"] > reported_at]


def turn_queries(state: StateLike, invocation_id: str) -> list[dict[str, Any]]:
    return [q for q in all_queries(state) if q["invocation_id"] == invocation_id]


def record_definitions(state: StateLike, call_id: str | None, metrics: list[str]) -> None:
    state[f"{DEFINITIONS_PREFIX}{call_id or uuid.uuid4().hex}"] = metrics


def definitions_used(state: StateLike) -> list[str]:
    """Metric names the analyst applied in this turn, across all its calls."""
    used: list[str] = []
    for key, value in sorted(state_items(state).items()):
        if key.startswith(DEFINITIONS_PREFIX) and isinstance(value, list):
            used.extend(str(metric) for metric in value)
    return used

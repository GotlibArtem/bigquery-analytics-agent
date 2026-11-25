"""ADK session-state keys and the per-call tool environment.

State scopes (ADK prefixes):
  (none)  session: survives the conversation, e.g. executed queries for save_report
  user:   all sessions of the user: metric overrides (the client wants them to stick)
  temp:   one invocation only: definitions used in the current turn
Identity is never stored in model-writable state: it is the invocation's user_id.
"""

import datetime as dt
import math
from dataclasses import dataclass
from typing import Any, Protocol

from google.adk.agents.invocation_context import InvocationContext
from google.adk.tools.tool_context import ToolContext

from analytics_agent.access.scope import AccessScope
from analytics_agent.agents.deps import AgentDeps

QUERIES = "queries"
QUERY_SEQ = "query_seq"
REPORTED_UPTO = "queries_reported_upto"
METRIC_OVERRIDES = "user:metric_overrides"
DEFINITIONS_USED = "temp:definitions_used"

MAX_QUERIES_KEPT = 30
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

    @classmethod
    def from_tool_context(cls, deps: AgentDeps, tool_context: ToolContext) -> "ToolEnv":
        ctx = tool_context._invocation_context  # ADK keeps the invocation private
        return cls(
            deps=deps,
            user_id=tool_context.user_id,
            session_id=ctx.session.id,
            invocation_id=root_invocation_id(ctx),
            state=tool_context.state,
            call_id=tool_context.function_call_id,
        )

    @property
    def scope(self) -> AccessScope:
        return self.deps.access.scope_for(self.user_id)

    @property
    def metric_overrides(self) -> dict[str, str]:
        return dict(self.state.get(METRIC_OVERRIDES) or {})


def record_query(
    state: StateLike,
    invocation_id: str,
    sql: str,
    purpose: str,
    columns: tuple[str, ...],
    rows: tuple[dict[str, Any], ...],
) -> None:
    """Append to state with a new list (in-place edits would not reach the parent session)."""
    seq = int(state.get(QUERY_SEQ) or 0) + 1
    entry = {
        "seq": seq,
        "invocation_id": invocation_id,
        "sql": sql,
        "purpose": purpose,
        "row_count": len(rows),
        "numbers": numeric_columns(columns, rows),
        "at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
    }
    state[QUERY_SEQ] = seq
    state[QUERIES] = [*(state.get(QUERIES) or []), entry][-MAX_QUERIES_KEPT:]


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


def queries_since_report(state: StateLike) -> list[dict[str, Any]]:
    upto = int(state.get(REPORTED_UPTO) or 0)
    return [q for q in state.get(QUERIES) or [] if q["seq"] > upto]


def turn_queries(state: StateLike, invocation_id: str) -> list[dict[str, Any]]:
    return [q for q in state.get(QUERIES) or [] if q["invocation_id"] == invocation_id]

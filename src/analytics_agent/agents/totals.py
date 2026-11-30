"""Totals of a query result, computed in code.

A combined figure across rows (total revenue of two brands, and how much it grew) is the
number a model most often works out itself, and gets wrong. The analyst gets these
totals with every result, and the orchestrator gets them as lines under the table, so
neither has anything left to add up.
"""

import re
from itertools import combinations
from typing import Any

from analytics_agent.agents.grounding import same_measure
from analytics_agent.agents.state import numeric_columns

PREVIOUS_SUFFIXES = ("_prev", "_previous", "_before")
MAX_TOTAL_CHANGES = 6
# Columns whose total means nothing (a sum of rates) or is itself a change.
NOT_ADDITIVE = re.compile(r"change|diff|growth|pct|percent|rate|share|ratio|avg|average|aov")
# Distinct counts of people: a customer of two brands would be counted twice.
PEOPLE_COUNT = re.compile(r"customer|buyer|user|shopper")
ROW_LIMIT = re.compile(r"\blimit\s+(\d+)\s*;?\s*$", re.IGNORECASE)
TOTALS_HEADING = (
    "Totals over the {rows} rows of this result, computed by the system. Use them for "
    "any combined figure; never add rows up or work out a combined change yourself:"
)


def column_sums(columns: tuple[str, ...], rows: tuple[dict[str, Any], ...]) -> dict[str, float]:
    return {
        column: round(sum(values), 2)
        for column, values in numeric_columns(columns, rows).items()
        if len(values) > 1
    }


def total_changes(
    columns: tuple[str, ...], rows: tuple[dict[str, Any], ...]
) -> dict[str, dict[str, float]]:
    """Change between the totals of two columns of the same measure (revenue_prev and
    revenue), computed in code: the combined growth across rows is the figure the model
    most often works out itself, and gets wrong."""
    sums = {
        name: total
        for name, total in column_sums(columns, rows).items()
        if not NOT_ADDITIVE.search(name.lower())
    }
    changes: dict[str, dict[str, float]] = {}
    for earlier, later in combinations(sums, 2):
        if not same_measure(earlier, later) or not sums[earlier]:
            continue
        if later.endswith(PREVIOUS_SUFFIXES):  # "revenue, revenue_prev": listed newest first
            earlier, later = later, earlier
        change = sums[later] - sums[earlier]
        changes[f"{earlier} -> {later}"] = {
            "change": round(change, 2),
            "change_pct": round(change / sums[earlier] * 100, 2),
        }
        if len(changes) == MAX_TOTAL_CHANGES:
            break
    return changes


def totals_note(columns: tuple[str, ...], rows: tuple[dict[str, Any], ...], sql: str) -> str:
    """The totals as text for the reader of the table, or "" when a total would mislead:
    one row, a result that LIMIT may have cut (a top 15 is not the whole), or only
    columns that cannot be added (rates, changes, counts of customers)."""
    limit = ROW_LIMIT.search(sql.strip())
    if len(rows) < 2 or (limit and len(rows) >= int(limit.group(1))):
        return ""
    sums = {name: total for name, total in column_sums(columns, rows).items() if is_additive(name)}
    if not sums:
        return ""
    lines = [TOTALS_HEADING.format(rows=len(rows))]
    lines.extend(f"- {name}: {number_text(total)}" for name, total in sums.items())
    for pair, change in total_changes(columns, rows).items():
        if all(is_additive(name) for name in pair.split(" -> ")):
            lines.append(
                f"- {pair}: change {number_text(change['change'])} "
                f"({number_text(change['change_pct'])}%)"
            )
    return "\n".join(lines)


def is_additive(name: str) -> bool:
    lowered = name.lower()
    return not NOT_ADDITIVE.search(lowered) and not PEOPLE_COUNT.search(lowered)


def number_text(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:.2f}"

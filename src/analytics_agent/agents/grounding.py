"""Flag figures in an answer that cannot be traced to this turn's query results.

A figure is grounded if it equals, at the displayed precision or within 0.1%:
- a value returned by a query, or a column sum (the totals the query tool computes);
- a simple derivation: a value's share of its column sum; the difference or percentage
  change between two values of one column, or between two columns in the same row.
Ratios from SQL shown as percentages (0.036 -> 3.6) and truncated decimals are accepted.

Flags, never blocks: the answer is still shown, with the unverified figures listed, so
the user knows which numbers to double-check. Percentages are checked against derived
percentages and ratios; plain small integers (years, counts like "top 5") are not checked.
"""

import re
from collections.abc import Iterable, Mapping
from itertools import permutations
from typing import Any

FIGURE = re.compile(
    r"(?<![\w.])(?P<cur>\$)?"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d+|\d{4,}|\d+(?=\s*%))(?![\d.]\d|\d)"
    r"(?P<suf>[KkMm](?![a-zA-Z]))?(?P<pct>\s*%)?"
)
YEARS = range(1990, 2101)
RELATIVE_TOLERANCE = 0.001
MAX_VALUES_FOR_PAIRS = 60  # pairwise derivations only for small result sets


def extract_figures(text: str) -> list[tuple[str, float, float]]:
    """(as written, value, tolerance) for each checkable figure."""
    figures = []
    for match in FIGURE.finditer(text):
        raw = match.group("num")
        value = float(raw.replace(",", ""))
        has_decimals = "." in raw
        plain = not (
            match.group("cur")
            or "," in raw
            or has_decimals
            or match.group("suf")
            or match.group("pct")
        )
        if plain and int(value) in YEARS:
            continue
        decimals = len(raw.split(".")[1]) if has_decimals else 0
        scale = {"k": 1e3, "m": 1e6}.get((match.group("suf") or "").lower(), 1.0)
        # One unit of the last displayed digit: accepts rounding and truncation.
        tolerance = max(10**-decimals * scale, RELATIVE_TOLERANCE * value * scale)
        figures.append((match.group(0), value * scale, tolerance))
    return figures


def source_values(queries: Iterable[Mapping[str, Any]]) -> tuple[list[float], list[float]]:
    """(raw, derived): returned values and column sums; one-step derivations."""
    raw: list[float] = []
    derived: list[float] = []
    by_name: dict[str, list[float]] = {}
    for query in queries:
        numbers: Mapping[str, list[float]] = query.get("numbers") or {}
        for name, column in numbers.items():
            total = sum(column)
            raw.extend(column)
            raw.append(total)
            if total and len(column) > 1:
                derived.extend(value / total * 100 for value in column)
            by_name.setdefault(name, []).extend(column)
        # Row-wise: difference and change between two columns (q2_revenue vs q3_revenue).
        for left, right in permutations(numbers.values(), 2):
            if len(left) == len(right) <= MAX_VALUES_FOR_PAIRS:
                derived.extend(pair_derivations(zip(left, right, strict=True)))
    # Within a column, pooled across this turn's queries: comparing the revenue of two
    # periods fetched by two analyst calls is as legitimate as within one result.
    for column in by_name.values():
        if len(column) <= MAX_VALUES_FOR_PAIRS:
            derived.extend(pair_derivations(permutations(column, 2)))
    return [abs(v) for v in raw], [abs(v) for v in derived]


def pair_derivations(pairs: Iterable[tuple[float, float]]) -> list[float]:
    """Difference and percentage change for each (a, b)."""
    values: list[float] = []
    for a, b in pairs:
        values.append(a - b)
        if b:
            values.append((a - b) / b * 100)
    return values


def ungrounded_figures(text: str, queries: Iterable[Mapping[str, Any]]) -> list[str]:
    raw, derived = source_values(queries)
    if not raw:
        return []
    # A ratio returned by SQL (0.036) is often shown as a percentage (3.6).
    ratios = [value for value in raw if value <= 1]
    flagged: list[str] = []
    for written, value, tolerance in extract_figures(text):
        grounded = any(abs(value - source) <= tolerance + 1e-9 for source in (*raw, *derived))
        # Written with a % sign, any returned ratio may be its source (1.219 -> 121.9%).
        candidates = raw if written.rstrip().endswith("%") else ratios
        grounded = grounded or any(
            abs(value / 100 - ratio) <= tolerance / 100 + 1e-9 for ratio in candidates
        )
        if not grounded and written not in flagged:
            flagged.append(written)
    return flagged

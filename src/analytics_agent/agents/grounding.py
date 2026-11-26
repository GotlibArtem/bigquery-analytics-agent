"""Flag figures in an answer that do not appear in this turn's query results.

Flags, never blocks: derived figures (shares, differences) cannot be matched exactly.
Checked: amounts with a currency sign, thousands separators, decimals or a K/M suffix.
Matched against every returned value and column totals, at the displayed precision or
within 0.1% (so rounding a figure for an executive summary is not flagged).
Percentages and plain small integers (years, counts like "top 5") are not checked.
"""

import re
from collections.abc import Iterable, Mapping
from typing import Any

FIGURE = re.compile(
    r"(?<![\w.])(?P<cur>\$)?(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d+|\d{4,})"
    r"(?P<suf>[KkMm](?![a-zA-Z]))?(?!\s*%)"
)
YEARS = range(1990, 2101)
RELATIVE_TOLERANCE = 0.001


def extract_figures(text: str) -> list[tuple[str, float, float]]:
    """(as written, value, tolerance) for each checkable figure."""
    figures = []
    for match in FIGURE.finditer(text):
        raw = match.group("num")
        value = float(raw.replace(",", ""))
        has_decimals = "." in raw
        plain = not (match.group("cur") or "," in raw or has_decimals or match.group("suf"))
        if plain and int(value) in YEARS:
            continue
        decimals = len(raw.split(".")[1]) if has_decimals else 0
        scale = {"k": 1e3, "m": 1e6}.get((match.group("suf") or "").lower(), 1.0)
        # One unit of the last displayed digit: accepts rounding and truncation.
        tolerance = max(10**-decimals * scale, RELATIVE_TOLERANCE * value * scale)
        figures.append((match.group(0), value * scale, tolerance))
    return figures


def source_values(queries: Iterable[Mapping[str, Any]]) -> list[float]:
    values: list[float] = []
    for query in queries:
        for column_values in (query.get("numbers") or {}).values():
            values.extend(column_values)
            values.append(sum(column_values))
    return values


def ungrounded_figures(text: str, queries: Iterable[Mapping[str, Any]]) -> list[str]:
    sources = source_values(queries)
    if not sources:
        return []
    return [
        written
        for written, value, tolerance in extract_figures(text)
        # Signs are often expressed in words ("fell by 1,288.52"), so compare magnitudes.
        # A ratio from SQL (0.036) is often shown as a percentage (3.6), so try both.
        if not any(
            abs(scaled - abs(source)) <= tolerance * factor + 1e-9
            for source in sources
            for scaled, factor in ((value, 1.0), (value / 100, 0.01))
        )
    ]

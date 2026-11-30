import pytest

from analytics_agent.agents.totals import totals_note

COLUMNS = ("brand", "revenue_prev", "revenue", "revenue_change_pct", "active_customers")
ROWS = (
    {
        "brand": "Calvin Klein",
        "revenue_prev": 8348.28,
        "revenue": 9936.47,
        "revenue_change_pct": 19.02,
        "active_customers": 166,
    },
    {
        "brand": "Levi's",
        "revenue_prev": 3993.0,
        "revenue": 4384.55,
        "revenue_change_pct": 9.81,
        "active_customers": 89,
    },
)
SQL = "SELECT brand FROM by_quarter ORDER BY revenue DESC"


def test_totals_note_two_periods_side_by_side_gives_sums_and_combined_change() -> None:
    note = totals_note(COLUMNS, ROWS, SQL)

    assert "- revenue_prev: 12341.28" in note
    assert "- revenue: 14321.02" in note
    # 14,321.02 against 12,341.28: not the average of 19.02% and 9.81%.
    assert "- revenue_prev -> revenue: change 1979.74 (16.04%)" in note


def test_totals_note_rates_and_customer_counts_are_not_summed() -> None:
    note = totals_note(COLUMNS, ROWS, SQL)

    # A sum of percentages means nothing; a customer of both brands would count twice.
    assert "revenue_change_pct" not in note
    assert "active_customers" not in note


@pytest.mark.parametrize(
    ("rows", "sql"),
    [
        (ROWS[:1], SQL),
        (ROWS, SQL + " LIMIT 2"),
        (ROWS, SQL + "\nlimit 2;"),
    ],
    ids=["single-row", "cut-by-limit", "cut-by-limit-lowercase"],
)
def test_totals_note_result_that_is_not_the_whole_gives_nothing(
    rows: tuple[dict[str, object], ...], sql: str
) -> None:
    assert totals_note(COLUMNS, rows, sql) == ""


def test_totals_note_limit_not_reached_keeps_totals() -> None:
    assert "- revenue: 14321.02" in totals_note(COLUMNS, ROWS, SQL + " LIMIT 15")


def test_totals_note_only_non_additive_columns_gives_nothing() -> None:
    rows = ({"brand": "A", "return_rate_pct": 37.33}, {"brand": "B", "return_rate_pct": 33.33})

    assert totals_note(("brand", "return_rate_pct"), rows, SQL) == ""

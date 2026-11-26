import pytest

from analytics_agent.agents.grounding import extract_figures, ungrounded_figures

QUERIES = [
    {"numbers": {"revenue": [14783.78, 6212.85], "items": [235.0, 116.0]}},
]


def test_figures_matching_results_or_totals_are_grounded() -> None:
    text = "Calvin Klein made $14,783.78 and Levi's $6,212.85, $20,996.63 in total (~$21.0K)."

    assert ungrounded_figures(text, QUERIES) == []


def test_invented_figure_is_flagged() -> None:
    text = "Revenue was $14,783.78; returns cost $1,234.50."

    assert ungrounded_figures(text, QUERIES) == ["$1,234.50"]


@pytest.mark.parametrize(
    "text",
    ["In Q3 2026 revenue grew", "the top 5 customers", "version 2.x of 12 items"],
    ids=["year", "small-integer", "plain-count"],
)
def test_years_and_small_counts_are_not_checked(text: str) -> None:
    assert extract_figures(text) == []


def test_no_query_results_means_nothing_to_check() -> None:
    assert ungrounded_figures("Revenue was $99,999.99", []) == []


def test_negative_results_match_figures_written_with_words() -> None:
    queries = [{"numbers": {"change": [-1288.52, 572.2]}}]

    text = "Outerwear fell by 1,288.52 (about $1,289) while Active rose by 572.20."

    assert ungrounded_figures(text, queries) == []


def test_rounding_within_a_tenth_of_a_percent_is_not_flagged() -> None:
    queries = [{"numbers": {"revenue": [17202.43]}}]

    assert ungrounded_figures("Q3 revenue was $17,203.", queries) == []
    assert ungrounded_figures("Q3 revenue was $17,250.", queries) == ["$17,250"]


def test_ratio_from_sql_shown_as_percentage_is_grounded() -> None:
    queries = [{"numbers": {"growth": [0.0362, 0.21]}}]

    assert ungrounded_figures("Active grew 3.6 and Sweaters 21.0 points.", queries) == []


def test_truncated_decimal_is_grounded() -> None:
    queries = [{"numbers": {"growth_pct": [21.07, -6.68]}}]

    assert ungrounded_figures("Up 21.0 and down 6.6 points.", queries) == []


def test_share_difference_and_change_within_a_column_are_grounded() -> None:
    queries = [{"numbers": {"revenue": [17293.97, 5652.31]}}]
    text = (
        "Calvin Klein has a 75.37 share and Levi's 24.63; the gap is $11,641.66, "
        "so Calvin Klein is 205.96 higher in relative terms."
    )

    assert ungrounded_figures(text, queries) == []


def test_wrong_subset_sum_is_still_flagged_once() -> None:
    queries = [{"numbers": {"revenue": [4231.04, 4602.21, 8943.71, 8813.94]}}]

    flagged = ungrounded_figures("Q3 2025 was $8,841.59. Again: $8,841.59.", queries)

    assert flagged == ["$8,841.59"]


def test_percentages_are_read_whole_and_checked() -> None:
    assert [written for written, _, _ in extract_figures("13.95% and 121.86 % and 42%")] == [
        "13.95%",
        "121.86 %",
        "42%",
    ]
    queries = [{"numbers": {"revenue": [100.0, 150.0]}}]

    assert ungrounded_figures("Revenue grew 50.0% (a 40% share before).", queries) == []
    assert ungrounded_figures("Revenue grew 87.3%.", queries) == ["87.3%"]


def test_growth_ratio_above_one_shown_as_percentage_is_grounded() -> None:
    queries = [{"numbers": {"growth": [1.2186]}}]

    assert ungrounded_figures("Revenue grew 121.9%.", queries) == []
    assert ungrounded_figures("Revenue grew by 121.9 units.", queries) == ["121.9"]


def test_change_between_two_columns_of_a_row_is_grounded() -> None:
    queries = [{"numbers": {"q2_revenue": [7998.66, 3610.53], "q3_revenue": [8943.71, 8813.94]}}]

    text = "Columbia grew 11.8% and The North Face 144.1%; an invented 55.5% did not happen."

    assert ungrounded_figures(text, queries) == ["55.5%"]


def test_change_between_same_column_of_two_queries_is_grounded() -> None:
    queries = [
        {"numbers": {"revenue": [7998.66, 3610.53]}},  # Q2, from one analyst call
        {"numbers": {"revenue": [8943.71, 8813.94]}},  # Q3, from another
    ]

    assert ungrounded_figures("Columbia grew 11.8% and The North Face 144.1%.", queries) == []

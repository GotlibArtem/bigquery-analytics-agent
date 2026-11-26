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
    ["In Q3 2026 revenue grew", "Calvin Klein had 70.4% of sales", "the top 5 customers"],
    ids=["year", "percentage", "small-integer"],
)
def test_years_percentages_and_small_counts_are_not_checked(text: str) -> None:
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

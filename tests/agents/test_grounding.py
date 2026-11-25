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

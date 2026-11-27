import random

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


def test_gap_between_two_rows_is_grounded_even_when_later_queries_reuse_the_column() -> None:
    # An investigation: the first query sizes the gap, the breakdowns that follow return
    # many more "revenue" values. The pooled column is then too large to pair up.
    sizing = {"numbers": {"revenue": [27958.62, 23109.48]}}
    breakdown = {"numbers": {"revenue": [float(n) for n in range(100, 180)]}}

    flagged = ungrounded_figures(
        "California is ahead by $4,849.14 (17.3% less in Texas).", [sizing, breakdown]
    )

    assert flagged == []


def test_change_between_column_totals_and_a_two_row_sum_are_grounded() -> None:
    # Two brands, two quarters: the total's growth and a category across both brands.
    result = {"numbers": {"q2_revenue": [7998.66, 3526.57], "q3_revenue": [8926.72, 8813.94]}}

    flagged = ungrounded_figures(
        "Total revenue reached $17,740.66, up 53.93% ($6,215.43); Q2 was $11,525.23. "
        "The two Q3 figures together: $17,740.66.",
        [result],
    )

    assert flagged == []


def test_sum_of_two_rows_is_grounded_only_when_it_is_exact() -> None:
    result = {"numbers": {"revenue": [4231.04, 4602.21, 120.0]}}

    assert ungrounded_figures("Together they made $8,833.25.", [result]) == []
    assert ungrounded_figures("Together they made $8,841.59.", [result]) == ["$8,841.59"]


def test_a_figure_no_simple_derivation_explains_is_still_flagged() -> None:
    result = {"numbers": {"q2_revenue": [7998.66, 3526.57], "q3_revenue": [8926.72, 8813.94]}}

    assert ungrounded_figures("Revenue will reach $25,000.00 next quarter.", [result]) == [
        "$25,000.00"
    ]


def test_change_between_columns_of_different_measures_is_not_a_source() -> None:
    result = {"numbers": {"revenue": [250.0, 300.0], "orders": [110.0, 125.0]}}

    # (250 - 110) / 110: "revenue versus orders" is not a growth rate of anything.
    assert ungrounded_figures("Up 127.3% on the quarter.", [result]) == ["127.3%"]


def test_gap_between_two_rows_of_a_long_column_is_flagged_for_checking() -> None:
    # Pairwise derivations stop at small columns: on a long one almost any invented
    # figure would find a pair that explains it.
    result = {"numbers": {"revenue": [10.0 * n * n + 3 for n in range(1, 13)]}}

    # 1,003 - 253: true, but not checkable here; the agent should have asked SQL for it.
    assert ungrounded_figures("The gap is $750.00.", [result]) == ["$750.00"]


@pytest.mark.parametrize(
    ("template", "low", "high", "ceiling"),
    [("It grew {:.1f}%.", 1, 99, 0.2), ("It reached ${:,.2f}.", 500, 20000, 0.03)],
    ids=["percentages", "amounts"],
)
def test_invented_figures_rarely_pass_on_a_twelve_row_result(
    template: str, low: float, high: float, ceiling: float
) -> None:
    # The check is a heuristic: this pins how often it is wrong in the bad direction.
    rng = random.Random(7)
    accepted = 0
    trials = 300
    for _ in range(trials):
        result = {
            "numbers": {
                "revenue": [round(rng.uniform(200, 9000), 2) for _ in range(12)],
                "orders": [float(rng.randint(5, 200)) for _ in range(12)],
                "average_order_value": [round(rng.uniform(20, 150), 2) for _ in range(12)],
                "return_rate_pct": [round(rng.uniform(5, 45), 2) for _ in range(12)],
            }
        }
        accepted += not ungrounded_figures(template.format(rng.uniform(low, high)), [result])

    assert accepted / trials < ceiling


def test_year_before_a_percent_sign_in_a_table_header_is_not_a_figure() -> None:
    header = "| Brand | Return Rate Q4 2025 % | Return Rate Q1 2026 % |"

    assert extract_figures(header) == []
    assert [written for written, _, _ in extract_figures("It grew 2025.5 %.")] == ["2025.5 %"]


def test_sum_of_two_rows_of_a_long_column_is_grounded_to_the_cent() -> None:
    # Outerwear across two brands, in a 15-row category table.
    revenue = [4879.62, 3500.43, *(100.0 + 37 * n for n in range(13))]
    result = {"numbers": {"revenue": revenue}}

    assert ungrounded_figures("Outerwear made $8,380.05 across both brands.", [result]) == []
    assert ungrounded_figures("Outerwear made $8,390.05 across both brands.", [result]) == [
        "$8,390.05"
    ]

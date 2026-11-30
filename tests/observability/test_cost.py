import pytest

from analytics_agent.observability.cost import Prices, TokenUsage, UsageLedger

PRICES = Prices(input=0.30, cached_input=0.03, output=2.50)


def test_cost_prices_cached_input_lower_and_thinking_as_output() -> None:
    usage = TokenUsage(tokens_in=10_000, tokens_cached=4_000, tokens_out=1_000, tokens_thoughts=200)

    cost = PRICES.cost(usage)

    # 6,000 fresh + 4,000 cached input, 1,200 billed output.
    assert cost == pytest.approx((6_000 * 0.30 + 4_000 * 0.03 + 1_200 * 2.50) / 1e6)


def test_token_usage_reads_a_span_and_adds_up() -> None:
    first = TokenUsage.of_call({"tokens_in": 3000, "tokens_out": 100})
    second = TokenUsage.of_call(
        {"tokens_in": 5000, "tokens_cached": 4000, "tokens_out": 50, "tokens_thoughts": None}
    )

    total = first + second

    assert total == TokenUsage(tokens_in=8000, tokens_cached=4000, tokens_out=150)
    assert total.total == 8150


def test_ledger_adds_up_per_user_and_day() -> None:
    ledger = UsageLedger.connect(":memory:")

    ledger.add("ceo", 1000, day="2026-11-28")
    ledger.add("ceo", 500, day="2026-11-28")
    ledger.add("ceo", 70, day="2026-11-29")
    ledger.add("manager", 9, day="2026-11-28")

    assert ledger.used("ceo", day="2026-11-28") == 1500
    assert ledger.used("ceo", day="2026-11-29") == 70
    assert ledger.used("nobody", day="2026-11-28") == 0

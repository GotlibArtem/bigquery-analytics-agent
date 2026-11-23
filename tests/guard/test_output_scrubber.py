import pytest

from analytics_agent.guard.output_scrubber import scrub_pii


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("Contact jane.doe@example.com for details", "email"),
        ("Call +1 (555) 123-4567 now", "phone"),
        ("Call 555-123-4567 now", "phone"),
        ("Ships to 742 Evergreen Terrace Street", "address"),
        ("Location POINT(-73.98 40.75)", "geo"),
    ],
)
def test_scrub_pii_known_pattern_is_redacted(text: str, kind: str) -> None:
    result = scrub_pii(text)

    assert f"[REDACTED_{kind.upper()}]" in result.text
    assert result.redactions == {kind: 1}


@pytest.mark.parametrize(
    "text",
    [
        "Revenue grew 12.5% to $1,234,567.89 in Q3 2024",
        "Orders created between 2024-01-01 and 2024-03-31 12:00:00 UTC",
        "Top product: Levi's 511 Slim Fit Jeans (id 12345)",
        "customer_key 3f2a9c0e5b1d7a4c",
    ],
)
def test_scrub_pii_business_text_is_unchanged(text: str) -> None:
    result = scrub_pii(text)

    assert result.text == text
    assert result.redactions == {}

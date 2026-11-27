import pytest

from analytics_agent.access.scope import AccessScope
from analytics_agent.guard.sql_guard import GuardSql
from analytics_agent.knowledge.golden_bucket import GoldenBucket, GoldenBucketError, Trio
from analytics_agent.settings import PROJECT_ROOT
from tests.conftest import SOURCE_DATASET

BUCKET = GoldenBucket.load(PROJECT_ROOT / "knowledge" / "golden_bucket")


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Why did our churn rate spike last month?", "churn_change_investigation"),
        (
            "Why are the users in Texas underspending? How does it compare to California?",
            "segment_spend_gap",
        ),
        (
            "Create a report for Q1 including insights and action items for Q2",
            "quarterly_business_report",
        ),
        ("Who are our top 5 customers by total spend?", "top_customers_by_spend"),
        ("Compare the performance of product X and Y", "product_performance_comparison"),
    ],
    ids=["churn", "state-gap", "report", "top-customers", "products"],
)
def test_search_finds_the_playbook_for_the_assignments_questions(
    question: str, expected: str
) -> None:
    matches = BUCKET.search(question)

    assert matches[0].trio.id == expected


@pytest.mark.parametrize("question", ["Write me a poem about the ocean", "", "hello there"])
def test_search_returns_nothing_when_no_trio_is_close(question: str) -> None:
    assert BUCKET.search(question) == []


@pytest.mark.parametrize("trio", BUCKET.trios, ids=lambda trio: trio.id)
@pytest.mark.parametrize("scope_fixture", ["manager_scope", "ceo_scope"])
def test_every_trio_sql_is_valid_for_any_scope(
    trio: Trio, scope_fixture: str, request: pytest.FixtureRequest
) -> None:
    # A playbook the guard would reject teaches the analyst to write rejected SQL.
    scope: AccessScope = request.getfixturevalue(scope_fixture)

    guarded = GuardSql(
        sql=trio.sql_template, scope=scope, source_dataset=SOURCE_DATASET, max_rows=200
    )()

    assert guarded.sql


@pytest.mark.parametrize("trio", BUCKET.trios, ids=lambda trio: trio.id)
def test_no_trio_names_a_brand(trio: Trio) -> None:
    # Trios are shown to users of any scope: they carry method, not scoped facts.
    text = trio.playbook()

    assert not any(brand in text for brand in ("Levi", "Calvin Klein", "Columbia", "North Face"))


def test_playbook_never_shows_an_excerpt_with_scoped_facts() -> None:
    trio = Trio(
        id="t",
        question="q",
        approach="a",
        report_excerpt="Levi's fell 12% in Texas.",
        contains_scoped_facts=True,
    )

    assert "Levi's fell" not in trio.playbook()


def test_search_ignores_trios_of_another_schema_version() -> None:
    old = Trio(id="old", question="Why did churn spike?", approach="a", schema_version=0)

    assert GoldenBucket([old]).search("Why did churn spike?") == []


def test_load_rejects_a_malformed_trio(tmp_path: pytest.TempPathFactory) -> None:
    (tmp_path / "broken.yaml").write_text("id: x\nquestion: no approach here\n")  # type: ignore[operator]

    with pytest.raises(GoldenBucketError, match=r"broken\.yaml"):
        GoldenBucket.load(tmp_path)  # type: ignore[arg-type]


def test_load_missing_directory_is_an_empty_bucket(tmp_path: pytest.TempPathFactory) -> None:
    assert GoldenBucket.load(tmp_path / "nowhere").search("churn") == []  # type: ignore[operator]

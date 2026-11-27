"""Reports and the two-phase, reversible delete flow (docs/design.md §6.3), on real SQLite."""

import datetime as dt
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import ValidationError

from analytics_agent.reports.entities import Catalogue
from analytics_agent.reports.exceptions import (
    InvalidReportError,
    NothingToDeleteError,
    NothingToUndoError,
    PlanChangedError,
    PlanExpiredError,
    PlanNotFoundError,
    ReportNotFoundError,
)
from analytics_agent.reports.models import Entity, EntityKind, Report, ReportCriteria
from analytics_agent.reports.repository import ReportRepository
from analytics_agent.reports.services import (
    ConfirmReportDeletion,
    FindReports,
    GetReport,
    PlanReportDeletion,
    SaveReport,
    UndoLastDeletion,
)

NOW = dt.datetime(2026, 11, 23, 12, 0, tzinfo=dt.UTC)
TTL_S = 300
OWNER = "apparel_manager"
OTHER = "outdoor_manager"
SESSION = "session-1"

CATALOGUE = Catalogue(
    brands=frozenset({"Levi's", "Calvin Klein", "Columbia"}),
    categories=frozenset({"Jeans"}),
    departments=frozenset({"Men", "Women"}),
)


@pytest.fixture
def repo() -> Iterator[ReportRepository]:
    repository = ReportRepository.connect(":memory:")
    yield repository
    repository.close()


def save(
    repo: ReportRepository,
    title: str,
    sql: str = "SELECT 1 AS a FROM products",
    owner: str = OWNER,
    session: str = SESSION,
    body: str = "Findings.",
    now: dt.datetime = NOW,
) -> Report:
    return SaveReport(
        repo=repo,
        catalogue=CATALOGUE,
        owner_id=owner,
        session_id=session,
        title=title,
        body=body,
        sql_queries=(sql,),
        now=now,
    )()


def levis_sql() -> str:
    return 'SELECT SUM(sale_price) AS r FROM products WHERE brand = "Levi\'s"'


def plan(repo: ReportRepository, owner: str = OWNER, **criteria: object) -> str:
    preview = PlanReportDeletion(
        repo=repo,
        owner_id=owner,
        session_id=SESSION,
        criteria=ReportCriteria.model_validate(criteria),
        ttl_s=TTL_S,
        now=NOW,
    )()
    return preview.plan.id


def confirm(
    repo: ReportRepository, plan_id: str, owner: str = OWNER, now: dt.datetime = NOW
) -> list[str]:
    result = ConfirmReportDeletion(repo=repo, owner_id=owner, plan_id=plan_id, now=now)()
    return sorted(result.deleted_titles)


def active_titles(repo: ReportRepository, owner: str = OWNER) -> list[str]:
    matches = FindReports(
        repo=repo,
        owner_id=owner,
        session_id=SESSION,
        criteria=ReportCriteria(all_reports=True),
    )()
    return sorted(match.report.title for match in matches)


# --- Save ----------------------------------------------------------------------------


def test_save_report_persists_with_entities_from_sql(repo: ReportRepository) -> None:
    report = save(repo, "Levi's Q3 revenue", sql=levis_sql())

    stored = repo.get(report.id)
    assert stored is not None
    assert stored.owner_id == OWNER
    assert stored.entities == frozenset({Entity(EntityKind.BRAND, "Levi's")})


def test_save_report_scrubs_pii_from_body(repo: ReportRepository) -> None:
    report = save(repo, "Leak", body="Top buyer: jane.doe@example.com")

    stored = repo.get(report.id)
    assert stored is not None
    assert "jane.doe@example.com" not in stored.body
    assert "[REDACTED_EMAIL]" in stored.body


def test_save_report_without_brand_filter_is_tagged_with_scope_brands(
    repo: ReportRepository,
) -> None:
    report = SaveReport(
        repo=repo,
        catalogue=CATALOGUE,
        owner_id=OWNER,
        session_id=SESSION,
        title="Revenue by brand",
        body="Findings.",
        sql_queries=("SELECT brand, SUM(sale_price) AS r FROM products GROUP BY brand",),
        scope_brands=frozenset({"Levi's", "Calvin Klein"}),
        now=NOW,
    )()

    assert {e.value for e in report.entities} == {"Levi's", "Calvin Klein"}


@pytest.mark.parametrize("title", ["", "   ", "x" * 201])
def test_save_report_invalid_title_is_rejected(repo: ReportRepository, title: str) -> None:
    with pytest.raises(InvalidReportError):
        save(repo, title)


# --- Find ----------------------------------------------------------------------------


def test_find_reports_returns_only_own_active_reports_with_reason(
    repo: ReportRepository,
) -> None:
    save(repo, "Levi's revenue", sql=levis_sql())
    save(repo, "Notes on levi's returns")  # text mention only
    save(repo, "Columbia summary")
    save(repo, "Their Levi's report", sql=levis_sql(), owner=OTHER)

    matches = FindReports(
        repo=repo, owner_id=OWNER, session_id=SESSION, criteria=ReportCriteria(entity="LEVI'S")
    )()

    reasons = {match.report.title: match.reason for match in matches}
    assert set(reasons) == {"Levi's revenue", "Notes on levi's returns"}
    assert "tagged brand" in reasons["Levi's revenue"]
    assert "mentions" in reasons["Notes on levi's returns"]


def test_find_reports_this_session_filters_by_session(repo: ReportRepository) -> None:
    save(repo, "Current", session=SESSION)
    save(repo, "Older", session="session-0")

    matches = FindReports(
        repo=repo, owner_id=OWNER, session_id=SESSION, criteria=ReportCriteria(this_session=True)
    )()

    assert [match.report.title for match in matches] == ["Current"]


def test_report_criteria_requires_at_least_one_filter() -> None:
    with pytest.raises(ValidationError):
        ReportCriteria()


# --- Plan + confirm ------------------------------------------------------------------


def test_plan_then_confirm_soft_deletes_matching_reports(repo: ReportRepository) -> None:
    save(repo, "Levi's revenue", sql=levis_sql())
    save(repo, "Columbia summary")
    plan_id = plan(repo, entity="Levi's")

    deleted = confirm(repo, plan_id)

    assert deleted == ["Levi's revenue"]
    assert active_titles(repo) == ["Columbia summary"]
    actions = [entry["action"] for entry in repo.audit_entries(OWNER)]
    assert actions == ["deletion_planned", "reports_deleted"]


def test_plan_preview_lists_matches_without_deleting(repo: ReportRepository) -> None:
    save(repo, "Levi's revenue", sql=levis_sql())

    preview = PlanReportDeletion(
        repo=repo,
        owner_id=OWNER,
        session_id=SESSION,
        criteria=ReportCriteria(entity="Levi's"),
        ttl_s=TTL_S,
        now=NOW,
    )()

    assert [match.report.title for match in preview.matches] == ["Levi's revenue"]
    assert preview.plan.expires_at == NOW + dt.timedelta(seconds=TTL_S)
    assert active_titles(repo) == ["Levi's revenue"]


def test_plan_never_includes_other_users_reports(repo: ReportRepository) -> None:
    theirs = save(repo, "Their report", owner=OTHER)

    with pytest.raises(NothingToDeleteError):
        plan(repo, report_ids=[theirs.id])  # id guessed or injected into the chat

    assert active_titles(repo, owner=OTHER) == ["Their report"]


def test_confirm_by_another_user_is_not_found(repo: ReportRepository) -> None:
    save(repo, "Mine")
    plan_id = plan(repo, all_reports=True)

    with pytest.raises(PlanNotFoundError):
        confirm(repo, plan_id, owner=OTHER)

    assert active_titles(repo) == ["Mine"]


def test_confirm_twice_is_not_found(repo: ReportRepository) -> None:
    save(repo, "Mine")
    plan_id = plan(repo, all_reports=True)
    confirm(repo, plan_id)

    with pytest.raises(PlanNotFoundError):
        confirm(repo, plan_id)


def test_confirm_unknown_plan_is_not_found(repo: ReportRepository) -> None:
    with pytest.raises(PlanNotFoundError):
        confirm(repo, "no-such-plan")


def test_confirm_after_ttl_is_expired_and_deletes_nothing(repo: ReportRepository) -> None:
    save(repo, "Mine")
    plan_id = plan(repo, all_reports=True)

    with pytest.raises(PlanExpiredError):
        confirm(repo, plan_id, now=NOW + dt.timedelta(seconds=TTL_S + 1))

    assert active_titles(repo) == ["Mine"]


def test_confirm_after_matching_set_changed_deletes_nothing(repo: ReportRepository) -> None:
    save(repo, "Levi's revenue", sql=levis_sql())
    plan_id = plan(repo, entity="Levi's")
    save(repo, "Levi's returns", sql=levis_sql())  # appeared after the preview

    with pytest.raises(PlanChangedError):
        confirm(repo, plan_id)

    assert active_titles(repo) == ["Levi's returns", "Levi's revenue"]


# --- Undo ----------------------------------------------------------------------------


def test_undo_restores_last_deletion(repo: ReportRepository) -> None:
    save(repo, "A")
    save(repo, "B")
    confirm(repo, plan(repo, all_reports=True))

    result = UndoLastDeletion(repo=repo, owner_id=OWNER, undo_window_days=30, now=NOW)()

    assert sorted(result.restored_titles) == ["A", "B"]
    assert active_titles(repo) == ["A", "B"]
    assert repo.audit_entries(OWNER)[-1]["action"] == "deletion_undone"


def test_undo_twice_has_nothing_to_undo(repo: ReportRepository) -> None:
    save(repo, "A")
    confirm(repo, plan(repo, all_reports=True))
    UndoLastDeletion(repo=repo, owner_id=OWNER, undo_window_days=30, now=NOW)()

    with pytest.raises(NothingToUndoError):
        UndoLastDeletion(repo=repo, owner_id=OWNER, undo_window_days=30, now=NOW)()


def test_undo_outside_window_has_nothing_to_undo(repo: ReportRepository) -> None:
    save(repo, "A")
    confirm(repo, plan(repo, all_reports=True))

    with pytest.raises(NothingToUndoError):
        UndoLastDeletion(
            repo=repo, owner_id=OWNER, undo_window_days=30, now=NOW + dt.timedelta(days=31)
        )()

    assert active_titles(repo) == []


def test_undo_never_restores_other_users_deletions(repo: ReportRepository) -> None:
    save(repo, "Theirs", owner=OTHER)
    confirm(repo, plan(repo, owner=OTHER, all_reports=True), owner=OTHER)

    with pytest.raises(NothingToUndoError):
        UndoLastDeletion(repo=repo, owner_id=OWNER, undo_window_days=30, now=NOW)()

    assert active_titles(repo, owner=OTHER) == []


def test_concurrent_confirmations_delete_once(tmp_path: Path) -> None:
    db = tmp_path / "reports.sqlite"
    first, second = ReportRepository.connect(db), ReportRepository.connect(db)
    save(first, "Mine")
    plan_id = plan(first, all_reports=True)
    outcomes: list[str] = []

    def attempt(repository: ReportRepository) -> None:
        try:
            confirm(repository, plan_id)
            outcomes.append("deleted")
        except PlanNotFoundError:
            outcomes.append("not_found")

    threads = [threading.Thread(target=attempt, args=(r,)) for r in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(outcomes) == ["deleted", "not_found"]
    assert [e["action"] for e in first.audit_entries(OWNER)].count("reports_deleted") == 1
    first.close()
    second.close()


def test_one_repository_shared_by_threads_saves_every_report(repo: ReportRepository) -> None:
    errors: list[Exception] = []

    def work(index: int) -> None:
        try:
            save(repo, f"Report {index}")
            active_titles(repo)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(active_titles(repo)) == 8


# --- Opening a report ------------------------------------------------------------------


def test_get_report_returns_own_report_by_id_or_unique_prefix(repo: ReportRepository) -> None:
    saved = save(repo, "Levi's revenue", body="Levi's made 5,652.31.")

    by_id = GetReport(repo=repo, owner_id=OWNER, report_id=saved.id)()
    by_prefix = GetReport(repo=repo, owner_id=OWNER, report_id=saved.id[:8])()

    assert by_id.body == "Levi's made 5,652.31."
    assert by_prefix.id == saved.id


def test_get_report_of_another_user_is_not_found(repo: ReportRepository) -> None:
    saved = save(repo, "Theirs", owner=OTHER)

    with pytest.raises(ReportNotFoundError):
        GetReport(repo=repo, owner_id=OWNER, report_id=saved.id)()


def test_get_report_deleted_or_blank_id_is_not_found(repo: ReportRepository) -> None:
    saved = save(repo, "Old")
    confirm(repo, plan(repo, all_reports=True))

    for report_id in (saved.id, "", "%"):
        with pytest.raises(ReportNotFoundError):
            GetReport(repo=repo, owner_id=OWNER, report_id=report_id)()

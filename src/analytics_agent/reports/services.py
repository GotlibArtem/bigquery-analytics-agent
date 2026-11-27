"""Save / find / plan deletion / confirm deletion / undo. Ownership comes from the session.

Deletion is two-phase (docs/design.md §6.3): a plan binds the exact report ids with a
content hash and a TTL; confirmation re-checks both before a soft delete. The human
Yes/No itself is enforced one layer up, by ADK tool confirmation, which the model cannot
forge. Soft delete + undo makes that confirmation cheap for the user.
"""

import datetime as dt
import hashlib
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from analytics_agent.guard.output_scrubber import scrub_pii
from analytics_agent.reports.entities import Catalogue, extract_entities
from analytics_agent.reports.exceptions import (
    InvalidReportError,
    NothingToDeleteError,
    NothingToUndoError,
    PlanChangedError,
    PlanExpiredError,
    PlanNotFoundError,
    ReportNotFoundError,
)
from analytics_agent.reports.models import (
    DeletionPlan,
    DeletionPreview,
    DeletionResult,
    Entity,
    EntityKind,
    PlanStatus,
    Report,
    ReportCriteria,
    ReportMatch,
    UndoResult,
)
from analytics_agent.reports.repository import ReportRepository
from analytics_agent.service import BaseService

logger = logging.getLogger(__name__)

MAX_TITLE_LENGTH = 200
MAX_BODY_LENGTH = 50_000
MAX_FIND_RESULTS = 20


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def content_hash(report_ids: list[str] | tuple[str, ...]) -> str:
    return hashlib.sha256("\n".join(sorted(report_ids)).encode()).hexdigest()


@dataclass
class SaveReport(BaseService[Report]):
    repo: ReportRepository
    catalogue: Catalogue
    owner_id: str
    session_id: str
    title: str
    body: str
    sql_queries: tuple[str, ...]
    scope_brands: frozenset[str] | None = None  # the owner's brand scope, if restricted
    now: dt.datetime = field(default_factory=utc_now)

    def get_validators(self) -> list[Callable[[], None]]:
        return [self.validate_title, self.validate_body]

    def validate_title(self) -> None:
        if not self.title.strip() or len(self.title) > MAX_TITLE_LENGTH:
            raise InvalidReportError(f"Report title must be 1-{MAX_TITLE_LENGTH} characters.")

    def validate_body(self) -> None:
        if not self.body.strip() or len(self.body) > MAX_BODY_LENGTH:
            raise InvalidReportError(f"Report body must be 1-{MAX_BODY_LENGTH} characters.")

    def act(self) -> Report:
        scrubbed = scrub_pii(self.body)
        if scrubbed.redactions:
            logger.warning("report_pii_redacted", extra={"redactions": scrubbed.redactions})
        report = Report(
            id=str(uuid.uuid4()),
            owner_id=self.owner_id,
            session_id=self.session_id,
            title=scrub_pii(self.title.strip()).text,
            body=scrubbed.text,
            sql_queries=self.sql_queries,
            entities=self.entities(),
            created_at=self.now,
        )
        with self.repo.transaction():
            self.repo.add_report(report)
        logger.info(
            "report_saved",
            extra={
                "report_id": report.id,
                "owner_id": self.owner_id,
                "entities": len(report.entities),
            },
        )
        return report

    def entities(self) -> frozenset[Entity]:
        """Entities from SQL filters. Queries of a brand-scoped user need no brand filter
        (the scope is applied by the data layer), so an analysis without one is about all
        of the user's brands and is tagged with them."""
        found = extract_entities(self.sql_queries, self.catalogue)
        has_brand = any(entity.kind is EntityKind.BRAND for entity in found)
        if self.sql_queries and not has_brand and self.scope_brands:
            found |= {Entity(EntityKind.BRAND, brand) for brand in self.scope_brands}
        return found


@dataclass
class FindReports(BaseService[tuple[ReportMatch, ...]]):
    repo: ReportRepository
    owner_id: str
    session_id: str
    criteria: ReportCriteria
    limit: int = MAX_FIND_RESULTS

    def act(self) -> tuple[ReportMatch, ...]:
        return tuple(
            self.repo.find_matches(self.owner_id, self.session_id, self.criteria, self.limit)
        )


@dataclass
class GetReport(BaseService[Report]):
    """One of the caller's own reports, by id or a unique prefix of it."""

    repo: ReportRepository
    owner_id: str
    report_id: str

    def act(self) -> Report:
        wanted = self.report_id.strip()
        matches = self.repo.find_owned(self.owner_id, wanted) if wanted else []
        if len(matches) != 1:
            raise ReportNotFoundError(
                "No single report of yours has this id. Use find_reports to list them."
            )
        return matches[0]


@dataclass
class PlanReportDeletion(BaseService[DeletionPreview]):
    repo: ReportRepository
    owner_id: str
    session_id: str
    criteria: ReportCriteria
    ttl_s: int
    now: dt.datetime = field(default_factory=utc_now)

    def act(self) -> DeletionPreview:
        matches = self.repo.find_matches(self.owner_id, self.session_id, self.criteria)
        if not matches:
            raise NothingToDeleteError("None of your reports match these criteria.")
        report_ids = tuple(match.report.id for match in matches)
        plan = DeletionPlan(
            id=str(uuid.uuid4()),
            owner_id=self.owner_id,
            session_id=self.session_id,
            criteria=self.criteria,
            report_ids=report_ids,
            content_hash=content_hash(report_ids),
            created_at=self.now,
            expires_at=self.now + dt.timedelta(seconds=self.ttl_s),
        )
        with self.repo.transaction():
            self.repo.add_plan(plan)
            self.repo.add_audit(self.now, self.owner_id, "deletion_planned", plan.id, report_ids)
        logger.info(
            "deletion_planned",
            extra={"plan_id": plan.id, "owner_id": self.owner_id, "reports": len(report_ids)},
        )
        return DeletionPreview(plan=plan, matches=tuple(matches))


@dataclass
class ConfirmReportDeletion(BaseService[DeletionResult]):
    """Run only after the user confirmed (ADK tool confirmation in delete_reports)."""

    repo: ReportRepository
    owner_id: str
    plan_id: str
    now: dt.datetime = field(default_factory=utc_now)

    def act(self) -> DeletionResult:
        with self.repo.transaction():
            plan = self.repo.get_plan(self.plan_id, self.owner_id)
            if plan is None or plan.status is not PlanStatus.PENDING:
                raise PlanNotFoundError("This deletion plan does not exist or was already used.")
            if self.now > plan.expires_at:
                raise PlanExpiredError(
                    "This deletion plan expired. Ask again to see a fresh preview."
                )
            current = self.repo.find_matches(plan.owner_id, plan.session_id, plan.criteria)
            if content_hash([match.report.id for match in current]) != plan.content_hash:
                raise PlanChangedError(
                    "The matching reports changed since the preview. "
                    "Nothing was deleted; please review the new list."
                )
            self.repo.soft_delete(plan.report_ids, plan.id, self.now)
            self.repo.mark_plan_confirmed(plan.id, self.now)
            self.repo.add_audit(
                self.now, self.owner_id, "reports_deleted", plan.id, plan.report_ids
            )
        logger.info(
            "reports_deleted",
            extra={"plan_id": plan.id, "owner_id": self.owner_id, "reports": len(plan.report_ids)},
        )
        return DeletionResult(
            plan_id=plan.id, deleted_titles=tuple(match.report.title for match in current)
        )


@dataclass
class UndoLastDeletion(BaseService[UndoResult]):
    repo: ReportRepository
    owner_id: str
    undo_window_days: int
    now: dt.datetime = field(default_factory=utc_now)

    def act(self) -> UndoResult:
        since = self.now - dt.timedelta(days=self.undo_window_days)
        with self.repo.transaction():
            plan = self.repo.last_undoable_plan(self.owner_id, since)
            if plan is None:
                raise NothingToUndoError(
                    f"There is no deletion from the last {self.undo_window_days} days to undo."
                )
            titles = self.repo.restore(plan.id, self.owner_id)
            self.repo.mark_plan_undone(plan.id, self.now)
            self.repo.add_audit(
                self.now, self.owner_id, "deletion_undone", plan.id, plan.report_ids
            )
        logger.info("deletion_undone", extra={"plan_id": plan.id, "owner_id": self.owner_id})
        return UndoResult(plan_id=plan.id, restored_titles=tuple(titles))

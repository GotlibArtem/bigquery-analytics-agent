"""Report and DeletionPlan domain models."""

import datetime as dt
from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel, Field, model_validator


class EntityKind(StrEnum):
    BRAND = "brand"
    CATEGORY = "category"
    DEPARTMENT = "department"


@dataclass(frozen=True)
class Entity:
    kind: EntityKind
    value: str  # canonical spelling from the product catalogue


@dataclass(frozen=True)
class Report:
    id: str
    owner_id: str
    session_id: str
    title: str
    body: str
    sql_queries: tuple[str, ...]
    entities: frozenset[Entity]
    created_at: dt.datetime
    deleted_at: dt.datetime | None = None


@dataclass(frozen=True)
class ReportMatch:
    report: Report
    reason: str  # shown to the user in the deletion preview


class ReportCriteria(BaseModel):
    """Which of the caller's reports to find or delete. Ownership is never a criterion:
    it always comes from the session."""

    entity: str | None = Field(
        default=None, max_length=100, description="Brand, category or department name"
    )
    this_session: bool = Field(default=False, description="Only reports from this conversation")
    report_ids: list[str] | None = Field(default=None, max_length=100)
    all_reports: bool = Field(default=False, description="Every report the user owns")

    @model_validator(mode="after")
    def at_least_one_criterion(self) -> "ReportCriteria":
        if not (self.entity or self.this_session or self.report_ids or self.all_reports):
            raise ValueError("Specify an entity, this_session, report_ids or all_reports")
        return self


class PlanStatus(StrEnum):
    PENDING = "pending"
    CONFIRMED = "confirmed"


@dataclass(frozen=True)
class DeletionPlan:
    id: str
    owner_id: str
    session_id: str
    criteria: ReportCriteria
    report_ids: tuple[str, ...]
    content_hash: str
    created_at: dt.datetime
    expires_at: dt.datetime
    status: PlanStatus = PlanStatus.PENDING


@dataclass(frozen=True)
class DeletionPreview:
    plan: DeletionPlan
    matches: tuple[ReportMatch, ...]


@dataclass(frozen=True)
class DeletionResult:
    plan_id: str
    deleted_titles: tuple[str, ...]


@dataclass(frozen=True)
class UndoResult:
    plan_id: str
    restored_titles: tuple[str, ...]

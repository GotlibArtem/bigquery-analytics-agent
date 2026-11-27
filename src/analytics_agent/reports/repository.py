"""SQLite persistence for reports, deletion plans and the audit log.

Every read and write of reports is filtered by owner_id; callers pass the owner from the
session. All SQL is parameterized; dynamic parts are fixed fragments chosen in code.
"""

import datetime as dt
import functools
import json
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from analytics_agent.reports.models import (
    DeletionPlan,
    Entity,
    EntityKind,
    PlanStatus,
    Report,
    ReportCriteria,
    ReportMatch,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS reports (
    id               TEXT PRIMARY KEY,
    owner_id         TEXT NOT NULL,
    session_id       TEXT NOT NULL,
    title            TEXT NOT NULL,
    body             TEXT NOT NULL,
    sql_queries      TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    deleted_at       TEXT,
    deletion_plan_id TEXT
);
CREATE INDEX IF NOT EXISTS reports_owner_active ON reports (owner_id, deleted_at);

CREATE TABLE IF NOT EXISTS report_entities (
    report_id  TEXT NOT NULL REFERENCES reports (id),
    kind       TEXT NOT NULL,
    value      TEXT NOT NULL,
    value_norm TEXT NOT NULL,
    PRIMARY KEY (report_id, kind, value_norm)
);
CREATE INDEX IF NOT EXISTS report_entities_value ON report_entities (value_norm);

CREATE TABLE IF NOT EXISTS deletion_plans (
    id           TEXT PRIMARY KEY,
    owner_id     TEXT NOT NULL,
    session_id   TEXT NOT NULL,
    criteria     TEXT NOT NULL,
    report_ids   TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    status       TEXT NOT NULL,
    confirmed_at TEXT,
    undone_at    TEXT
);

CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    at         TEXT NOT NULL,
    actor_id   TEXT NOT NULL,
    action     TEXT NOT NULL,
    plan_id    TEXT,
    report_ids TEXT NOT NULL
);
"""

REPORT_COLUMNS = (
    "r.id, r.owner_id, r.session_id, r.title, r.body, r.sql_queries, r.created_at, r.deleted_at"
)


def locked[**P, R](method: Callable[P, R]) -> Callable[P, R]:
    """Serialize access to the shared connection (tools run on a thread pool)."""

    @functools.wraps(method)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        with args[0].lock:  # type: ignore[attr-defined]
            return method(*args, **kwargs)

    return wrapper


class ReportRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.conn = connection
        # One connection is shared by all tool threads. The lock is held for a whole
        # transaction and for each read; it is re-entrant because services read inside
        # their transactions.
        self.lock = threading.RLock()
        self.conn.isolation_level = None  # explicit transactions only, see transaction()
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)

    @classmethod
    def connect(cls, path: Path | str) -> "ReportRepository":
        if isinstance(path, Path):
            path.parent.mkdir(parents=True, exist_ok=True)
        # ADK runs tools on worker threads; access is serialized by self.lock.
        return cls(sqlite3.connect(path, check_same_thread=False))

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """BEGIN IMMEDIATE takes the write lock up front, so check-then-update sequences
        (e.g. two confirmations of one plan from two processes) cannot interleave; the
        thread lock does the same for threads sharing this connection."""
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            self.conn.execute("COMMIT")

    # --- Reports -----------------------------------------------------------------------

    def add_report(self, report: Report) -> None:
        self.conn.execute(
            "INSERT INTO reports (id, owner_id, session_id, title, body, sql_queries, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                report.id,
                report.owner_id,
                report.session_id,
                report.title,
                report.body,
                json.dumps(list(report.sql_queries)),
                to_text(report.created_at),
            ),
        )
        self.conn.executemany(
            "INSERT INTO report_entities (report_id, kind, value, value_norm) VALUES (?, ?, ?, ?)",
            [
                (report.id, entity.kind.value, entity.value, entity.value.casefold())
                for entity in report.entities
            ],
        )

    @locked
    def get(self, report_id: str) -> Report | None:
        row = self.conn.execute(
            f"SELECT {REPORT_COLUMNS} FROM reports r WHERE r.id = ?", (report_id,)
        ).fetchone()
        return self.to_reports([row])[0] if row else None

    @locked
    def find_owned(self, owner_id: str, id_prefix: str) -> list[Report]:
        """The owner's active reports whose id starts with the prefix (a full id is one)."""
        rows = self.conn.execute(
            f"SELECT {REPORT_COLUMNS} FROM reports r WHERE r.owner_id = ?"
            " AND r.deleted_at IS NULL AND r.id LIKE ? ESCAPE '\\' ORDER BY r.created_at DESC",
            (owner_id, f"{escape_like(id_prefix)}%"),
        ).fetchall()
        return self.to_reports(rows)

    @locked
    def find_matches(
        self,
        owner_id: str,
        session_id: str,
        criteria: ReportCriteria,
        limit: int | None = None,
    ) -> list[ReportMatch]:
        entity_norm = criteria.entity.strip().casefold() if criteria.entity else None
        conditions = ["r.owner_id = :owner", "r.deleted_at IS NULL"]
        params: dict[str, Any] = {"owner": owner_id, "entity": entity_norm}
        if criteria.this_session:
            conditions.append("r.session_id = :session")
            params["session"] = session_id
        if criteria.report_ids:
            placeholders = ", ".join(f":id{i}" for i in range(len(criteria.report_ids)))
            conditions.append(f"r.id IN ({placeholders})")
            params.update({f"id{i}": rid for i, rid in enumerate(criteria.report_ids)})
        if entity_norm:
            conditions.append(
                "(tagged_kind IS NOT NULL"
                " OR r.title LIKE :pattern ESCAPE '\\' OR r.body LIKE :pattern ESCAPE '\\')"
            )
            params["pattern"] = f"%{escape_like(criteria.entity or '')}%"
        sql = (
            f"SELECT {REPORT_COLUMNS}, ("
            "  SELECT e.kind FROM report_entities e"
            "  WHERE e.report_id = r.id AND e.value_norm = :entity LIMIT 1"
            ") AS tagged_kind"
            f" FROM reports r WHERE {' AND '.join(conditions)}"
            " ORDER BY r.created_at DESC, r.id"
        )
        if limit is not None:
            sql += " LIMIT :limit"
            params["limit"] = limit
        rows = self.conn.execute(sql, params).fetchall()
        reports = self.to_reports(rows)
        return [
            ReportMatch(report=report, reason=match_reason(criteria, row["tagged_kind"]))
            for report, row in zip(reports, rows, strict=True)
        ]

    def soft_delete(self, report_ids: tuple[str, ...], plan_id: str, at: dt.datetime) -> None:
        self.conn.executemany(
            "UPDATE reports SET deleted_at = ?, deletion_plan_id = ? WHERE id = ?",
            [(to_text(at), plan_id, report_id) for report_id in report_ids],
        )

    def restore(self, plan_id: str, owner_id: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT title FROM reports WHERE deletion_plan_id = ? AND owner_id = ?"
            " AND deleted_at IS NOT NULL ORDER BY created_at",
            (plan_id, owner_id),
        ).fetchall()
        self.conn.execute(
            "UPDATE reports SET deleted_at = NULL, deletion_plan_id = NULL"
            " WHERE deletion_plan_id = ? AND owner_id = ?",
            (plan_id, owner_id),
        )
        return [row["title"] for row in rows]

    # --- Deletion plans ----------------------------------------------------------------

    def add_plan(self, plan: DeletionPlan) -> None:
        self.conn.execute(
            "INSERT INTO deletion_plans (id, owner_id, session_id, criteria, report_ids,"
            " content_hash, created_at, expires_at, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                plan.id,
                plan.owner_id,
                plan.session_id,
                plan.criteria.model_dump_json(),
                json.dumps(list(plan.report_ids)),
                plan.content_hash,
                to_text(plan.created_at),
                to_text(plan.expires_at),
                plan.status.value,
            ),
        )

    @locked
    def get_plan(self, plan_id: str, owner_id: str) -> DeletionPlan | None:
        row = self.conn.execute(
            "SELECT * FROM deletion_plans WHERE id = ? AND owner_id = ?", (plan_id, owner_id)
        ).fetchone()
        return to_plan(row) if row else None

    def mark_plan_confirmed(self, plan_id: str, at: dt.datetime) -> None:
        self.conn.execute(
            "UPDATE deletion_plans SET status = ?, confirmed_at = ? WHERE id = ?",
            (PlanStatus.CONFIRMED.value, to_text(at), plan_id),
        )

    @locked
    def last_undoable_plan(self, owner_id: str, since: dt.datetime) -> DeletionPlan | None:
        row = self.conn.execute(
            "SELECT * FROM deletion_plans WHERE owner_id = ? AND status = ?"
            " AND undone_at IS NULL AND confirmed_at >= ?"
            " ORDER BY confirmed_at DESC LIMIT 1",
            (owner_id, PlanStatus.CONFIRMED.value, to_text(since)),
        ).fetchone()
        return to_plan(row) if row else None

    def mark_plan_undone(self, plan_id: str, at: dt.datetime) -> None:
        self.conn.execute(
            "UPDATE deletion_plans SET undone_at = ? WHERE id = ?", (to_text(at), plan_id)
        )

    # --- Audit -------------------------------------------------------------------------

    def add_audit(
        self,
        at: dt.datetime,
        actor_id: str,
        action: str,
        plan_id: str | None,
        report_ids: tuple[str, ...],
    ) -> None:
        self.conn.execute(
            "INSERT INTO audit_log (at, actor_id, action, plan_id, report_ids)"
            " VALUES (?, ?, ?, ?, ?)",
            (to_text(at), actor_id, action, plan_id, json.dumps(list(report_ids))),
        )

    @locked
    def audit_entries(self, actor_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT at, actor_id, action, plan_id, report_ids FROM audit_log"
            " WHERE actor_id = ? ORDER BY id",
            (actor_id,),
        ).fetchall()
        return [{**dict(row), "report_ids": json.loads(row["report_ids"])} for row in rows]

    # --- Mapping -----------------------------------------------------------------------

    def to_reports(self, rows: list[sqlite3.Row]) -> list[Report]:
        ids = [row["id"] for row in rows]
        entities: dict[str, set[Entity]] = {report_id: set() for report_id in ids}
        if ids:
            placeholders = ", ".join("?" for _ in ids)
            for entity_row in self.conn.execute(
                f"SELECT report_id, kind, value FROM report_entities"
                f" WHERE report_id IN ({placeholders})",
                ids,
            ):
                entities[entity_row["report_id"]].add(
                    Entity(kind=EntityKind(entity_row["kind"]), value=entity_row["value"])
                )
        return [
            Report(
                id=row["id"],
                owner_id=row["owner_id"],
                session_id=row["session_id"],
                title=row["title"],
                body=row["body"],
                sql_queries=tuple(json.loads(row["sql_queries"])),
                entities=frozenset(entities[row["id"]]),
                created_at=from_text(row["created_at"]),
                deleted_at=from_text(row["deleted_at"]) if row["deleted_at"] else None,
            )
            for row in rows
        ]


def to_plan(row: sqlite3.Row) -> DeletionPlan:
    return DeletionPlan(
        id=row["id"],
        owner_id=row["owner_id"],
        session_id=row["session_id"],
        criteria=ReportCriteria.model_validate_json(row["criteria"]),
        report_ids=tuple(json.loads(row["report_ids"])),
        content_hash=row["content_hash"],
        created_at=from_text(row["created_at"]),
        expires_at=from_text(row["expires_at"]),
        status=PlanStatus(row["status"]),
    )


def match_reason(criteria: ReportCriteria, tagged_kind: str | None) -> str:
    if criteria.entity:
        if tagged_kind:
            return f"tagged {tagged_kind}: {criteria.entity}"
        return f"mentions '{criteria.entity}' in title or text"
    if criteria.report_ids:
        return "selected by id"
    if criteria.this_session:
        return "saved in this conversation"
    return "all your reports"


def escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def to_text(value: dt.datetime) -> str:
    return value.astimezone(dt.UTC).isoformat()


def from_text(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value)

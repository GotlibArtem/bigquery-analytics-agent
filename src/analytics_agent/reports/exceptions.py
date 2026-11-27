from analytics_agent.exceptions import AppError


class InvalidReportError(AppError):
    """The report payload is invalid (e.g. empty title)."""


class ReportNotFoundError(AppError):
    """No such report, deleted, or owned by someone else (indistinguishable on purpose)."""


class NothingToDeleteError(AppError):
    """No reports owned by the user match the criteria."""


class PlanNotFoundError(AppError):
    """Unknown, already used, or not owned by the caller (indistinguishable on purpose)."""


class PlanExpiredError(AppError):
    """The deletion plan is older than its TTL; the user must preview again."""


class PlanChangedError(AppError):
    """The set of matching reports changed since the preview; the user must confirm again."""


class NothingToUndoError(AppError):
    """No deletion of the user's within the undo window."""

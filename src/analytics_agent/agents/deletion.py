"""The delete tool's two phases: plan and ask, then delete what the user approved."""

from collections.abc import Callable
from typing import Any

from google.adk.tools.tool_confirmation import ToolConfirmation

from analytics_agent.agents.state import DELETION_PENDING_PREFIX, ToolEnv
from analytics_agent.exceptions import AppError
from analytics_agent.reports.models import DeletionPreview, ReportCriteria
from analytics_agent.reports.services import ConfirmReportDeletion, PlanReportDeletion

type ToolResult = dict[str, Any]
type RequestConfirmation = Callable[[str, dict[str, Any]], None]


def delete_reports_core(
    env: ToolEnv,
    criteria: dict[str, Any],
    confirmation: ToolConfirmation | None,
    request_confirmation: RequestConfirmation,
) -> ToolResult:
    """Two phases in one tool call, split by ADK's human confirmation.

    Phase 1 (no confirmation yet): plan the deletion and ask the user. The list shown is
    rendered here from the database, so the user approves exactly what will be deleted,
    not the model's description of it. Phase 2 (resumed with the user's answer): the
    plan's ownership, expiry and content hash are re-checked before a soft delete.
    """
    settings = env.deps.settings
    pending_key = DELETION_PENDING_PREFIX + env.invocation_id
    if confirmation is None:
        if env.state.get(pending_key):
            # One approval prompt per turn: a model that does not see the deletion
            # happen keeps trying other criteria, and each try would be another prompt.
            return {"status": "awaiting_user_confirmation", "detail": ALREADY_ASKED}
        try:
            preview = PlanReportDeletion(
                repo=env.deps.reports,
                owner_id=env.user_id,
                session_id=env.session_id,
                criteria=ReportCriteria.model_validate(criteria),
                ttl_s=settings.deletion_plan_ttl_s,
            )()
        except AppError as exc:
            return {"status": "error", **exc.to_dict()}
        except ValueError as exc:  # pydantic: no criterion given
            detail = str(exc).splitlines()[-1].strip()
            return {"status": "error", "code": "InvalidCriteria", "detail": detail}
        request_confirmation(
            deletion_prompt(preview, settings.undo_window_days), {"plan_id": preview.plan.id}
        )
        env.state[pending_key] = True
        return {
            "status": "awaiting_user_confirmation",
            "reports": [m.report.title for m in preview.matches],
            "detail": AWAITING_APPROVAL,
        }

    if not confirmation.confirmed:
        return {"status": "cancelled", "detail": "The user declined. Nothing was deleted."}
    payload = confirmation.payload if isinstance(confirmation.payload, dict) else {}
    plan_id = payload.get("plan_id")
    if not plan_id:
        return {"status": "error", "code": "PlanNotFoundError", "detail": "Missing deletion plan."}
    try:
        result = ConfirmReportDeletion(
            repo=env.deps.reports, owner_id=env.user_id, plan_id=plan_id
        )()
    except AppError as exc:
        return {"status": "error", **exc.to_dict()}
    return {
        "status": "ok",
        "deleted": list(result.deleted_titles),
        "undo": f"Type /undo within {settings.undo_window_days} days to restore.",
    }


AWAITING_APPROVAL = (
    "The user is being shown this list and asked to approve. Nothing is deleted yet. Do "
    "not call delete_reports again: end your turn now and say the deletion awaits approval."
)
ALREADY_ASKED = (
    "A deletion is already awaiting the user's approval in this turn. Do not call "
    "delete_reports again; end your turn now."
)


def deletion_prompt(preview: DeletionPreview, undo_days: int) -> str:
    count = len(preview.matches)
    lines = [f"Delete {count} report{'s' if count != 1 else ''}?"]
    for match in preview.matches:
        created = match.report.created_at.strftime("%Y-%m-%d")
        lines.append(f"  - {match.report.title} ({created}) - {match.reason}")
    lines.append(f"Deleted reports can be restored with /undo for {undo_days} days.")
    return "\n".join(lines)

"""Paginated web catalogues backed by the existing conversation and investigation records."""
from asyncio import to_thread

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select

from risk_platform.api.routes.entrypoints import invoke, principal
from risk_platform.api.routes.web_auth import identity
from risk_platform.conversations.models import ConversationRow, ChatTurnRow, EntryDecisionRow
from risk_platform.execution.actions import _body
from risk_platform.execution.report_export import ReportExportTool
from risk_platform.workflow.persistence.contracts import InvestigationRecord
from risk_platform.workflow.persistence.models import AcceptedPlanRow, ControlledActionRow, InvestigationRow
from risk_platform.workflow.persistence.repository import _read

router = APIRouter()


@router.get("/chat/conversations")
async def conversations(request: Request, actor: str = Depends(principal),
                        after: str = Query("", max_length=128), limit: int = Query(30, ge=1, le=100)):
    services = request.app.state.entry_services
    async with services.sessions() as session:
        rows = list(await session.scalars(select(ConversationRow)
            .where(ConversationRow.owner_id == actor, ConversationRow.conversation_id > after)
            .order_by(ConversationRow.conversation_id).limit(limit + 1)))
    return {
        "items": [{"conversation_id": row.conversation_id, "created_at": row.created_at} for row in rows[:limit]],
        "next": rows[limit - 1].conversation_id if len(rows) > limit else None,
    }


async def require_admin(request: Request, actor: str = Depends(principal)):
    if await to_thread(identity(request).role, actor) != "admin":
        raise HTTPException(403, "案件仅对管理员开放")
    return actor


def case_summary(row):
    record = _read(row, InvestigationRecord)
    source = record.planning_input
    target = source.monitoring_alert or source.user_query
    return {"investigation_id": record.investigation_id, "created_at": row.created_at,
            "created_by": record.created_by, "model_id": target.model_id,
            "metric": source.monitoring_alert.metric if source.monitoring_alert else None}


@router.get("/investigations")
async def investigations(request: Request, actor: str = Depends(require_admin),
                         after: str = Query("", max_length=128), limit: int = Query(30, ge=1, le=100)):
    async with request.app.state.entry_services.sessions() as session:
        rows = list(await session.scalars(select(InvestigationRow)
            .where(InvestigationRow.investigation_id > after)
            .order_by(InvestigationRow.investigation_id).limit(limit + 1)))
    return {"items": [case_summary(row) for row in rows[:limit]],
            "next": rows[limit - 1].investigation_id if len(rows) > limit else None}


@router.get("/investigations/{case_id}")
async def investigation(case_id: str, request: Request, actor: str = Depends(require_admin)):
    services = request.app.state.entry_services
    tasks = await invoke(services.investigation_tasks(case_id, actor=actor))
    async with services.sessions() as session:
        row = await session.get(InvestigationRow, case_id)
        actions = await session.scalars(select(ControlledActionRow).join(
            AcceptedPlanRow, ControlledActionRow.plan_id == AcceptedPlanRow.plan_id)
            .where(AcceptedPlanRow.investigation_id == case_id, ControlledActionRow.status == "SUCCEEDED")
            .order_by(ControlledActionRow.created_at.desc()))
        reports = [action.action_id for action in actions
                   if _body(action)["tool_name"] == ReportExportTool.name]
        # Only link the caller's own originating conversation; case-read permission does not grant another user's chat.
        conversation_id = await session.scalar(select(ChatTurnRow.conversation_id).join(
            EntryDecisionRow, EntryDecisionRow.turn_id == ChatTurnRow.turn_id).join(
            ConversationRow, ConversationRow.conversation_id == ChatTurnRow.conversation_id).where(
            EntryDecisionRow.investigation_id == case_id, ChatTurnRow.actor_id == actor,
            ConversationRow.owner_id == actor).order_by(ChatTurnRow.turn_number.desc()).limit(1))
    return {**case_summary(row), "tasks": tasks, "reports": reports, "conversation_id": conversation_id}

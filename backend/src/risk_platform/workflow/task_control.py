"""任务级用户控制与正式结果读取；不调度任务，不保存第二份执行状态。"""
import hashlib
import json
from dataclasses import replace
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, text

from risk_platform.workflow import access
from risk_platform.workflow.persistence import repository as ledger
from risk_platform.workflow.persistence.contracts import AcceptedPlan, RoundRecord
from risk_platform.workflow.persistence.models import (
    TaskControlRow, AcceptedPlanRow, OperationRow, ResultRow, RoundRow,
    RoundProgressionRow, ControlledActionRow,
)
from risk_platform.workflow.persistence.recovery_models import InvestigationRunSelectionRow


class TaskCancelled(RuntimeError):
    """已保存的用户停止请求阻止新步骤，已有结果仍然提交。"""


class TaskWaiting(RuntimeError):
    """任务已持久化等待事实，由主图在所有分支收拢后统一暂停。"""
    def __init__(self, status, action):
        self.value = dict(status=status, pending_action=action)
        super().__init__(status)


class TaskDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal[1] = 1
    investigation_id: str
    plan_id: str
    task_id: str
    actor_id: str
    kind: Literal["CANCEL", "CONTINUE"]
    reason: str = Field(min_length=1, max_length=2000)
    result_id: str | None = None
    next_round_id: str | None = None

    @model_validator(mode="after")
    def associations(self):
        if not self.reason.strip():
            raise ValueError("控制决定必须说明原因")
        if self.kind == "CONTINUE":
            if self.result_id is None or self.next_round_id is None:
                raise ValueError("继续决定必须关联原结果与新轮次")
        elif self.result_id is not None or self.next_round_id is not None:
            raise ValueError("取消决定不能创建后继轮次")
        return self


def control_id(plan_id, task_id, kind):
    return "task-control-" + hashlib.sha256(json.dumps([plan_id, task_id, kind],
        ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


async def require_active(session, plan_id, task_id):
    # 与取消接口使用同一事务锁；领取新步骤与取消决定不能越过彼此。
    await ledger._lock(session, f"task-control:{plan_id}:{task_id}")
    if await session.get(TaskControlRow, control_id(plan_id, task_id, "CANCEL")) is not None:
        raise TaskCancelled("任务已收到用户停止请求")


async def completed_task(sessions, call, task):
    """先读取正式终态，节点恢复不再重放已完成任务的模型循环。"""
    async with sessions() as session:
        await access.authorize_run(session, call.runtime)
        row = await session.scalar(select(ResultRow)
            .join(InvestigationRunSelectionRow, InvestigationRunSelectionRow.result_id == ResultRow.result_id)
            .join(OperationRow, OperationRow.operation_key == ResultRow.operation_key)
            .where(InvestigationRunSelectionRow.run_id == call.execution.identity.run_id,
                OperationRow.plan_id == call.execution.identity.plan_id, OperationRow.task_id == task.task_id,
                OperationRow.operation_type == "AGENT_RESULT"))
        if row is None:
            return None
        operation = ledger.read_operation(await session.get(OperationRow, row.operation_key))
        inherited = await access._check_registered_operation(session, operation, call.runtime)
        results = await ledger.task_execution_results(session, operation, inherited_results=inherited)
        for result in results:
            if result.execution_id not in inherited:
                access._check_registered_result(result, call.runtime)
        outcome = ledger.read_artifact(row).task_result
    from risk_platform.execution.tools import tool_definition
    checks = {tool_definition(r.tool_name).authorize_reuse for r in results if r.payload is not None} - {None}
    if checks:
        from .tool_slots import reauthorize_tool_results
        await reauthorize_tool_results(checks, runtime=call.runtime, execution=call.execution,
            sessions=sessions, agent_id=task.agent_id)
        async with sessions() as session:
            await access.authorize_run(session, call.runtime)
            await call.execution.guard.check(session)
            inherited = await access._check_registered_operation(session, operation, call.runtime)
            for result in results:
                if result.execution_id not in inherited:
                    access._check_registered_result(result, call.runtime)
    return outcome, results


async def cancelled_outcome(sessions, call, task, *, model_name):
    """收集已提交事实后结束取消任务；未知写操作必须先核实。"""
    from risk_platform.execution.agent_contracts import AgentResult
    from risk_platform.workflow import phase_execution
    from risk_platform.execution.actions import _view
    historical = []
    if task.resume_from:
        from .subagent_history import load_authorized_history
        _, historical, model_name = await load_authorized_history(sessions, task, runtime=call.runtime, execution=call.execution)
    async with sessions() as session:
        await access.authorize_run(session, call.runtime)
        unknown = await session.scalar(select(ControlledActionRow).where(
            ControlledActionRow.plan_id == call.execution.identity.plan_id,
            ControlledActionRow.task_id == task.task_id,
            ControlledActionRow.status.in_(("EXECUTING", "UNCERTAIN"))))
        if unknown is not None:
            raise TaskWaiting("WAITING_VERIFICATION", _view(unknown))
        records = list(await session.execute(select(OperationRow, ResultRow)
            .join(InvestigationRunSelectionRow, InvestigationRunSelectionRow.operation_key == OperationRow.operation_key)
            .join(ResultRow, ResultRow.result_id == InvestigationRunSelectionRow.result_id)
            .where(InvestigationRunSelectionRow.run_id == call.execution.identity.run_id,
                OperationRow.plan_id == call.execution.identity.plan_id, OperationRow.task_id == task.task_id)
            .order_by(OperationRow.created_at, OperationRow.operation_key)))
        artifacts = [(op, ledger.read_artifact(row)) for op, row in records]
        current = [artifact.execution for _, artifact in artifacts if artifact.execution is not None]
        for result in current:
            access._check_registered_result(result, call.runtime)
    # 取消也不能绕过旧数据源的当前授权；这些结果随后会交给 Observation。
    from risk_platform.execution.tools import tool_definition
    checks = {tool_definition(r.tool_name).authorize_reuse for r in current if r.payload is not None} - {None}
    if checks:
        from .tool_slots import reauthorize_tool_results
        await reauthorize_tool_results(checks, runtime=call.runtime, execution=call.execution,
            sessions=sessions, agent_id=task.agent_id)
        async with sessions() as session:
            await access.authorize_run(session, call.runtime)
            await call.execution.guard.check(session)
            for result in current:
                access._check_registered_result(result, call.runtime)
    results = list(historical)
    for _, artifact in artifacts:
        if artifact.execution is not None and artifact.execution.execution_id not in {r.execution_id for r in results}:
            results.append(artifact.execution)
    models = [a.message for _, a in artifacts if a.message is not None]
    tokens = sum((m.get("usage_metadata") or {}).get("total_tokens", 0) for m in models)
    tokens += sum(a.context["tokens"] for _, a in artifacts if a.context is not None)
    outcome = AgentResult(task_id=task.task_id, agent_name=task.agent_name, status="CANCELLED",
        findings=(), unresolved_questions=("用户停止了本任务，未完成的调查仍有缺口",), stop_reason="USER_CANCELLED",
        execution_refs=tuple(r.execution_id for r in results), model_calls=len(models),
        tool_calls=sum(a.execution is not None or (a.context or {}).get("kind") == "read" for _, a in artifacts),
        tokens_used=tokens)
    outcome = await phase_execution.task_result_phase(outcome, sessions=sessions, call=call,
        task=task, step_id="result", model_name=model_name, prompt_digest="server-task-cancellation",
        execution_refs=outcome.execution_refs)
    return outcome, results


async def decide(sessions, runtime, plan_id, task_id, *, kind, reason):
    """认证用户登记控制事实；继续必须等待当前调查及回报结束。"""
    if runtime.actor_id != runtime.investigation.created_by:
        raise PermissionError("只有案件发起人可以停止或重新授权任务")
    async with sessions.begin() as session:
        await access.authorize_run(session, runtime)
        await ledger._lock(session, f"task-control:{plan_id}:{task_id}")
        plan_row = await session.get(AcceptedPlanRow, plan_id)
        if plan_row is None or plan_row.investigation_id != runtime.investigation.investigation_id:
            raise ledger.LedgerIntegrityError("任务不属于当前案件")
        plan = ledger._read(plan_row, AcceptedPlan)
        if plan.round_id != runtime.round.round_id:
            target = ledger._read(await session.get(RoundRow, plan.round_id), RoundRecord)
            await access.authorize_run(session, replace(runtime, round=target))
        if task_id not in {t.task_id for t in plan.plan.tasks}:
            raise ledger.LedgerIntegrityError("任务不在正式计划中")
        identity = control_id(plan_id, task_id, kind)
        existing = await session.get(TaskControlRow, identity)
        if existing is not None:
            return ledger._read(existing, TaskDecision)
        result = await session.scalar(select(ResultRow).join(InvestigationRunSelectionRow,
            InvestigationRunSelectionRow.result_id == ResultRow.result_id).join(OperationRow,
            OperationRow.operation_key == ResultRow.operation_key).where(
            OperationRow.plan_id == plan_id, OperationRow.task_id == task_id, OperationRow.operation_type == "AGENT_RESULT"))
        if kind == "CANCEL" and result is not None:
            return dict(status=ledger.read_artifact(result).task_result.status, result_id=result.result_id)
        extra = {}
        if kind == "CONTINUE":
            if result is None or ledger.read_artifact(result).task_result.status != "CANCELLED":
                raise ledger.LedgerConflictError("只能重新授权已经取消的正式任务")
            from risk_platform.conversations.delegation import DelegationRow
            from risk_platform.conversations.models import EntryDecisionRow
            jobs = list(await session.scalars(select(DelegationRow).join(EntryDecisionRow,
                EntryDecisionRow.turn_id == DelegationRow.turn_id).where(
                EntryDecisionRow.investigation_id == plan.investigation_id)))
            if any(job.phase != "DONE" for job in jobs):
                raise ledger.LedgerConflictError("请等待原调查回报完成后重新授权")
            # 与 Runner 案件锁互斥，不能在正在推进的调查旁边创建新分支。
            acquired = await session.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key,0))"),
                {"key": f"riskmind:investigation:{runtime.investigation.investigation_id}"})
            if not acquired:
                raise ledger.LedgerConflictError("当前调查仍在运行，请结束后再继续")
            latest = await session.scalar(select(RoundRow).where(RoundRow.investigation_id == plan.investigation_id)
                .order_by(RoundRow.round_number.desc()).limit(1))
            progression = await session.get(RoundProgressionRow, latest.round_id)
            if progression is None or progression.next_round_id is not None:
                raise ledger.LedgerConflictError("当前轮次尚未结束")
            next_round = RoundRecord(investigation_id=plan.investigation_id, round_id="user-" + identity,
                round_number=latest.round_number+1)
            await ledger.register_round(session, next_round)
            extra = dict(result_id=result.result_id, next_round_id=next_round.round_id)
        decision = TaskDecision(investigation_id=plan.investigation_id, plan_id=plan_id, task_id=task_id,
            actor_id=runtime.actor_id, kind=kind, reason=reason, **extra)
        await ledger._insert(session, TaskControlRow, identity, decision, control_id=identity,
            investigation_id=decision.investigation_id, plan_id=plan_id, task_id=task_id,
            actor_id=runtime.actor_id, kind=kind, **extra)
        if kind == "CONTINUE" and jobs:
            from risk_platform.conversations.repository import stable_id
            session.add(DelegationRow(delegation_id=stable_id("delegation-", identity),
                turn_id=jobs[0].turn_id, continuation_id=identity))
        if kind == "CANCEL":
            from risk_platform.execution.actions import _audit
            actions = list(await session.scalars(select(ControlledActionRow).where(
                ControlledActionRow.plan_id == plan_id, ControlledActionRow.task_id == task_id,
                ControlledActionRow.status.in_(("PENDING_CONFIRMATION", "APPROVED"))).with_for_update()))
            for action in actions:
                action.status = "INVALIDATED"
                _audit(session, action, runtime.actor_id, "TASK_CANCELLED")
            from risk_platform.conversations.delegation import request_resume
            await request_resume(session, plan.investigation_id)
        return decision

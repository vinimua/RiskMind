"""会话委派的可靠投递与回报；案件执行事实仍属于调查账本。"""
import asyncio
import logging
from contextlib import suppress
from datetime import datetime, timedelta

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, Index, func, select, text
from sqlalchemy.orm import Mapped, mapped_column
from pydantic import BaseModel, ConfigDict
from typing import Literal

from risk_platform.db.database import Base
from risk_platform.conversations.models import ChatTurnRow, EntryDecisionRow
from risk_platform.conversations import repository as chat
from risk_platform.workflow.persistence.contracts import canonical_json, input_digest
from risk_platform.workflow.run_guard import RecoveryFencedError

logger = logging.getLogger(__name__)


class DelegationRow(Base):
    __tablename__ = "chat_delegations"
    delegation_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    turn_id: Mapped[str] = mapped_column(ForeignKey("chat_entry_decisions.turn_id"))
    continuation_id: Mapped[str | None] = mapped_column(ForeignKey("investigation_task_controls.control_id"), unique=True)
    __table_args__ = (Index("uq_original_delegation_turn", "turn_id", unique=True,
        postgresql_where=text("continuation_id IS NULL")),)
    phase: Mapped[str] = mapped_column(String(32), default="RUN", nullable=False)
    generation: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    report_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    run_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    resume_requested: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    material: Mapped[str | None] = mapped_column(Text)
    material_digest: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(String(128))


class DelegationReportRow(Base):
    __tablename__ = "chat_delegation_reports"
    report_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    delegation_id: Mapped[str] = mapped_column(ForeignKey("chat_delegations.delegation_id"), unique=True)
    answer: Mapped[str] = mapped_column(Text, nullable=False)
    material_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DelegationCancelled(Exception):
    """安全边界收到取消；已提交结果保留，正在进行的调用不强杀。"""


class DelegationMaterial(BaseModel):
    """固定一次交付使用的正式结果，不含执行客户端或完整工具正文。"""
    model_config = ConfigDict(extra="forbid")
    investigation_id: str
    question: str
    outcome: Literal["COMPLETED", "CANCELLED"]
    observations: list[dict]
    result_ids: list[str]
    execution_statuses: list[dict]


async def enqueue(session, turn_id):
    # 它负责把调查委派可靠登记到数据库，此时还没有执行调查，也没有直接发送 Celery 消息。
    identity = chat.stable_id("delegation-", turn_id)
    row = await session.get(DelegationRow, identity)
    if row is None:
        session.add(DelegationRow(delegation_id=identity, turn_id=turn_id))
        await session.flush()
    return identity


async def due(sessions, *, limit=100):
    async with sessions() as session:
        return list(await session.scalars(select(DelegationRow.delegation_id).where(
            DelegationRow.phase.in_(("RUN", "REPORT")), DelegationRow.available_at <= func.now(),
            (DelegationRow.lease_until.is_(None)) | (DelegationRow.lease_until <= func.now()))
            .order_by(DelegationRow.available_at).limit(limit)))


async def claim(sessions, identity, *, concurrency, lease_seconds):
    # 领取串行化，跨 Celery 进程实施总并发上限；事务结束后不继续持锁。
    async with sessions.begin() as session:
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('chat-delegation-claim',0))"))
        now = await session.scalar(select(func.clock_timestamp()))
        row = await session.get(DelegationRow, identity, with_for_update=True)
        if row is None or row.phase not in {"RUN", "REPORT"} or row.available_at > now:
            return None
        if row.lease_until is not None and row.lease_until > now:
            return None
        if row.phase == "REPORT" and row.report_attempts >= 3:
            row.phase, row.error, row.lease_until = "REPORT_FAILED", "REPORT_ATTEMPTS_EXHAUSTED", None
            return None
        count = await session.scalar(select(func.count()).select_from(DelegationRow).where(
            DelegationRow.lease_until > now))
        if count >= concurrency:
            return None
        row.generation += 1
        row.lease_until = now + timedelta(seconds=lease_seconds)
        if row.phase == "REPORT":
            row.report_attempts += 1
        else:
            row.run_attempts += 1
            row.resume_requested = False
        return row.generation, row.phase


async def owned(session, identity, generation):
    row = await session.get(DelegationRow, identity, with_for_update=True)
    now = await session.scalar(select(func.clock_timestamp()))
    if row is None or row.generation != generation or row.lease_until is None or row.lease_until <= now:
        raise RecoveryFencedError("后台领取已经失效，拒绝旧工作者提交")
    return row


async def association(session, row):
    turn = await session.get(ChatTurnRow, row.turn_id)
    decision = await session.get(EntryDecisionRow, row.turn_id)
    from .action_repository import investigation_question, read_decision
    saved = read_decision(decision, turn)
    if saved.name != "start_investigation" or decision.confirmed is not True or decision.status != "SUCCEEDED":
        raise chat.ChatConflictError("委派必须关联已接受的调查请求")
    if row.continuation_id:
        from risk_platform.workflow.persistence.models import TaskControlRow
        from risk_platform.workflow.persistence import repository as ledger
        from risk_platform.workflow.task_control import TaskDecision
        grant = ledger._read(await session.get(TaskControlRow, row.continuation_id), TaskDecision)
        if grant.kind != "CONTINUE" or grant.investigation_id != decision.investigation_id or grant.actor_id != turn.actor_id:
            raise chat.ChatConflictError("继续委派的授权与原案件不一致")
        question = grant.reason
    else:
        question = await investigation_question(session, turn, saved.arguments)
    return turn.actor_id, turn.conversation_id, decision.investigation_id, question


async def request_resume(session, case_id):
    """批准事实与唤醒可在同一事务提交；也供显式恢复入口复用。"""
    row = await session.scalar(select(DelegationRow).join(EntryDecisionRow,
        EntryDecisionRow.turn_id == DelegationRow.turn_id).where(
        EntryDecisionRow.investigation_id == case_id,
        DelegationRow.phase.in_(("RUN", "WAITING_APPROVAL", "WAITING_VERIFICATION", "FAILED"))).with_for_update())
    if row is not None:
        if row.phase == "RUN":
            row.resume_requested = True
        elif row.phase in {"WAITING_APPROVAL", "WAITING_VERIFICATION", "FAILED"}:
            row.phase, row.error, row.run_attempts, row.available_at = "RUN", None, 0, func.now()
    return row

# 如何领取工作、续租、调用原 Runner，最后转入回报阶段
# 领取工作
#     ↓
# 启动续租，核对正式关联
#     ↓
#     ├─ RUN：调用原 Runner → 固定结果材料 → REPORT
#     │
#     └─ REPORT：解释固定材料 → 原子保存回报 → DONE
#     ↓
# 停止续租
async def process(sessions, identity, *, services_for, concurrency=4, lease_seconds=60):
    """处理一个委派 ID：本次运行调查，或根据已保存的材料生成回报。

    先用数据库领取，services_for 再按阶段准备依赖；identity 是委派 ID。
    RUN 完成后只保存材料并转为 REPORT，下一次扫描投递才生成回报。
    """
    if concurrency < 1 or lease_seconds < 3:
        raise ValueError("后台并发与领取期限不合法")
    # 1．原子领取：检查是否到处理时间、是否已被领取，以及总并发是否达到上限。
    acquired = await claim(sessions, identity, concurrency=concurrency, lease_seconds=lease_seconds)
    if acquired is None:
        return
    # generation 是本次领取的代次；后面每次提交都用它拒绝过期工作者。
    generation, phase = acquired

    async def control(before_step=False):
        # 传给 Runner 的检查函数：始终核对领取权，只在开始后续步骤前响应取消。
        # 已完成外部操作的结果仍需保存，不能因为取消就丢掉真实执行事实。
        async with sessions.begin() as session:
            row = await owned(session, identity, generation)
            if before_step and row.cancel_requested:
                raise DelegationCancelled()

    async def heartbeat():
        # 默认领取有效期 60 秒，每 20 秒续租；每次只打开一个短事务。
        while True:
            await asyncio.sleep(lease_seconds / 3)
            async with sessions.begin() as session:
                row = await owned(session, identity, generation)
                row.lease_until = await session.scalar(select(func.clock_timestamp())) + timedelta(seconds=lease_seconds)

    # 续租与下面的调查／模型等待并行运行，不需要等调查结束才续租。
    pulse = asyncio.create_task(heartbeat())
    case_id = None
    services_ready = False
    try:
        # 领取后先读取正式关联，资源初始化失败也能结算这次尝试。
        async with sessions.begin() as session:
            row = await owned(session, identity, generation)
            actor, conversation_id, case_id, question = await association(session, row)
            material = DelegationMaterial.model_validate_json(row.material) if row.material else None
            if material is not None and input_digest(material) != row.material_digest:
                raise chat.ChatConflictError("回报材料摘要不一致")
        # 初始化期间心跳已经运行；未领取到工作的重复消息不会走到这里。
        async with services_for(phase) as services:
            services_ready = True
            chat.authorize(services.authorize_conversation, actor, "chat:read", conversation_id)
            if phase == "RUN":
                try:
                    result = await services._run_case(actor, case_id, control=control)
                    if result.get("status") in {"WAITING_APPROVAL", "WAITING_VERIFICATION"}:
                        async with sessions.begin() as session:
                            row = await owned(session, identity, generation)
                            # 批准可能先于暂停提交；已保存的唤醒不能被暂停覆盖。
                            row.phase = "RUN" if row.resume_requested or row.cancel_requested else result["status"]
                            row.resume_requested, row.lease_until = False, None
                        return
                    outcome = "COMPLETED"
                except DelegationCancelled:
                    outcome = "CANCELLED"  # 停止后续工作，已提交事实仍保留。
                material = await services.delegation_material(actor, case_id, question, outcome)
                async with sessions.begin() as session:
                    row = await owned(session, identity, generation)
                    row.material, row.material_digest = canonical_json(material), input_digest(material)
                    row.phase, row.lease_until, row.error = "REPORT", None, None
            else:
                async with sessions() as session:
                    await services.authorize_delegation_sources(session, actor, case_id, material)
                await services.authorize_delegation_remote(actor, case_id, material)
                async with asyncio.timeout(services.timeout_seconds):
                    answer = await services.chat_agent.explain_delegation(material)
                # 网络等待在领取行锁之外，心跳可以正常续租。
                await services.authorize_delegation_remote(actor, case_id, material)
                async with sessions.begin() as session:
                    row = await owned(session, identity, generation)
                    chat.authorize(services.authorize_conversation, actor, "chat:read", conversation_id)
                    await services.authorize_delegation_sources(session, actor, case_id, material)
                    session.add(DelegationReportRow(report_id=chat.stable_id("report-", identity),
                        delegation_id=identity, answer=answer, material_digest=row.material_digest))
                    row.phase, row.lease_until, row.error = "DONE", None, None
    except RecoveryFencedError:
        # 不进入普通失败结算，否则过期工作者可能覆盖新工作者的状态。
        raise
    except Exception as error:
        logger.exception("delegation_delivery_failed", extra={"delegation_id":identity, "phase":phase})
        from httpx import TransportError
        from sqlalchemy.exc import OperationalError
        from risk_platform.workflow.persistence.models import AttemptRow, OperationRow, ControlledActionRow, AcceptedPlanRow, ResultRow
        from risk_platform.workflow.persistence.planning_models import PlanningAttemptRow, PlanningRunRow, PlanningAcceptanceRow
        async with sessions.begin() as session:
            # 以账本证明是否有未核实执行，不能根据异常名称猜测副作用。
            unresolved = False
            if case_id is not None and phase == "RUN":
                execution = select(AttemptRow.attempt_id).join(OperationRow,
                    OperationRow.operation_key == AttemptRow.operation_key).where(
                    OperationRow.investigation_id == case_id, AttemptRow.status.in_(("STARTED", "UNCERTAIN")),
                    ~select(ResultRow.result_id).where(ResultRow.operation_key == OperationRow.operation_key).exists())
                planning = select(PlanningAttemptRow.attempt_id).join(PlanningRunRow,
                    PlanningRunRow.run_id == PlanningAttemptRow.run_id).where(
                    PlanningRunRow.investigation_id == case_id, PlanningAttemptRow.status.in_(("STARTED", "UNCERTAIN")),
                    ~select(PlanningAcceptanceRow.run_id).where(PlanningAcceptanceRow.run_id == PlanningRunRow.run_id).exists())
                actions = select(ControlledActionRow.action_id).join(AcceptedPlanRow,
                    AcceptedPlanRow.plan_id == ControlledActionRow.plan_id).where(
                    AcceptedPlanRow.investigation_id == case_id, ControlledActionRow.status.in_(("EXECUTING", "UNCERTAIN")))
                unresolved = any([await session.scalar(query.exists().select()) for query in (execution, planning, actions)])
            row = await owned(session, identity, generation)
            row.lease_until, row.error = None, type(error).__name__[:128]
            transient = isinstance(error, (ConnectionError, TimeoutError, TransportError, OperationalError))
            if phase == "REPORT":
                retry = (services_ready or transient) and not isinstance(error,
                    (PermissionError, chat.ChatConflictError, ValueError, TypeError, AttributeError))
                row.phase = "REPORT" if retry and row.report_attempts < 3 else "REPORT_FAILED"
                count = row.report_attempts
            else:
                row.phase = "WAITING_VERIFICATION" if unresolved else (
                    "RUN" if transient and row.run_attempts < 3 else "FAILED")
                count = row.run_attempts
            row.available_at = await session.scalar(select(func.clock_timestamp())) + timedelta(seconds=30 * count)
            if phase == "RUN" and row.phase == "WAITING_VERIFICATION" and row.resume_requested:
                # 人工核实也可能先于失败结算完成；消费一次已保存的继续请求。
                row.phase, row.resume_requested, row.available_at = "RUN", False, func.now()
    finally:
        # 成功、暂停或异常都停止续租，并等待心跳任务退出。
        pulse.cancel()
        # 主动取消会抛出 CancelledError；这里只忽略这一种预期异常。
        with suppress(asyncio.CancelledError):
            await pulse


# 用户发送消息
#     ↓
# ChatAgent 提出调查建议
#     ↓
# 用户确认
#     ↓
# execute_entry()
# 登记委派，立即回复“调查已接受”
#     ↓
# Celery 扫描并投递
#     ↓
# process()                          ← 你现在读到这里
#     │
#     ├─ RUN：调用 _run_case()
#     │          ↓
#     │     InvestigationRunner
#     │          ↓
#     │     LangGraph 调查主流程
#     │     规划 → 任务执行 → Observation
#     │          ↑                 │
#     │          └── 需要继续 ─────┘
#     │          ↓
#     │     调查结束，返回 process()
#     │          ↓
#     │     保存材料，改为 REPORT
#     │
#     └─ 下一次 process()，处理 REPORT
#                ↓
#           ChatAgent 生成解释
#                ↓
#           保存回报到原会话
#                ↓
#           页面展示，用户继续追问

"""短事务账本操作。调用方负责 begin/commit；此处从不调用外部 API。"""

from datetime import datetime, timezone

from pydantic import BaseModel, TypeAdapter
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from risk_platform.workflow.contracts import CapabilityType, TaskStatus
from risk_platform.workflow.observation import (
    ObservationDraft, historical_ids, summarize_executions, validate_observation_draft, validate_round_inputs,
)
from .contracts import (
    AcceptedPlan, AttemptStatus, Identity, InvestigationRecord,
    OperationType, RoundRecord, canonical_json, input_digest, operation_key,
)
from .models import AcceptedPlanRow, AttemptRow, InvestigationRow, OperationRow, PlanTaskRow, ResultRow, RoundRow
from .business_inputs import ToolAttemptAttribution, AgentOperationInput
from .recovery_contracts import AgentArtifact


class LedgerConflictError(ValueError):
    """同一身份的内容冲突，或尝试状态不允许当前操作。"""


class LedgerIntegrityError(ValueError):
    """关联记录缺失或账本内容损坏。"""


async def _lock(session: AsyncSession, key: str) -> None:
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                          {"key": f"riskmind:execution-ledger:{key}"})


def _fresh(value: BaseModel):
    # frozen 不会递归冻结列表；写入前重新验证独立副本。
    return type(value).model_validate_json(value.model_dump_json())


def _read(row, contract):
    value = contract.model_validate_json(row.payload)
    if row.schema_version != value.schema_version or row.input_digest != input_digest(value):
        raise LedgerIntegrityError("账本载荷版本或摘要不一致")
    return value


def read_operation(row) -> AgentOperationInput:
    return _read(row, AgentOperationInput)


def read_artifact(row) -> AgentArtifact:
    return _read(row, AgentArtifact)


async def _insert(session, row_type, identity, value, **columns):
    value = _fresh(value)
    await _lock(session, f"record:{row_type.__tablename__}:{identity}")
    existing = await session.get(row_type, identity)
    if existing is not None:
        if existing.payload != canonical_json(value) or existing.input_digest != input_digest(value):
            raise LedgerConflictError("同一记录身份对应不同输入")
        return existing, False
    row = row_type(payload=canonical_json(value), input_digest=input_digest(value), schema_version=value.schema_version, **columns)
    session.add(row)
    await session.flush()
    return row, True


async def register_investigation(session: AsyncSession, value: InvestigationRecord) -> InvestigationRow:
    return (await _insert(session, InvestigationRow, value.investigation_id, value,
                          investigation_id=value.investigation_id))[0]


async def register_round(session: AsyncSession, value: RoundRecord) -> RoundRow:
    return (await _insert(session, RoundRow, value.round_id, value, round_id=value.round_id,
                          investigation_id=value.investigation_id, round_number=value.round_number))[0]


async def accept_plan(session: AsyncSession, value: AcceptedPlan) -> AcceptedPlanRow:
    value = _fresh(value)
    await _lock(session, f"record:{AcceptedPlanRow.__tablename__}:{value.plan_id}")
    if await session.get(AcceptedPlanRow, value.plan_id) is None:
        from risk_platform.execution.tools import validate_task_conflicts
        from risk_platform.workflow.subagent_history import validate_resume
        validate_task_conflicts(value.plan.tasks)
        for task in sorted(value.plan.tasks, key=lambda t: t.agent_id):
            await validate_resume(session, task, investigation_id=value.investigation_id, round_id=value.round_id)
    row, created = await _insert(session, AcceptedPlanRow, value.plan_id, value, plan_id=value.plan_id,
                                investigation_id=value.investigation_id, round_id=value.round_id, plan_version=value.plan_version)
    if created:
        for ordinal, task in enumerate(value.plan.tasks):
            session.add(PlanTaskRow(plan_id=value.plan_id, task_id=task.task_id, ordinal=ordinal,
                agent_name=task.agent_name, agent_id=task.agent_id, resume_from=task.resume_from))
        await session.flush()
    return row


async def register_operation(session: AsyncSession, value: AgentOperationInput,
                             *, created_by: str | None = None) -> OperationRow:
    value = _fresh(value)
    plan = await session.get(AcceptedPlanRow, value.plan_id)
    if plan is None or (plan.investigation_id, plan.round_id) != (value.investigation_id, value.round_id):
        raise LedgerIntegrityError("操作必须关联同一调查、轮次下的已接受计划")
    accepted = _read(plan, AcceptedPlan)
    if value.task_id is not None:
        task = await session.get(PlanTaskRow, (value.plan_id, value.task_id))
        if task is None:
            raise LedgerIntegrityError("当前账本操作只支持计划中的正式知识任务")
        formal = next(t for t in accepted.plan.tasks if t.task_id == value.task_id)
        if set(value.tool_limits) - set(formal.agent_definition.tools):
            raise LedgerIntegrityError("步骤工具超出正式执行者定义")
    if value.operation_type in (OperationType.OBSERVATION, OperationType.OBSERVATION_MODEL):
        await _observation_results(session, value)
    key = operation_key(value)
    TypeAdapter(Identity).validate_python(created_by)
    await _lock(session, f"record:{OperationRow.__tablename__}:{key}")
    existing = await session.get(OperationRow, key)
    if existing is not None:
        if read_operation(existing) != value:
            raise LedgerConflictError("同一操作的稳定业务输入冲突")
        return existing
    return (await _insert(session, OperationRow, key, value, operation_key=key,
                          investigation_id=value.investigation_id, round_id=value.round_id,
                          plan_id=value.plan_id, task_id=value.task_id, operation_type=value.operation_type.value,
                          step_id=value.step_id, created_by=created_by))[0]


async def start_attempt(session: AsyncSession, key: str, attempt_id: str, *, retry: bool = False,
                        attribution: ToolAttemptAttribution) -> AttemptRow:
    """必须在外部调用前提交本事务。retry=True 只是显式登记，不执行重试。"""
    TypeAdapter(Identity).validate_python(attempt_id)
    attribution = _fresh(attribution)
    await _lock(session, f"operation:{key}")
    operation_row = await session.get(OperationRow, key)
    if operation_row is None:
        raise LedgerIntegrityError("逻辑操作尚未登记")
    if (attribution.investigation_id, attribution.round_id) != (operation_row.investigation_id, operation_row.round_id):
        raise LedgerIntegrityError("尝试审计身份与操作归属不一致")
    # 全局 attempt 身份也必须串行化，避免同一 ID 被两个不同 operation 争抢。
    await _lock(session, f"attempt:{attempt_id}")
    existing = await session.get(AttemptRow, attempt_id, populate_existing=True)
    if existing is not None:
        if existing.operation_key != key:
            raise LedgerConflictError("尝试身份已经属于其他操作")
        if existing.runtime_payload != canonical_json(attribution):
            raise LedgerConflictError("重复尝试不能替换发起人或运行上下文")
        return existing
    attempts = list((await session.scalars(select(AttemptRow).where(AttemptRow.operation_key == key)
                                           .order_by(AttemptRow.attempt_number)
                                           .execution_options(populate_existing=True))).all())
    if any(a.status == AttemptStatus.STARTED for a in attempts):
        raise LedgerConflictError("已有未结算尝试，不能并发创建另一次尝试")
    if attempts and not retry:
        raise LedgerConflictError("已有尝试历史，再次尝试必须显式声明 retry")
    row = AttemptRow(attempt_id=attempt_id, operation_key=key, attempt_number=len(attempts) + 1,
                     status=AttemptStatus.STARTED.value, actor_id=attribution.actor_id,
                     runtime_payload=canonical_json(attribution), runtime_digest=input_digest(attribution))
    session.add(row)
    await session.flush()
    return row


async def _attempt(session, attempt_id):
    # 不同终态操作在同一行上排队；锁住后刷新 ORM 缓存以免读到旧状态。
    row = await session.scalar(select(AttemptRow).where(AttemptRow.attempt_id == attempt_id)
                               .with_for_update().execution_options(populate_existing=True))
    if row is None:
        raise LedgerIntegrityError("尝试记录不存在")
    return row


async def settle_attempt(session: AsyncSession, attempt_id: str, status: AttemptStatus, *, code: str) -> AttemptRow:
    """人工/后续执行协调器明确结算失败或不确定；不根据超时猜测外部已失败。"""
    status = AttemptStatus(status)
    TypeAdapter(Identity).validate_python(code)
    if status not in (AttemptStatus.FAILED, AttemptStatus.UNCERTAIN):
        raise ValueError("这里只允许结算 FAILED 或 UNCERTAIN，COMMITTED 必须同时保存产物")
    row = await _attempt(session, attempt_id)
    if row.status == status and row.resolution_code == code:
        return row
    if row.status != AttemptStatus.STARTED:
        raise LedgerConflictError("尝试终态不可改写")
    row.status, row.resolution_code = status.value, code
    row.ended_at = max(datetime.now(timezone.utc), row.started_at)
    await session.flush()
    return row


async def prior_executions(session, operation, execution_ids):
    """只接受同案更早轮次中、推进记录所选正式观察实际关联的执行。"""
    from .contracts import RoundProgression
    from .models import RoundProgressionRow
    from .recovery_models import InvestigationRunSelectionRow
    ids = set(execution_ids)
    if not ids:
        return []
    current = _read(await session.get(RoundRow, operation.round_id), RoundRecord)
    if current.investigation_id != operation.investigation_id:
        raise LedgerIntegrityError("观察轮次不属于本案")
    rows = await session.execute(select(ResultRow, OperationRow, RoundRow, RoundProgressionRow)
        .join(OperationRow, OperationRow.operation_key == ResultRow.operation_key)
        .join(RoundRow, RoundRow.round_id == OperationRow.round_id)
        .join(RoundProgressionRow, RoundProgressionRow.source_round_id == RoundRow.round_id)
        .where(ResultRow.execution_id.in_(ids), OperationRow.investigation_id == operation.investigation_id,
               RoundRow.round_number < current.round_number))
    sources = {}
    approved = {}
    for row, stage, round_row, progression in rows:
        origin = read_operation(stage)
        prior = _read(round_row, RoundRecord)
        link = _read(progression, RoundProgression)
        if prior.round_id not in approved:
            chosen = await session.get(ResultRow, link.observation_result_id)
            selected = await session.get(InvestigationRunSelectionRow, (link.source_run_id, chosen.operation_key))
            observed = read_operation(await session.get(OperationRow, chosen.operation_key))
            if (selected is None or selected.result_id != chosen.result_id or
                    observed.operation_type != OperationType.OBSERVATION or
                    observed.round_id != prior.round_id or link.source_round_id != prior.round_id or
                    observed.investigation_id != current.investigation_id or
                    link.investigation_id != current.investigation_id):
                raise LedgerIntegrityError("历史观察不是本案已选正式结果")
            approved[prior.round_id] = observed
        observed = approved[prior.round_id]
        result = read_artifact(row).execution
        if (origin.operation_type != OperationType.TOOL_EXECUTION or origin.plan_id != observed.plan_id
                or origin.round_id != prior.round_id or origin.investigation_id != current.investigation_id
                or result is None or result.task_id != origin.task_id or result.execution_id != row.execution_id
                or result.execution_id not in observed.execution_refs):
            raise LedgerIntegrityError("历史执行与正式任务或观察不符")
        sources[result.execution_id] = (prior, result)
    if sources.keys() != ids:
        raise LedgerIntegrityError("历史执行不在本案已完成轮次范围")
    return list(sources.values())


async def _observation_results(session, operation):
    """解释引用只能指向同计划已提交的结果，且按正式任务顺序一一对应。"""
    results = []
    for execution_id in operation.execution_refs:
        row = await session.scalar(select(ResultRow).join(OperationRow, ResultRow.operation_key == OperationRow.operation_key)
                                   .where(ResultRow.execution_id == execution_id, OperationRow.investigation_id == operation.investigation_id))
        if row is None:
            raise LedgerIntegrityError("解释引用的执行结果未提交或不属于本计划")
        artifact = read_artifact(row)
        results.append(artifact.execution)
    plan_row = await session.get(AcceptedPlanRow, operation.plan_id)
    plan = _read(plan_row, AcceptedPlan).plan
    outcomes = []
    for result_id in operation.task_refs:
        row = await session.get(ResultRow, result_id)
        if row is None:
            raise LedgerIntegrityError("解释引用了不存在的任务结果")
        source = read_operation(await session.get(OperationRow, row.operation_key))
        artifact = read_artifact(row)
        if source.plan_id != operation.plan_id or artifact.task_result is None:
            raise LedgerIntegrityError("任务结果不属于当前计划")
        outcomes.append(artifact.task_result)
    if [r.task_id for r in outcomes] != [t.task_id for t in plan.tasks]:
        raise LedgerIntegrityError("解释必须覆盖且仅覆盖所有正式任务")
    if tuple(dict.fromkeys(e for r in outcomes for e in r.execution_refs)) != operation.execution_refs:
        raise LedgerIntegrityError("解释工具事实与任务结果引用不一致")
    for task, outcome in zip(plan.tasks, outcomes, strict=True):
        task.status = TaskStatus(outcome.status)
    validate_round_inputs(plan, results, agent_results=outcomes)
    return results


async def referenced_execution_results(session, task, *, investigation_id):
    """工具参数只能引用本案正式选定的不可变结果；数据权限由授权入口核验。"""
    from .recovery_models import InvestigationRunSelectionRow
    results = {}
    for ref in (task.agent_arguments or {}).get("execution_refs", ()):
        row = await session.scalar(select(ResultRow).join(OperationRow,
            ResultRow.operation_key == OperationRow.operation_key).where(
            ResultRow.execution_id == ref, OperationRow.investigation_id == investigation_id))
        if row is None or await session.scalar(select(InvestigationRunSelectionRow.result_id).where(
                InvestigationRunSelectionRow.result_id == row.result_id).limit(1)) is None:
            raise ValueError("引用结果不存在、不属于本案或尚未正式选定")
        result = read_artifact(row).execution
        if result is None:
            raise LedgerIntegrityError("执行引用没有工具结果")
        results[ref] = result
    return results


async def task_execution_results(session, operation, *, inherited_results=None):
    """任务证据只允许本任务结果和固定续接链中的正式证据。"""
    # 授权入口传入本次已核验的来源；独立账本校验仍自行核对正式续接关系。
    inherited = set(inherited_results or ())
    if inherited_results is None:
        plan = _read(await session.get(AcceptedPlanRow, operation.plan_id), AcceptedPlan).plan
        task = next(t for t in plan.tasks if t.task_id == operation.task_id)
        inherited.update(await referenced_execution_results(session, task,
            investigation_id=operation.investigation_id))
        if task.resume_from:
            from risk_platform.workflow.subagent_history import history_chain
            chain = await history_chain(session, task.resume_from, investigation_id=operation.investigation_id)
            if any(t.agent_id != task.agent_id or t.agent_definition != task.agent_definition for t, _, _, _ in chain):
                raise LedgerIntegrityError("证据来源不属于当前实例")
            inherited.update(chain[-1][3].execution_refs)
    results = []
    for ref in operation.execution_refs:
        if inherited_results is not None and ref in inherited_results:
            results.append(inherited_results[ref])
            continue
        row = await session.scalar(select(ResultRow).where(ResultRow.execution_id == ref))
        source = read_operation(await session.get(OperationRow, row.operation_key)) if row else None
        if source is None or source.investigation_id != operation.investigation_id or (
                (source.plan_id, source.task_id) != (operation.plan_id, operation.task_id) and ref not in inherited):
            raise LedgerIntegrityError("任务引用未提交或不属于本实例的工具结果")
        from .recovery_models import InvestigationRunSelectionRow
        if await session.scalar(select(InvestigationRunSelectionRow.result_id).where(
                InvestigationRunSelectionRow.result_id == row.result_id)) is None:
            raise LedgerIntegrityError("工具结果没有被正式运行选定")
        results.append(read_artifact(row).execution)
    return results


async def _validate_artifact(session, operation, artifact):
    if operation.operation_type == OperationType.OBSERVATION_MODEL:
        from risk_platform.workflow.observation import ObservationReply
        ObservationReply.model_validate(artifact.message)
        return
    if operation.operation_type == OperationType.AGENT_CONTEXT:
        from risk_platform.workflow.subagent_context import validate_context
        validate_context(artifact.context)
        if artifact.context["kind"] == "read" and artifact.context["body"].get("execution_id") not in operation.execution_refs:
            raise LedgerIntegrityError("补读产物未关联正式执行来源")
        return
    if operation.operation_type in (OperationType.AGENT_MODEL, OperationType.AGENT_RESULT):
        if not isinstance(artifact, AgentArtifact):
            raise LedgerIntegrityError("子 Agent 步骤必须保存对应版本产物")
        if operation.operation_type == OperationType.AGENT_MODEL:
            from langchain_core.messages import AIMessage
            # 这里保存模型实际返回的原始响应，不把它当成已授权的工具调用。
            # 工具名、数量及参数由子 Agent 执行边界校验，非法响应也需可靠记录以便结算任务。
            AIMessage.model_validate(artifact.message)
        elif artifact.task_result is None or artifact.task_result.task_id != operation.task_id:
            raise LedgerIntegrityError("任务结果与正式任务不一致")
        else:
            outcome = artifact.task_result
            if outcome.status == "CANCELLED":
                from .models import TaskControlRow
                if await session.scalar(select(TaskControlRow.control_id).where(
                        TaskControlRow.plan_id == operation.plan_id, TaskControlRow.task_id == operation.task_id,
                        TaskControlRow.kind == "CANCEL")) is None:
                    raise LedgerIntegrityError("取消终态缺少用户停止决定")
            if outcome.execution_refs != operation.execution_refs:
                raise LedgerIntegrityError("任务结果引用与阶段输入不一致")
            plan = _read(await session.get(AcceptedPlanRow, operation.plan_id), AcceptedPlan).plan
            task = next(t for t in plan.tasks if t.task_id == operation.task_id)
            if outcome.agent_name != task.agent_name:
                raise LedgerIntegrityError("任务结果执行者与正式计划不一致")
            results = await task_execution_results(session, operation)
            validate_observation_draft(ObservationDraft(findings=outcome.findings,
                unresolved_questions=outcome.unresolved_questions, action="STOP", stop_reason=outcome.stop_reason), results)
        return
    if operation.operation_type == OperationType.TOOL_EXECUTION:
        from risk_platform.execution.tools import tool_definition
        result = artifact.execution
        if (result is None or result.task_id != operation.task_id or result.capability != operation.capability
                or result.tool_name != operation.tool_name):
            raise LedgerIntegrityError("工具结果与操作身份不一致")
        definition = tool_definition(operation.tool_name)
        if result.result_version != definition.result_version:
            raise LedgerIntegrityError("工具结果协议版本不一致")
        request = definition.tool.args_schema.model_validate(operation.candidate_request)
        if result.payload is not None:
            payload = definition.result_model.model_validate(result.payload)
            definition.validate_result(request, operation.tool_limits[operation.tool_name], payload)
        return
    else:
        observation = artifact.observation
        if observation is None or observation.execution_refs != operation.execution_refs:
            raise LedgerIntegrityError("解释产物的执行引用与输入不一致")
        results = await _observation_results(session, operation)
        summaries, _ = summarize_executions(results)
        if observation.execution_summaries != summaries:
            raise LedgerIntegrityError("解释系统摘要与真实执行记录不一致")
        if observation.status == "SUCCEEDED":
            historical = await prior_executions(session, operation, historical_ids(observation))
            validate_observation_draft(ObservationDraft(
                findings=observation.findings, unresolved_questions=observation.unresolved_questions,
                action=observation.action, stop_reason=observation.stop_reason,
            ), [*results, *(result for _, result in historical)])



async def commit_result(session: AsyncSession, attempt_id: str, result_id: str, artifact: AgentArtifact) -> ResultRow:
    """产物与 Attempt.COMMITTED 同事务提交；COMMITTED 不等于业务 SUCCEEDED。"""
    TypeAdapter(Identity).validate_python(result_id)
    artifact = _fresh(artifact)
    attempt = await _attempt(session, attempt_id)
    if attempt.status == AttemptStatus.COMMITTED:
        row = await session.get(ResultRow, attempt.result_id)
        if row is None:
            raise LedgerIntegrityError("已提交尝试缺少产物")
        read_artifact(row)
        if row.result_id != result_id or row.payload != canonical_json(artifact):
            raise LedgerConflictError("已提交结果不能替换身份或载荷")
        return row
    if attempt.status != AttemptStatus.STARTED:
        raise LedgerConflictError("已结算尝试不能再提交产物")
    operation = read_operation(await session.get(OperationRow, attempt.operation_key))
    await _validate_artifact(session, operation, artifact)
    row = ResultRow(result_id=result_id, attempt_id=attempt_id, operation_key=attempt.operation_key,
                    execution_id=artifact.execution.execution_id if artifact.execution else None,
                    observation_id=artifact.observation.observation_id if artifact.observation else None,
                    payload=canonical_json(artifact), input_digest=input_digest(artifact), schema_version=artifact.schema_version)
    session.add(row)
    attempt.status, attempt.result_id = AttemptStatus.COMMITTED.value, result_id
    attempt.ended_at = max(datetime.now(timezone.utc), attempt.started_at)
    await session.flush()
    return row


async def inspect_operation(session: AsyncSession, value: AgentOperationInput) -> tuple[tuple[AttemptRow, AgentArtifact | None], ...] | None:
    """None=未登记，空 tuple=已登记未尝试；返回全部历史，不替调用方挑选重试结果。"""
    value = _fresh(value)
    key = operation_key(value)
    row = await session.get(OperationRow, key)
    if row is None:
        return None
    stored = read_operation(row)
    matches = stored == value
    if not matches:
        raise LedgerConflictError("同一逻辑操作的输入摘要冲突")
    history = []
    for attempt in await session.scalars(select(AttemptRow).where(AttemptRow.operation_key == key)
                                         .order_by(AttemptRow.attempt_number).execution_options(populate_existing=True)):
        result = await session.get(ResultRow, attempt.result_id) if attempt.result_id else None
        if (attempt.status == AttemptStatus.COMMITTED) != (result is not None):
            raise LedgerIntegrityError("尝试提交状态与产物不一致")
        history.append((attempt, read_artifact(result) if result else None))
    return tuple(history)

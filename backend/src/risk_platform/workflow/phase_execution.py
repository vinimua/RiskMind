"""阶段持久化适配：构造操作输入、选择正式结果，并执行三段事务协议。"""

import asyncio
import hashlib
import json
import logging
from risk_platform.agents.prompts import OBSERVATION_SYSTEM_PROMPT
from risk_platform.core.case_reference import CASE_REFERENCE_RULE, resolve_case_reference
from risk_platform.execution.tools import tool_definition
from uuid import uuid4
from pydantic import BaseModel
from openai import APITimeoutError
from sqlalchemy import select
from risk_platform.workflow import access
from risk_platform.workflow.persistence import repository as ledger
from risk_platform.workflow.persistence.business_inputs import AgentOperationInput
from risk_platform.workflow.persistence.contracts import OperationType, operation_key
from risk_platform.workflow.persistence.models import ResultRow, OperationRow
from risk_platform.workflow.persistence.recovery_contracts import AgentArtifact
from risk_platform.workflow.persistence.recovery_models import InvestigationRunAttemptRow, InvestigationRunSelectionRow
from risk_platform.workflow.access import authorize_run
from risk_platform.workflow.run_guard import RecoveryBlockedError
from risk_platform.core.token_budget import TOKENIZER_SHA256, ContextBudgetExceeded

logger = logging.getLogger(__name__)


async def model_phase(produce, *, sessions, call, task, step_id, model_name, prompt_digest, limits):
    identity = call.execution.identity
    value = AgentOperationInput(investigation_id=identity.investigation_id, round_id=identity.round_id,
        plan_id=identity.plan_id, task_id=task.task_id, step_id=step_id,
        operation_type=OperationType.AGENT_MODEL, model_name=model_name,
        prompt_version=prompt_digest, tool_limits=limits)

    async def generate():
        return AgentArtifact(message=(await produce()).model_dump(mode="json"))

    from langchain_core.messages import AIMessage
    response = None
    failure = None
    try:
        artifact = await _phase(sessions, call.execution, value, generate, runtime=call.runtime)
        response = AIMessage.model_validate(artifact.message)
    except ContextBudgetExceeded:
        failure = "CONTEXT_BUDGET_EXHAUSTED"
    except (TimeoutError, APITimeoutError):
        failure = "AGENT_REQUEST_TIMEOUT"
    return response, failure


async def context_phase(produce, *, sessions, call, task, step_id, model_name, prompt_digest, execution_refs=()):
    """任务输入及补读先提交再使用；复用阶段鉴权、运行权和恢复协议。"""
    identity = call.execution.identity
    value = AgentOperationInput(investigation_id=identity.investigation_id, round_id=identity.round_id,
        plan_id=identity.plan_id, task_id=task.task_id, step_id=step_id,
        operation_type=OperationType.AGENT_CONTEXT, model_name=model_name, prompt_version=prompt_digest,
        execution_refs=tuple(execution_refs))
    async def generate():
        return AgentArtifact(context=await produce())
    artifact = await _phase(sessions, call.execution, value, generate, runtime=call.runtime)
    return artifact.context


async def task_result_phase(outcome, *, sessions, call, task, step_id, model_name, prompt_digest, execution_refs):
    """任务结果已计算完成；登记、提交和选择在同一事务内生效。"""
    execution, runtime = call.execution, call.runtime
    identity = execution.identity
    value = AgentOperationInput(investigation_id=identity.investigation_id, round_id=identity.round_id,
        plan_id=identity.plan_id, task_id=task.task_id, step_id=step_id,
        operation_type=OperationType.AGENT_RESULT, model_name=model_name,
        prompt_version=prompt_digest, execution_refs=tuple(execution_refs))
    async with sessions.begin() as session:
        await authorize_run(session, runtime)
        await execution.guard.check(session)
        from risk_platform.workflow.task_control import control_id
        from risk_platform.workflow.persistence.models import TaskControlRow
        await ledger._lock(session, f"task-control:{identity.plan_id}:{task.task_id}")
        cancelled = await session.get(TaskControlRow, control_id(identity.plan_id, task.task_id, "CANCEL")) is not None
        if cancelled:
            outcome = outcome.model_copy(update={"status": "CANCELLED", "stop_reason": "USER_CANCELLED"})
        stored = await session.get(OperationRow, operation_key(value))
        if stored is not None and cancelled:
            previous = ledger.read_operation(stored)
            if previous.execution_refs != value.execution_refs:
                raise ledger.LedgerConflictError("任务终态引用变化")
            value = previous
        history = await access.read_operation_history(session, value, context=runtime)
        key = (await ledger.register_operation(session, value, created_by=runtime.actor_id)).operation_key
        selected = await _selection(session, execution, value, history)
        if selected is not None:
            return selected.task_result
        from risk_platform.workflow.persistence.business_inputs import ToolAttemptAttribution
        attempt_id = "attempt-" + uuid4().hex
        attribution = ToolAttemptAttribution(investigation_id=identity.investigation_id,
            round_id=identity.round_id, actor_id=runtime.actor_id, tool_limits={})
        await ledger.start_attempt(session, key, attempt_id, attribution=attribution)
        session.add(InvestigationRunAttemptRow(attempt_id=attempt_id, run_id=identity.run_id,
            generation=execution.guard.generation))
        result = await ledger.commit_result(session, attempt_id, "result-" + uuid4().hex,
            AgentArtifact(task_result=outcome))
        session.add(InvestigationRunSelectionRow(run_id=identity.run_id, operation_key=key,
            result_id=result.result_id, generation=execution.guard.generation))
    return outcome


async def _selection(session, invocation, value, history, *, require=False):
    key = operation_key(value)
    selected = await session.get(InvestigationRunSelectionRow, (invocation.identity.run_id, key))
    committed = [fact for fact in (history or ()) if fact.artifact is not None]
    requested = invocation.policy.selected_attempts.get(key)
    if selected is not None:
        result = await session.get(ResultRow, selected.result_id)
        matches = [fact for fact in committed if result is not None and fact.attempt_id == result.attempt_id]
        if len(matches) != 1 or result.operation_key != key:
            raise ledger.LedgerIntegrityError("已固定的运行产物缺失或关联损坏")
        if requested is not None and requested != matches[0].attempt_id:
            raise ledger.LedgerConflictError("本轮已固定的历史产物不能被重新选择")
        return matches[0].artifact
    if require:
        raise ledger.LedgerIntegrityError("checkpoint 宣称完成，但账本缺少正式产物选择")
    if not committed:
        if requested is not None:
            raise RecoveryBlockedError("指定的尝试尚无已提交结果")
        return None
    matches = [fact for fact in committed if fact.attempt_id == requested] if requested else committed
    if len(matches) != 1:
        raise RecoveryBlockedError("存在多份已提交结果，需要显式选择；不自动取最新成功")
    fact = matches[0]
    row = await session.scalar(select(ResultRow).where(ResultRow.attempt_id == fact.attempt_id))
    session.add(InvestigationRunSelectionRow(run_id=invocation.identity.run_id, operation_key=key,
                                            result_id=row.result_id, generation=invocation.guard.generation))
    await session.flush()
    return fact.artifact


async def _phase(sessions, invocation, value, produce, *, runtime, recover=None, action_id=None, admission=None):
    """执行或复用一个阶段：先查历史，再登记尝试，最后原子提交结果。

    sessions 是数据库会话工厂；runtime 携带可信身份；invocation 只携带恢复策略和运行锁检查器；
    value 是该逻辑操作的稳定业务输入；produce 是真正完成阶段工作的异步函数。
    例如 produce 可以生成 Query、检索知识或生成 Observation，本函数负责其账本边界。

    三个短事务之间不持有前一事务的行锁，但外层 _claim 的会话级运行锁仍然持有。
    sessions.begin() 正常退出时提交，异常退出时回滚；flush() 本身不代表提交。
    """
    await invocation.guard.before_step()
    # 事务 1：登记/核对操作，优先复用正式结果，否则结算旧运行留下的不确定尝试。
    async with sessions.begin() as session:
        # 恢复也要重新鉴权；曾经有权限，不代表当前仍有权读取和继续执行。
        await authorize_run(session, runtime)
        # 检查持锁连接和 generation，防止失去执行权的旧运行继续修改账本。
        await invocation.guard.check(session)
        # 已选定结果保持其原模型与提示词归属，恢复不得冒充新模型重做。
        key = operation_key(value)
        selected = await session.get(InvestigationRunSelectionRow, (invocation.identity.run_id, key))
        if selected is not None:
            stored = await session.get(OperationRow, key)
            if stored is None:
                raise ledger.LedgerIntegrityError("已选结果缺少阶段输入")
            historical = ledger.read_operation(stored)
            fields = set() if value.operation_type == OperationType.OBSERVATION_MODEL else {"model_name", "prompt_version"}
            if historical.model_dump(exclude=fields) != value.model_dump(exclude=fields):
                raise ledger.LedgerConflictError("阶段业务输入变化，不能复用历史结果")
            history = await access.read_operation_history(session, historical, context=runtime)
            return await _selection(session, invocation, historical, history, require=True)
        # 尚未固定结果的同一操作必须保持输入一致，禁止在未知尝试后静默切换协议。
        history = await access.read_operation_history(session, value, context=runtime)
        if any(fact.resolution_code == "AGENT_REQUEST_TIMEOUT" for fact in history or ()):
            raise TimeoutError("已保存的模型请求超时，继续结算任务而非重复请求")
        if any(fact.resolution_code == "CONTEXT_BUDGET_EXHAUSTED" for fact in history or ()):
            raise ContextBudgetExceeded("已保存的模型输入超限，停止重复调用")
        key = (await ledger.register_operation(session, value, created_by=runtime.actor_id)).operation_key
        # 返回本轮已固定的结果，或选择唯一/显式指定的已提交结果；不擅自取“最新成功”。
        artifact = await _selection(session, invocation, value, history)
        if artifact is not None:
            # return 也会先退出事务上下文，提交结果选择，再返回；不会调用 produce。
            return artifact
        for fact in history or ():
            if fact.status == "STARTED":
                binding = await session.get(InvestigationRunAttemptRow, fact.attempt_id)
                # 只能接管属于同一个 run、且 generation 更小的旧尝试。
                # 无归属或并非旧运行的 STARTED，不能凭“没结果”就认定它已中断。
                if (binding is None or binding.run_id != invocation.identity.run_id
                        or binding.generation >= invocation.guard.generation):
                    raise RecoveryBlockedError("未结算尝试不属于已退出的旧运行，不能自动接管")
                # 只知道没有可靠保存结果，不知道外部调用是否完成，所以记 UNCERTAIN。
                await ledger.settle_attempt(session, fact.attempt_id, "UNCERTAIN", code="PREVIOUS_RUN_INTERRUPTED")
        # 结算不确定必须先可靠提交，即使默认策略阻止继续也保留真实历史。
    from contextlib import nullcontext
    async with admission() if admission is not None else nullcontext():
        # 事务 2：按显式策略决定能否重试，并在调用外部服务前提交新的 STARTED。
        await invocation.guard.before_step()
        async with sessions.begin() as session:
            await authorize_run(session, runtime)
            await invocation.guard.check(session)
            # 使用本事务重新读取的历史，包含事务 1 刚提交的 UNCERTAIN。
            history = await access.read_operation_history(session, value, context=runtime)
            if value.task_id is not None:
                from risk_platform.workflow.task_control import require_active
                # 不确定写操作仍须进入核实；执行器会阻止取消后的重新写入。
                if not (recover is not None and history):
                    await require_active(session, value.plan_id, value.task_id)
            if any(fact.status == "UNCERTAIN" for fact in history or ()) and not invocation.policy.retry_uncertain and recover is None:
                raise RecoveryBlockedError("存在不确定尝试，当前策略不允许再次调用外部服务")
            if any(fact.status == "FAILED" for fact in history or ()) and not invocation.policy.retry_failed_attempts:
                raise RecoveryBlockedError("存在失败尝试，当前策略不允许重试")
            # 重试创建新 Attempt，不覆盖旧尝试；有历史时显式走 repository 的重试检查。
            attempt_id = "attempt-" + uuid4().hex
            from risk_platform.workflow.persistence.business_inputs import ToolAttemptAttribution
            attribution = ToolAttemptAttribution(investigation_id=value.investigation_id, round_id=value.round_id,
                actor_id=runtime.actor_id, tool_limits=value.tool_limits)
            await ledger.start_attempt(session, key, attempt_id, attribution=attribution, retry=bool(history))
            # 记录此次尝试由哪个 run / generation 发起，供下次恢复判断归属。
            session.add(InvestigationRunAttemptRow(attempt_id=attempt_id, run_id=invocation.identity.run_id,
                                                  generation=invocation.guard.generation))
            await session.flush()
        # STARTED 与本次 claim 已提交；未知中断不在此伪造 FAILED，也不自动重试。
        # 外部调用放在事务之外：等待模型/检索时，不一直占用上述事务和行锁。
        # 若这里抛错或进程退出，保留 STARTED，后续恢复再判断是否结算 UNCERTAIN。
        try:
            artifact = await (recover() if recover is not None and history else produce())
        except (TimeoutError, APITimeoutError):
            if value.operation_type not in (OperationType.AGENT_MODEL, OperationType.AGENT_CONTEXT, OperationType.OBSERVATION_MODEL):
                raise
            # 模型调用没有业务写入副作用；超时只终止当前任务，恢复时复用失败事实。
            async with sessions.begin() as session:
                await authorize_run(session, runtime)
                await invocation.guard.check(session)
                await ledger.settle_attempt(session, attempt_id, "FAILED", code="AGENT_REQUEST_TIMEOUT")
            raise
        except ContextBudgetExceeded:
            if value.operation_type not in (OperationType.AGENT_MODEL, OperationType.AGENT_CONTEXT, OperationType.OBSERVATION_MODEL):
                raise
            # 明确的输入超限没有业务副作用；保存失败原因，恢复时继续结算 PARTIAL。
            async with sessions.begin() as session:
                await authorize_run(session, runtime)
                await invocation.guard.check(session)
                await ledger.settle_attempt(session, attempt_id, "FAILED", code="CONTEXT_BUDGET_EXHAUSTED")
            raise
    # 事务 3：结果、Attempt.COMMITTED、本轮选定结果一起提交，任一失败则整体回滚。
    async with sessions.begin() as session:
        await authorize_run(session, runtime)
        # 外部调用期间可能已经失去锁或权限，因此返回结果后也必须重新检查。
        await invocation.guard.check(session)
        await access._check_registered_operation(session, value, runtime)
        if artifact.observation is not None:
            from risk_platform.workflow.observation import historical_ids
            await access.authorized_prior_results(session, value, runtime, historical_ids(artifact.observation))
        # COMMITTED 表示结果可靠落库；artifact 内业务状态仍可能是 FAILED / REJECTED。
        result = await ledger.commit_result(session, attempt_id, "result-" + uuid4().hex, artifact)
        if action_id is not None:
            from risk_platform.execution.actions import _audit
            from risk_platform.workflow.persistence.models import ControlledActionRow
            action = await session.get(ControlledActionRow, action_id, with_for_update=True)
            action.result_id = result.result_id
            if action.status not in {"REJECTED", "EXPIRED", "INVALIDATED"}:
                action.status = artifact.execution.status.value
            _audit(session, action, runtime.actor_id, "RESULT_COMMITTED", result_id=result.result_id)
        # 固定本轮采用的结果，之后恢复不能偷偷换成另一份历史产物。
        session.add(InvestigationRunSelectionRow(run_id=invocation.identity.run_id, operation_key=key,
            result_id=result.result_id, generation=invocation.guard.generation))
        await session.flush()
    # 已退出事务 3，提交成功后才把阶段产物交给调用方。
    return artifact

async def tool_phase(produce, *, sessions, call, task_id, step_id, candidate, tool_name, capability, agent_id=None, queue_timeout=None):
    """保存或复用工具结果，可靠返回后才记录完成日志。"""
    execution, runtime = call.execution, call.runtime
    identity = execution.identity
    definition = tool_definition(tool_name)
    if definition.capability != capability:
        raise ValueError("Tool capability differs from the accepted task")
    value = AgentOperationInput(investigation_id=identity.investigation_id, round_id=identity.round_id,
        plan_id=identity.plan_id, task_id=task_id, step_id=step_id, operation_type=OperationType.TOOL_EXECUTION,
        capability=capability.value, tool_name=tool_name,
        candidate_request=candidate.model_dump(mode="json") if isinstance(candidate, BaseModel) else candidate,
        tool_limits={tool_name: definition.stage_limits(runtime)})
    slots = execution.tool_slots
    async def check_waiting():
        from risk_platform.workflow.task_control import require_active
        await execution.guard.before_step()
        async with sessions() as session:
            await require_active(session, identity.plan_id, task_id)

    admission = (lambda: slots.acquire(agent_id or task_id, timeout=queue_timeout,
        check_waiting=check_waiting)) if slots is not None else None
    produced = False
    async def execute_tool():
        nonlocal produced
        produced = True
        # 结果与任务、请求及协议的对应关系由账本提交边界统一校验。
        return AgentArtifact(execution=await produce())
    if definition.approval is not None:
        await execution.guard.before_step()
        from risk_platform.execution.actions import approval_gate, execute_approved
        action = await approval_gate(sessions, call, value, definition)
        async def execute_controlled():
            nonlocal produced
            produced = True
            async with execution.guard.write_lock:
                await execution.guard.before_step()
                return AgentArtifact(execution=await execute_approved(sessions, call, action, definition, produce))
        artifact = await _phase(sessions, execution, value, execute_controlled, runtime=runtime,
            recover=execute_controlled, action_id=action.action_id)
    else:
        artifact = await _phase(sessions, execution, value, execute_tool, runtime=runtime, admission=admission)
    result = artifact.execution
    # 以实际选定的产物为准；本地拒绝和失败不含远端数据，不需要网络才能复用。
    if not produced and result.payload is not None and definition.authorize_reuse is not None:
        from contextlib import nullcontext
        async with admission() if admission is not None else nullcontext():
            async with sessions.begin() as session:
                from risk_platform.workflow.task_control import require_active
                await authorize_run(session, runtime)
                await execution.guard.check(session)
                await require_active(session, identity.plan_id, task_id)
            async with asyncio.timeout(runtime.timeout_seconds):
                await definition.authorize_reuse(runtime)
        # 远端等待期间权限或运行权可能变化，返回数据前重验本地边界。
        async with sessions.begin() as session:
            await authorize_run(session, runtime)
            await execution.guard.check(session)
            access._check_registered_result(result, runtime)
    logger.info("tool_result", extra={
        "operation_key": operation_key(value), "tool_name": value.tool_name,
        "execution_id": result.execution_id, "task_id": result.task_id,
        "execution_status": result.status.value,
        "error_code": result.error.code if result.error else None,
        "retryable": result.error.retryable if result.error else False,
    })
    return result

# ① 构造本轮解释的阶段输入
#    案件、轮次、计划、模型、Prompt 摘要、执行结果 ID
#     ↓
# ② 把 explain() 返回的 Observation 包装为 AgentArtifact
#    交给 _phase() 保存或复用
#     ↓
# ③ 从账本产物中取出 Observation，返回给节点
async def observation_phase(produce, *, sessions, call, model_name, results, agent_results, skill_materials=()):
    """保存或复用 Observation；记忆仍由 _phase 在提交事务中提取。"""
    execution, runtime = call.execution, call.runtime
    identity = execution.identity
    from risk_platform.execution.agent_contracts import AgentResult
    from risk_platform.workflow.persistence.contracts import operation_identity_key
    task_refs = []
    async with sessions() as session:
        await authorize_run(session, runtime)
        for item in agent_results:
            outcome = item if isinstance(item, AgentResult) else AgentResult.model_validate(item)
            key = operation_identity_key(identity.investigation_id, identity.round_id, identity.plan_id,
                outcome.task_id, OperationType.AGENT_RESULT, step_id="result")
            selection = await session.get(InvestigationRunSelectionRow, (identity.run_id, key))
            if selection is None:
                raise ledger.LedgerIntegrityError("解释输入缺少正式任务结果")
            artifact = ledger.read_artifact(await session.get(ResultRow, selection.result_id))
            if artifact.task_result != outcome:
                raise ledger.LedgerIntegrityError("任务总结与正式结果不一致")
            task_refs.append(selection.result_id)
    query = runtime.investigation.planning_input.user_query
    reference = resolve_case_reference(query.query, investigation_id=identity.investigation_id) if query else None
    value = AgentOperationInput(investigation_id=identity.investigation_id, round_id=identity.round_id,
        plan_id=identity.plan_id, step_id="observation", task_refs=tuple(task_refs), operation_type=OperationType.OBSERVATION, model_name=model_name,
        prompt_version=hashlib.sha256((OBSERVATION_SYSTEM_PROMPT + TOKENIZER_SHA256 +
            (CASE_REFERENCE_RULE + json.dumps(reference, sort_keys=True) if reference is not None else "") +
            json.dumps(skill_materials, ensure_ascii=False, sort_keys=True)).encode()).hexdigest(),
        execution_refs=tuple(r.execution_id for r in results))
    async def model_step(index, digest, generate):
        # 补读是对已授权、不可变结果的确定性投影，恢复时用同一请求摘要重放。
        turn = value.model_copy(update=dict(operation_type=OperationType.OBSERVATION_MODEL,
            step_id=f"observe-{index}", prompt_version=digest))
        async def invoke():
            reply = await generate()
            return AgentArtifact(message=reply.model_dump(mode="json"))
        from risk_platform.workflow.observation import ObservationReply
        artifact = await _phase(sessions, execution, turn, invoke, runtime=runtime)
        return ObservationReply.model_validate(artifact.message)

    async def read_prior(execution_id):
        async with sessions() as session:
            await authorize_run(session, runtime)
            await execution.guard.check(session)
            result, = await access.authorized_prior_results(session, value, runtime, {execution_id})
        check = tool_definition(result.tool_name).authorize_reuse
        if check and result.payload is not None:
            from risk_platform.workflow.tool_slots import reauthorize_tool_results
            await reauthorize_tool_results({check}, runtime=runtime, execution=execution,
                                           sessions=sessions, agent_id=None)
            async with sessions() as session:
                await authorize_run(session, runtime)
                await execution.guard.check(session)
                result, = await access.authorized_prior_results(session, value, runtime, {execution_id})
        return result

    async def explain():
        async with sessions() as session:
            if await ledger._observation_results(session, value) != results:
                raise ledger.LedgerIntegrityError("Observation inputs differ from committed executions")
        return AgentArtifact(observation=await produce(model_step, read_prior))

    artifact = await _phase(sessions, execution, value, explain, runtime=runtime, recover=explain)
    return artifact.observation

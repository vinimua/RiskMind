"""子 Agent 续接关联与历史读取；执行事实仍只保存在阶段账本。"""
import json
import asyncio
from dataclasses import replace

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from sqlalchemy import select

from risk_platform.workflow import access
from risk_platform.workflow.persistence import repository as ledger
from risk_platform.workflow.persistence.contracts import AcceptedPlan, RoundRecord
from risk_platform.workflow.persistence.models import AcceptedPlanRow, OperationRow, PlanTaskRow, ResultRow, RoundRow, TaskControlRow
from risk_platform.workflow.persistence.recovery_models import InvestigationRunRow, InvestigationRunSelectionRow
from risk_platform.workflow.observation import project_tool_results

# 检查本地权限、读取历史
#     ↓
# 事务外检查需要远端授权的数据源
#     ↓
# 等待后重新检查本地权限
#     ↓
# 返回历史
async def load_authorized_history(sessions, task, *, runtime):
    """供计划接受与任务执行共用：远端授权在事务外，等待后重验本地权限。"""
    from risk_platform.execution.tools import tool_definition
    async with sessions() as session:
        await access.authorize_run(session, runtime)
        history, results, model = await authorize_history(session, task, runtime=runtime)
    checks = {tool_definition(r.tool_name).authorize_reuse for r in results if r.payload is not None} - {None}
    if not checks:
        return history, results, model
    async with asyncio.timeout(runtime.timeout_seconds):
        for check in checks:
            await check(runtime)
    async with sessions() as session:
        await access.authorize_run(session, runtime)
        return await authorize_history(session, task, runtime=runtime)


async def resumable_agents(session, *, runtime):
    """只提供本案件已结束且尚无后续任务的实例，不把正文塞入规划目录。"""
    from sqlalchemy.orm import aliased
    successor = aliased(PlanTaskRow)
    rows = list(await session.execute(select(PlanTaskRow, ResultRow, AcceptedPlanRow)
        .join(OperationRow, (OperationRow.plan_id == PlanTaskRow.plan_id) &
              (OperationRow.task_id == PlanTaskRow.task_id) & (OperationRow.operation_type == "AGENT_RESULT"))
        .join(AcceptedPlanRow, AcceptedPlanRow.plan_id == PlanTaskRow.plan_id)
        .join(ResultRow, ResultRow.operation_key == OperationRow.operation_key)
        .join(InvestigationRunSelectionRow, InvestigationRunSelectionRow.result_id == ResultRow.result_id)
        .outerjoin(successor, successor.resume_from == ResultRow.result_id)
        .where(OperationRow.investigation_id == runtime.investigation.investigation_id,
               successor.task_id.is_(None))))
    catalogue = []
    for binding, row, plan_row in rows:
        instruction = {}
        outcome = ledger.read_artifact(row).task_result
        if outcome.status == "CANCELLED":
            grant = await session.scalar(select(TaskControlRow).where(TaskControlRow.result_id == row.result_id,
                TaskControlRow.kind == "CONTINUE", TaskControlRow.next_round_id == runtime.round.round_id))
            if grant is None:
                continue
            from .task_control import TaskDecision
            instruction = {"user_authorized_continuation": ledger._read(grant, TaskDecision).reason}
        elif outcome.status not in ("COMPLETED", "PARTIAL"):
            continue
        plan = ledger._read(plan_row, AcceptedPlan)
        task = next(t for t in plan.plan.tasks if t.task_id == binding.task_id)
        catalogue.append(dict(agent_id=binding.agent_id, agent_name=task.agent_name, objective=task.objective,
            status=outcome.status, result_id=row.result_id, agent_definition=task.agent_definition.model_dump(mode="json"),
            agent_materials=list(task.agent_materials), **instruction))
    return catalogue


async def history_chain(session, result_id, *, investigation_id):
    """只沿固定的正式结果回溯，拒绝跨案件、循环及非终态来源。"""
    chain, visited = [], set()
    while result_id is not None:
        if result_id in visited:
            raise ledger.LedgerIntegrityError("子 Agent 续接历史存在循环")
        visited.add(result_id)
        row = await session.get(ResultRow, result_id)
        op_row = await session.get(OperationRow, row.operation_key) if row else None
        if op_row is None or op_row.investigation_id != investigation_id or op_row.operation_type != "AGENT_RESULT":
            raise ledger.LedgerIntegrityError("续接来源不是当前案件的正式任务结果")
        operation = ledger.read_operation(op_row)
        outcome = ledger.read_artifact(row).task_result
        if outcome is None or outcome.status not in ("COMPLETED", "PARTIAL", "CANCELLED"):
            raise ledger.LedgerIntegrityError("只能继续已完成或已提交部分结果的子 Agent")
        if outcome.status == "CANCELLED" and await session.scalar(select(TaskControlRow.control_id).where(
                TaskControlRow.result_id == result_id, TaskControlRow.kind == "CONTINUE")) is None:
            raise ledger.LedgerIntegrityError("用户取消的实例尚未重新授权")
        selections = list(await session.scalars(select(InvestigationRunSelectionRow).where(
            InvestigationRunSelectionRow.result_id == result_id)))
        if len(selections) != 1:
            raise ledger.LedgerIntegrityError("续接来源缺少唯一的正式运行选择")
        plan = ledger._read(await session.get(AcceptedPlanRow, operation.plan_id), AcceptedPlan)
        task = next(t for t in plan.plan.tasks if t.task_id == operation.task_id)
        chain.append((task, operation, selections[0].run_id, outcome))
        result_id = task.resume_from
    return list(reversed(chain))


async def authorize_history(session, task, *, runtime):
    """核对正式关联及当前读取权限，返回账本记录；不投影正文或构造模型消息。"""
    chain = await history_chain(session, task.resume_from,
        investigation_id=runtime.investigation.investigation_id)
    await check_cancelled(session, runtime.investigation.investigation_id)
    history, results, seen = [], [], set()
    for previous, final, run_id, outcome in chain:
        if previous.agent_id != task.agent_id or previous.agent_definition != task.agent_definition:
            raise ledger.LedgerIntegrityError("续接实例或固定定义不一致")
        past = replace(runtime, round=ledger._read(await session.get(RoundRow, final.round_id), RoundRecord))
        await access.authorize_run(session, past)
        plan = ledger._read(await session.get(AcceptedPlanRow, final.plan_id), AcceptedPlan)
        selected = list(await session.execute(select(OperationRow, ResultRow)
            .join(InvestigationRunSelectionRow, InvestigationRunSelectionRow.operation_key == OperationRow.operation_key)
            .join(ResultRow, ResultRow.result_id == InvestigationRunSelectionRow.result_id)
            .where(InvestigationRunSelectionRow.run_id == run_id, OperationRow.plan_id == final.plan_id,
                   OperationRow.task_id == final.task_id, OperationRow.operation_type == "TOOL_EXECUTION")))
        steps = {}
        for op_row, row in selected:
            operation = ledger.read_operation(op_row)
            artifact = ledger.read_artifact(row)
            if artifact.execution is not None:
                access._check_registered_result(artifact.execution, past)
            steps[operation.step_id] = artifact
        for index in range(outcome.model_calls):
            tool = steps.get(f"tool-{index}")
            if tool is not None and tool.execution.execution_id not in seen:
                seen.add(tool.execution.execution_id)
                results.append(tool.execution)
        history.append((previous, plan, outcome, steps))
    return history, results, chain[-1][1].model_name if chain else None


async def latest_context(session, history):
    """先定位已提交摘要，再按边界跳过被覆盖的模型步骤。"""
    from .subagent_context import validate_context
    for previous, plan, _, _ in reversed(history):
        rows = await session.execute(select(OperationRow, ResultRow)
            .join(InvestigationRunSelectionRow, InvestigationRunSelectionRow.operation_key == OperationRow.operation_key)
            .join(ResultRow, ResultRow.result_id == InvestigationRunSelectionRow.result_id)
            .where(OperationRow.plan_id == plan.plan_id, OperationRow.task_id == previous.task_id,
                   OperationRow.operation_type == "AGENT_CONTEXT", (OperationRow.step_id.like("compact-%") | OperationRow.step_id.like("overflow-%"))))
        contexts = [(tuple(map(int, op.step_id.split("-")[1:])), ledger.read_artifact(row).context) for op, row in rows]
        contexts = [(key, value) for key, value in contexts if value["kind"] == "compact"]
        if contexts:
            return validate_context(max(contexts, key=lambda item: item[0])[1])
    return None


async def history_messages(session, history, *, context=None):
    """执行入口才读取模型步骤；一次投影同时产生工具消息与实际可引用范围。"""
    from .subagent_context import mark, summary_message
    messages, shown = ([summary_message(context)] if context else []), {}
    boundary = context["through"] if context else None
    if boundary and boundary["task_id"] not in {entry[0].task_id for entry in history}:
        raise ledger.LedgerIntegrityError("摘要边界不属于当前续接链")
    passed = boundary is None
    for previous, plan, outcome, tools in history:
        if not passed and previous.task_id != boundary["task_id"]:
            continue
        start = boundary["step"] + 1 if not passed else 0
        passed = True
        if start > outcome.model_calls:
            continue
        if start == outcome.model_calls and start > 0:
            # 只查询末步是否为最终回答，不重新加载已覆盖的模型正文。
            from sqlalchemy import func
            from sqlalchemy.dialects.postgresql import JSONB
            final_covered = await session.scalar(select(func.jsonb_array_length(
                ResultRow.payload.cast(JSONB)["message"]["tool_calls"]) == 0)
                .join(InvestigationRunSelectionRow, InvestigationRunSelectionRow.result_id == ResultRow.result_id)
                .join(InvestigationRunRow, InvestigationRunRow.run_id == InvestigationRunSelectionRow.run_id)
                .join(OperationRow, OperationRow.operation_key == ResultRow.operation_key)
                .where(InvestigationRunRow.plan_id == plan.plan_id, OperationRow.plan_id == plan.plan_id,
                    OperationRow.task_id == previous.task_id, OperationRow.operation_type == "AGENT_MODEL",
                    OperationRow.step_id == f"model-{outcome.model_calls-1}"))
            if final_covered is None:
                raise ledger.LedgerIntegrityError("摘要边界对应的末次模型步骤缺失")
            if final_covered:
                continue
        rows = await session.execute(select(OperationRow, ResultRow)
            .join(InvestigationRunSelectionRow, InvestigationRunSelectionRow.operation_key == OperationRow.operation_key)
            .join(InvestigationRunRow, InvestigationRunRow.run_id == InvestigationRunSelectionRow.run_id)
            .join(ResultRow, ResultRow.result_id == InvestigationRunSelectionRow.result_id)
            .where(InvestigationRunRow.plan_id == plan.plan_id, OperationRow.plan_id == plan.plan_id,
                   OperationRow.task_id == previous.task_id,
                   ((OperationRow.operation_type == "AGENT_MODEL") |
                    ((OperationRow.operation_type == "AGENT_CONTEXT") & OperationRow.step_id.like("read-%"))),
                   OperationRow.step_id.not_in([step for i in range(start) for step in (f"model-{i}", f"read-{i}")])))
        models = {ledger.read_operation(op).step_id: ledger.read_artifact(row) for op, row in rows}
        messages.append(mark(HumanMessage(content=json.dumps(dict(task=previous.objective,
            goal=plan.plan.goal, expected_result=previous.expected_result, historical=True,
            method_refs=[{key: m[key] for key in ("name", "resource", "digest")} for m in previous.agent_materials]),
            ensure_ascii=False)), previous.task_id, -1))
        final_response = False
        for index in range(start, outcome.model_calls):
            artifact = models.get(f"model-{index}")
            if artifact is None:
                raise ledger.LedgerIntegrityError("子 Agent 历史缺少已提交模型步骤")
            response = mark(AIMessage.model_validate(artifact.message), previous.task_id, index)
            tool = tools.get(f"tool-{index}")
            if response.tool_calls:
                read = models.get(f"read-{index}")
                if read is not None:
                    if (len(response.tool_calls) != 1 or response.tool_calls[0]["name"] != "read_execution_result"
                            or response.tool_calls[0]["id"] != read.context["call_id"]):
                        raise ledger.LedgerIntegrityError("历史补读请求与结果不配对")
                    body = read.context["body"]
                    messages.extend((response, mark(ToolMessage(tool_call_id=read.context["call_id"],
                        content=json.dumps(body, ensure_ascii=False)), previous.task_id, index)))
                    shown.setdefault(body["execution_id"], set()).update(i["reference_id"] for i in body["items"])
                    continue
                if tool is None:
                    # 预算终止可能发生在提出调用之后；该调用没有执行，不移交给新任务。
                    if index != outcome.model_calls - 1:
                        raise ledger.LedgerIntegrityError("历史中间步骤缺少工具结果")
                    continue
                if len(response.tool_calls) != 1 or tool.execution is None or response.tool_calls[0]["name"] != tool.execution.tool_name:
                    raise ledger.LedgerIntegrityError("历史工具交互不完整")
                content = project_tool_results([tool.execution], max_tokens=5000)[0]
                content["historical"] = True
                shown[tool.execution.execution_id] = {item["reference_id"] for item in content["items"]}
                messages.extend((response, mark(ToolMessage(tool_call_id=response.tool_calls[0]["id"],
                    content=json.dumps(content, ensure_ascii=False)), previous.task_id, index)))
            elif index == outcome.model_calls - 1:
                messages.append(mark(AIMessage(content=json.dumps(outcome.model_dump(mode="json"), ensure_ascii=False)),
                    previous.task_id, index))
                final_response = True
        if not final_response:
            # 系统预算结算没有对应的最终模型回答，此时才补充正式任务结果。
            messages.append(mark(AIMessage(content=json.dumps(outcome.model_dump(mode="json"), ensure_ascii=False)),
                previous.task_id, outcome.model_calls))
    return messages, shown

# 这里会锁定 agent_id 对应的接受操作，数据库还对 resume_from 设置唯一约束。
# 因此两个请求同时尝试：
# T1 → T2
# T1 → T3
# 只能接受其中一个。
async def validate_resume(session, task, *, investigation_id, round_id):
    """接受事务锁定实例，唯一前序结果约束再防止并发分叉。"""
    await ledger._lock(session, "agent:" + task.agent_id)
    # 查询这个实例已经接受过哪些任务
    existing = list(await session.scalars(select(PlanTaskRow).where(PlanTaskRow.agent_id == task.agent_id)))
    # resume_from 指向结果 ID
    if task.resume_from is None:
        if existing:
            raise ledger.LedgerConflictError("新实例身份已被使用")
        return
    chain = await history_chain(session, task.resume_from, investigation_id=investigation_id)
    if chain[-1][3].status == "CANCELLED":
        grant = await session.scalar(select(TaskControlRow).where(TaskControlRow.result_id == task.resume_from,
            TaskControlRow.kind == "CONTINUE", TaskControlRow.next_round_id == round_id))
        if grant is None:
            raise ledger.LedgerConflictError("取消后的继续授权不属于本轮")
    # 取最后一次任务，核对实例和定义
    previous, _, _, _ = chain[-1]
    if previous.agent_id != task.agent_id or previous.agent_definition != task.agent_definition:
        raise ledger.LedgerIntegrityError("续接实例、类型或定义不一致")
    if any(row.resume_from == task.resume_from for row in existing):
        raise ledger.LedgerConflictError("此前结果已有续接任务，不能分叉")
    # 除来源链之外存在已接受任务，说明实例正在执行或已有更新的结果。
    if {(r.plan_id, r.task_id) for r in existing} != {(op.plan_id, op.task_id) for _, op, _, _ in chain}:
        raise ledger.LedgerConflictError("必须从实例最近一次正式结果继续")
    await check_cancelled(session, investigation_id)
# 最后检查用户是否取消了调查
# 全部检查通过后，这个函数返回 None。调用方才会继续保存新计划及任务关联；
# 数据库对 resume_from 的唯一约束再保证一个正式结果最多被续接一次。
async def check_cancelled(session, investigation_id):
    """用户取消属于持久化控制事实，后续任务不能通过新入口绕过。"""
    from risk_platform.conversations.delegation import DelegationRow
    from risk_platform.conversations.models import EntryDecisionRow
    cancelled = await session.scalar(select(DelegationRow.delegation_id).join(
        EntryDecisionRow, EntryDecisionRow.turn_id == DelegationRow.turn_id).where(
            EntryDecisionRow.investigation_id == investigation_id, DelegationRow.cancel_requested.is_(True)))
    if cancelled:
        raise ledger.LedgerConflictError("用户已取消调查，禁止自动续接")

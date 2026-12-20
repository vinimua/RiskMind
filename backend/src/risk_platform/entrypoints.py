"""告警与聊天的应用入口。调查执行统一委托 Runner，不维护第二套图或任务循环。
是应用入口层：接收用户已经表达的意图，协调聊天、案件、调查执行和结果读取。
前端请求
    ↓
api/routes/entrypoints.py
接收 HTTP 参数，取得已认证用户 actor
    ↓
entrypoints.py 中的 EntryServices
检查操作条件，协调数据库、ChatAgent 和 Runner
    ↓
聊天 / 调查工作流 / 工具 / 数据库
"""
import asyncio
import json
import math
from risk_platform.core.observability import trace_chat, tag_chat_turn
from pydantic import AwareDatetime, ConfigDict, Field, TypeAdapter
from sqlalchemy import func, select
from risk_platform.conversations import repository as chat_store
from risk_platform.conversations.contracts import ChatResponse
from risk_platform.conversations.tools import ENTRY_TOOL_NAMES
from risk_platform.memory.contracts import Identity, NonBlank
from risk_platform.memory import personal
from risk_platform.conversations import context as chat_context
from risk_platform.core.token_budget import ContextBudgetExceeded
from risk_platform.workflow.contracts import MonitoringAlert, InitialPlanningInput, UserQuery
from risk_platform.workflow.persistence import repository as ledger
from risk_platform.workflow.persistence.contracts import InvestigationRecord, RoundRecord, AcceptedPlan
from risk_platform.workflow.persistence.contracts import input_digest
from risk_platform.workflow.persistence.models import InvestigationRow, RoundRow, AcceptedPlanRow, ResultRow
from risk_platform.workflow.persistence.recovery_models import InvestigationRunRow, InvestigationRunSelectionRow
from risk_platform.workflow.runtime import InvestigationResource, InvestigationAction
from risk_platform.workflow.access import load_runtime_context
from risk_platform.workflow.invocation import InvestigationInvocation
from risk_platform.workflow.run_guard import RecoveryBlockedError
from risk_platform.execution.tools import tool_definition


class AlertRequest(MonitoringAlert):
    """接收已被监测服务判定的异常；本入口不计算指标或重新定义触发阈值。"""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    alert_id: Identity
    model_id: Identity
    metric: NonBlank = Field(max_length=128)
    symptom: NonBlank = Field(max_length=4000)
    triggered_at: AwareDatetime


class EntryServices:
    """组合入口：身份来自 API 认证；策略、模型、工具工厂由可信应用显式注入。"""
    def __init__(self, *, sessions, runner, chat_agent, tools_for,
                 authorize_resource, authorize_conversation, timeout_seconds=30, entry_tools=ENTRY_TOOL_NAMES):
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be finite and positive")
        self.sessions, self.runner, self.chat_agent = sessions, runner, chat_agent
        self.tools_for = tools_for
        self.authorize_resource = authorize_resource
        self.authorize_conversation = authorize_conversation
        self.timeout_seconds = timeout_seconds
        self.entry_tools = tuple(entry_tools)

    def _planning_source(self, actor, **source):
        value = InitialPlanningInput(**source, available_capabilities=[])
        # tools_for 负责授权与绑定；注册中心负责确认工具真实存在，不补默认能力。
        capabilities = list(dict.fromkeys(
            tool_definition(tool.name).capability for tool in self.tools_for(actor, value)
        ))
        return InitialPlanningInput(**source, available_capabilities=capabilities)

    def _resource_permission(self, actor, action, resource):
        try:
            permitted = self.authorize_resource(actor, action, resource) is True
        except Exception:
            permitted = False
        if not permitted:
            raise PermissionError("当前身份没有案件操作权限")

    async def _create_case(self, actor, case_id, source):
        # Normalize API subclasses to the canonical persisted planning contract.
        source = InitialPlanningInput.model_validate_json(source.model_dump_json())
        model_id = source.monitoring_alert.model_id if source.monitoring_alert else source.user_query.model_id
        round_id = chat_store.stable_id("round-", case_id, 1)
        self._resource_permission(actor, "investigation:create", InvestigationResource(case_id, round_id, model_id))
        async with self.sessions.begin() as session:
            # 创建与重复提交同一案件串行化，避免两名创建者覆盖 created_by。
            await ledger._lock(session, "entry-case:"+case_id)
            existing = await session.get(InvestigationRow, case_id)
            if existing is not None:
                record = ledger._read(existing, InvestigationRecord)
                if record.planning_input != source:
                    raise ledger.LedgerConflictError("同一触发身份对应不同调查输入")
            else:
                await ledger.register_investigation(session, InvestigationRecord(
                    investigation_id=case_id, created_by=actor, planning_input=source))
            await ledger.register_round(session, RoundRecord(investigation_id=case_id, round_id=round_id, round_number=1))
        return case_id

    async def _load_runtime(self, session, actor, case_id, *, execute):
        """根据正式案件记录构建入口运行上下文，不调用模型或执行调查。

        execute=True：绑定工具并检查继续执行权限；False：检查案件读取权限。
        session 由调用方提供，本函数不自行开启或提交事务。
        """
        # 1．按主键取得案件数据库记录；此时尚未完成案件权限检查。
        row = await session.get(InvestigationRow, case_id)
        # 普通调查从首轮检查点恢复；用户重新授权则使用该决定创建的新根轮次。
        # 自动推进的当前轮次仍由检查点和正式后继关系确定。
        entry_round = await session.scalar(select(RoundRow).where(
            RoundRow.investigation_id == case_id, RoundRow.round_number == 1))
        if execute:
            from risk_platform.workflow.persistence.models import TaskControlRow
            continued = await session.scalar(select(RoundRow).join(TaskControlRow,
                TaskControlRow.next_round_id == RoundRow.round_id).where(
                TaskControlRow.investigation_id == case_id, TaskControlRow.kind == "CONTINUE")
                .order_by(RoundRow.round_number.desc()).limit(1))
            if continued is not None:
                entry_round = continued
        # 案件或首轮缺失都无法构建入口上下文；权限是否允许仍由后面判断。
        if row is None or entry_round is None:
            raise chat_store.ChatNotFoundError("案件不可访问")
        # 2．核对已保存载荷的摘要，并解析为正式案件契约；这不是用户授权检查。

#   两个参数分别是：
# - row：刚从数据库查到的记录。
# - InvestigationRecord：规定案件数据结构的 Pydantic 类，告诉函数“按什么格式读取”。
        record = ledger._read(row, InvestigationRecord)
        # 3．执行时，根据当前用户和正式调查输入绑定工具及其依赖。
        # 条件表达式：execute 为真才调用 tools_for；只读时使用空元组，不绑定工具。
        tools = tuple(self.tools_for(actor, record.planning_input)) if execute else ()
        # 4．构建 Runtime，并检查案件／轮次关联、目标操作权限及工具绑定。
        # authorize_resource 传入的是服务端授权函数，供检查调用，不是授权结果。
        # 返回值供 Runner 或读取入口使用，不是模型输入，也不表示已取得运行锁。
        return await load_runtime_context(session, investigation_id=case_id, round_id=entry_round.round_id,
            actor_id=actor, tools=tools, authorize_resource=self.authorize_resource,
            action=InvestigationAction.CONTINUE if execute else InvestigationAction.READ,
            timeout_seconds=self.timeout_seconds)

    async def _runtime(self, actor, case_id, *, execute):
        async with self.sessions() as session:
            return await self._load_runtime(session, actor, case_id, execute=execute)

    async def _run_case(self, actor, case_id, *, control=None):
        runtime = await self._runtime(actor, case_id, execute=True)
        return await self.runner.ainvoke(context=InvestigationInvocation(runtime=runtime), control=control)

    async def inspect_action(self, action_id, *, actor):
        from risk_platform.execution import actions
        from dataclasses import replace
        from risk_platform.workflow.persistence.models import ControlledActionRow
        from risk_platform.workflow.runtime import check_runtime
        async with self.sessions() as session:
            row = await session.get(ControlledActionRow, action_id)
            if row is None:
                raise chat_store.ChatNotFoundError("Action not found")
            case_id = actions._body(row)["investigation_id"]
        runtime = await self._runtime(actor, case_id, execute=False)
        runtime = replace(runtime, tools=tuple(self.tools_for(actor, runtime.investigation.planning_input)))
        check_runtime(runtime, InvestigationAction.READ)
        return await actions.inspect(self.sessions, action_id, runtime=runtime)

    async def confirm_action(self, action_id, decision, *, actor):
        from risk_platform.execution import actions
        from risk_platform.conversations.delegation import request_resume
        view = await actions.decide(self.sessions, action_id, actor=actor, authorize=self.authorize_resource,
            digest=decision.digest, approved=decision.approved, on_decision=request_resume)
        # 批准者只授予批准事实；原申请者仍必须有当前执行权限。
        return await self.resume_investigation(view["investigation_id"], actor=view["requested_by"])

    async def resolve_action(self, action_id, resolution, *, actor):
        from risk_platform.execution import actions
        from risk_platform.conversations.delegation import request_resume
        view = await actions.resolve(self.sessions, action_id, actor=actor,
            authorize=self.authorize_resource, resolution=resolution, on_decision=request_resume)
        return await self.resume_investigation(view["investigation_id"], actor=view["requested_by"])

    async def resume_investigation(self, case_id, *, actor):
        await self._runtime(actor, case_id, execute=True)
        from risk_platform.conversations.delegation import request_resume
        async with self.sessions.begin() as session:
            row = await request_resume(session, case_id)
            if row is not None:
                return {"delegation_id":row.delegation_id, "status":row.phase, "investigation_id":case_id}
        return await self._run_case(actor, case_id)

    async def control_task(self, case_id, plan_id, task_id, *, actor, kind, reason):
        from risk_platform.workflow.task_control import decide
        runtime = await self._runtime(actor, case_id, execute=True)
        decision = await decide(self.sessions, runtime, plan_id, task_id, kind=kind, reason=reason)
        if isinstance(decision, dict):
            return decision
        try:
            result = await self.resume_investigation(case_id, actor=actor)
        except RecoveryBlockedError:
            if kind != "CANCEL":
                raise
            result = {"status": "STOP_REQUESTED", "investigation_id": case_id}
        return {"control": decision.model_dump(mode="json"), "execution": result}

    async def investigation_tasks(self, case_id, *, actor):
        from dataclasses import replace
        from risk_platform.workflow.runtime import check_runtime
        from risk_platform.workflow.persistence.models import PlanTaskRow, OperationRow, TaskControlRow, ControlledActionRow, AttemptRow
        from risk_platform.workflow.task_control import control_id
        async with self.sessions() as session:
            runtime = await self._load_runtime(session, actor, case_id, execute=False)
            rows = list(await session.execute(select(PlanTaskRow, RoundRow).select_from(PlanTaskRow).join(AcceptedPlanRow,
                AcceptedPlanRow.plan_id == PlanTaskRow.plan_id).join(RoundRow,
                RoundRow.round_id == AcceptedPlanRow.round_id).where(AcceptedPlanRow.investigation_id == case_id)
                .order_by(AcceptedPlanRow.created_at, PlanTaskRow.ordinal)))
            items = []
            checked_rounds = {runtime.round.round_id}
            for task, round_row in rows:
                if round_row.round_id not in checked_rounds:
                    check_runtime(replace(runtime, round=ledger._read(round_row, RoundRecord)), InvestigationAction.READ)
                    checked_rounds.add(round_row.round_id)
                result = await session.scalar(select(ResultRow).join(InvestigationRunSelectionRow,
                    InvestigationRunSelectionRow.result_id == ResultRow.result_id).join(OperationRow,
                    OperationRow.operation_key == ResultRow.operation_key).where(OperationRow.plan_id == task.plan_id,
                        OperationRow.task_id == task.task_id, OperationRow.operation_type == "AGENT_RESULT"))
                stopped = await session.get(TaskControlRow, control_id(task.plan_id, task.task_id, "CANCEL"))
                status = "STOP_REQUESTED" if stopped else "PENDING"
                outcome = None
                if result is not None:
                    outcome = ledger.read_artifact(result).task_result
                    status = outcome.status
                elif not stopped:
                    pending = await session.scalar(select(ControlledActionRow.status).where(
                        ControlledActionRow.plan_id == task.plan_id, ControlledActionRow.task_id == task.task_id,
                        ControlledActionRow.status.in_(("PENDING_CONFIRMATION", "EXECUTING", "UNCERTAIN"))))
                    if pending:
                        status = "WAITING_APPROVAL" if pending == "PENDING_CONFIRMATION" else "WAITING_VERIFICATION"
                    elif await session.scalar(select(AttemptRow.attempt_id).join(OperationRow,
                            OperationRow.operation_key == AttemptRow.operation_key).where(
                            OperationRow.plan_id == task.plan_id, OperationRow.task_id == task.task_id).limit(1)):
                        status = "RUNNING"
                summaries = await session.scalars(select(ResultRow).join(InvestigationRunSelectionRow,
                    InvestigationRunSelectionRow.result_id == ResultRow.result_id).join(OperationRow,
                    OperationRow.operation_key == ResultRow.operation_key).where(OperationRow.plan_id == task.plan_id,
                    OperationRow.task_id == task.task_id, OperationRow.operation_type == "AGENT_CONTEXT",
                    (OperationRow.step_id.like("compact-%") | OperationRow.step_id.like("overflow-%"))).distinct())
                items.append(dict(plan_id=task.plan_id, task_id=task.task_id, agent_id=task.agent_id,
                    agent_name=task.agent_name, status=status, result_id=result.result_id if result else None,
                    stop_reason=outcome.stop_reason if outcome else None,
                    committed_summaries=sum(ledger.read_artifact(row).context["kind"] == "compact" for row in summaries),
                    task_model_steps=outcome.model_calls if outcome else None,
                    budget_tokens_used=outcome.tokens_used if outcome else None))
            return items

    async def authorize_delegation_sources(self, session, actor, case_id, material):
        """案件读取权与每个工具的数据范围分开检查，包括回报保存后的再次读取。"""
        from dataclasses import replace
        from risk_platform.workflow.persistence.models import OperationRow
        from risk_platform.workflow.access import _check_registered_result
        runtime = await self._load_runtime(session, actor, case_id, execute=False)
        tools = tuple(self.tools_for(actor, runtime.investigation.planning_input))
        rows = (await session.execute(select(ResultRow, OperationRow).join(OperationRow,
            OperationRow.operation_key == ResultRow.operation_key).where(ResultRow.result_id.in_(material.result_ids),
            OperationRow.investigation_id == case_id))).all()
        if {row.result_id for row, _ in rows} != set(material.result_ids):
            raise ledger.LedgerIntegrityError("回报引用缺失或不属于该案件")
        contexts = {}
        seen = {row.result_id for row, _ in rows}
        # 将来源补入同一待检查列表；每个正式产物只处理一次。
        for row, operation in rows:
            artifact = ledger.read_artifact(row)
            if artifact.execution is None:
                # 总结与模型响应同样含有工具数据；授权沿正式关联展开，不能只检查外层案件。
                value = ledger.read_operation(operation)
                dependencies = select(ResultRow, OperationRow).join(OperationRow,
                    OperationRow.operation_key == ResultRow.operation_key).where(
                    OperationRow.investigation_id == case_id, OperationRow.operation_type == "TOOL_EXECUTION")
                inherited = set()
                if artifact.message is not None:
                    plan = ledger._read(await session.get(AcceptedPlanRow, operation.plan_id), AcceptedPlan)
                    task = next(t for t in plan.plan.tasks if t.task_id == operation.task_id)
                    if task.resume_from:
                        from risk_platform.workflow.subagent_history import history_chain
                        chain = await history_chain(session, task.resume_from, investigation_id=case_id)
                        inherited.update(chain[-1][3].execution_refs)
                    dependencies = dependencies.where(((OperationRow.plan_id == operation.plan_id) &
                        (OperationRow.task_id == operation.task_id)) | ResultRow.execution_id.in_(inherited))
                else:
                    dependencies = dependencies.where(ResultRow.execution_id.in_(value.execution_refs))
                for dependency, dependency_operation in (await session.execute(dependencies)).all():
                    if artifact.message is not None and dependency.execution_id not in inherited:
                        # model-N 只见过 tool-0 到 tool-(N-1)，不把后续工具结果算作它的来源。
                        tool_turn = int(dependency_operation.step_id.removeprefix("tool-").split("-", 1)[0])
                        if tool_turn >= int(operation.step_id.removeprefix("model-")):
                            continue
                    if dependency.result_id not in seen:
                        rows.append((dependency, dependency_operation))
                        seen.add(dependency.result_id)
                if artifact.message is None:
                    found = {item.execution_id for item, op in rows}
                    if not set(value.execution_refs) <= found:
                        raise ledger.LedgerIntegrityError("总结依赖的正式执行记录缺失")
                continue
            if operation.round_id not in contexts:
                round_row = await session.get(RoundRow, operation.round_id)
                contexts[operation.round_id] = replace(runtime, round=ledger._read(round_row, RoundRecord), tools=tools)
                from risk_platform.workflow.runtime import check_runtime
                check_runtime(contexts[operation.round_id], InvestigationAction.READ)
            _check_registered_result(artifact.execution, contexts[operation.round_id])
            # 让后续事务外的远端授权也检查展开后的来源。
            status = dict(tool_name=artifact.execution.tool_name, status=artifact.execution.status.value)
            if not any((item["tool_name"], item["status"]) == (status["tool_name"], status["status"]) for item in material.execution_statuses):
                material.execution_statuses.append(status)

    async def authorize_delegation_remote(self, actor, case_id, material):
        """网络检查单独执行，不持有工作领取行锁。"""
        names = {item["tool_name"] for item in material.execution_statuses if item["status"] == "SUCCEEDED"}
        checks = set(filter(None, (tool_definition(name).authorize_reuse for name in names)))
        if checks:
            from dataclasses import replace
            runtime = await self._runtime(actor, case_id, execute=False)
            runtime = replace(runtime, tools=tuple(self.tools_for(actor, runtime.investigation.planning_input)))
            async with asyncio.timeout(self.timeout_seconds):
                for check in checks:
                    await check(runtime)

    async def _read_delegation_report(self, session, actor, case_id, work, report):
        """列表展示与聊天追问共用固定材料核验和来源授权。"""
        from risk_platform.conversations.delegation import DelegationMaterial
        material = DelegationMaterial.model_validate_json(work.material)
        if input_digest(material) != work.material_digest or report.material_digest != work.material_digest:
            raise ledger.LedgerIntegrityError("回报材料摘要不一致")
        if material.investigation_id != case_id:
            raise ledger.LedgerIntegrityError("回报材料案件关联不一致")
        await self.authorize_delegation_sources(session, actor, case_id, material)
        return dict(role="assistant", report_id=report.report_id, answer=report.answer,
            sources=material.result_ids, created_at=report.created_at), material

    async def delegation_material(self, actor, case_id, question, outcome):
        from risk_platform.conversations.delegation import DelegationMaterial
        async with self.sessions() as session:
            await self._load_runtime(session, actor, case_id, execute=False)
            rows = list(await session.scalars(select(ResultRow).join(InvestigationRunSelectionRow,
                InvestigationRunSelectionRow.result_id == ResultRow.result_id).join(InvestigationRunRow,
                InvestigationRunRow.run_id == InvestigationRunSelectionRow.run_id).where(
                InvestigationRunRow.investigation_id == case_id).order_by(ResultRow.result_id)))
            observations, statuses = [], []
            for row in rows:
                artifact = ledger.read_artifact(row)
                if artifact.observation is not None:
                    observations.append(dict(result_id=row.result_id, observation=artifact.observation.model_dump(mode="json")))
                if artifact.execution is not None:
                    result = artifact.execution
                    statuses.append(dict(result_id=row.result_id, execution_id=result.execution_id,
                        task_id=result.task_id, tool_name=result.tool_name, status=result.status.value))
            value = DelegationMaterial(investigation_id=case_id, question=question, outcome=outcome,
                observations=observations, execution_statuses=statuses, result_ids=[row.result_id for row in rows])
            await self.authorize_delegation_sources(session, actor, case_id, value)
            return value

    async def investigation_report(self, actor, conversation_id, case_id):
        from risk_platform.conversations.delegation import DelegationRow, DelegationReportRow
        from risk_platform.conversations.models import ChatTurnRow, EntryDecisionRow, ConversationRow
        chat_store.authorize(self.authorize_conversation, actor, "chat:read", conversation_id)
        async with self.sessions() as session:
            conversation = await session.get(ConversationRow, conversation_id)
            if conversation is None or conversation.owner_id != actor:
                raise chat_store.ChatNotFoundError("会话不可访问")
            await self._load_runtime(session, actor, case_id, execute=False)
            pair = (await session.execute(select(DelegationRow, DelegationReportRow).join(
                DelegationReportRow, DelegationReportRow.delegation_id == DelegationRow.delegation_id).join(
                ChatTurnRow, ChatTurnRow.turn_id == DelegationRow.turn_id).join(
                EntryDecisionRow, EntryDecisionRow.turn_id == DelegationRow.turn_id).where(
                ChatTurnRow.actor_id == actor, ChatTurnRow.conversation_id == conversation_id,
                EntryDecisionRow.investigation_id == case_id).order_by(
                    DelegationReportRow.created_at.desc(), DelegationReportRow.report_id.desc()).limit(1))).one_or_none()
            if pair is None:
                return None
            work, report = pair
            message, material = await self._read_delegation_report(session, actor, case_id, work, report)
        await self.authorize_delegation_remote(actor, case_id, material)
        async with self.sessions() as session:
            chat_store.authorize(self.authorize_conversation, actor, "chat:read", conversation_id)
            conversation = await session.get(ConversationRow, conversation_id)
            if conversation is None or conversation.owner_id != actor:
                raise chat_store.ChatNotFoundError("会话不可访问")
            await self.authorize_delegation_sources(session, actor, case_id, material)
        return dict(report_id=message["report_id"], investigation_id=case_id, question=material.question,
            answer=message["answer"], result_ids=material.result_ids)

    async def delegations(self, conversation_id, *, actor, after_id="", limit=50):
        """轮询返回独立助手回报，不伪造用户轮次，不进入普通会话摘要。"""
        from risk_platform.conversations.delegation import DelegationRow, DelegationReportRow, association
        from risk_platform.conversations.models import ChatTurnRow, ConversationRow
        chat_store.authorize(self.authorize_conversation, actor, "chat:read", conversation_id)
        async with self.sessions() as session:
            conversation = await session.get(ConversationRow, conversation_id)
            if conversation is None or conversation.owner_id != actor:
                raise chat_store.ChatNotFoundError("会话不可访问")
            rows = list((await session.execute(select(DelegationRow, DelegationReportRow).join(ChatTurnRow,
                ChatTurnRow.turn_id == DelegationRow.turn_id).outerjoin(DelegationReportRow,
                DelegationReportRow.delegation_id == DelegationRow.delegation_id).where(
                ChatTurnRow.conversation_id == conversation_id, DelegationRow.delegation_id > after_id)
                .order_by(DelegationRow.delegation_id).limit(limit))).all())
            values, remote_checks = [], []
            for row, report in rows:
                _, _, case_id, _ = await association(session, row)
                await self._load_runtime(session, actor, case_id, execute=False)
                value = dict(delegation_id=row.delegation_id, investigation_id=case_id,
                    status=row.phase, cancel_requested=row.cancel_requested, error=row.error)
                if report is not None:
                    value["message"], material = await self._read_delegation_report(session, actor, case_id, row, report)
                    remote_checks.append((case_id, material))
                values.append(value)
        for case_id, material in remote_checks:
            await self.authorize_delegation_remote(actor, case_id, material)
        if remote_checks:
            # 所有网络等待完成后统一复核，避免检查后面的回报时漏掉前面已撤销的权限。
            async with self.sessions() as session:
                chat_store.authorize(self.authorize_conversation, actor, "chat:read", conversation_id)
                conversation = await session.get(ConversationRow, conversation_id)
                if conversation is None or conversation.owner_id != actor:
                    raise chat_store.ChatNotFoundError("会话不可访问")
                for case_id, material in remote_checks:
                    await self.authorize_delegation_sources(session, actor, case_id, material)
        return values

    async def update_delegation(self, identity, *, actor, operation):
        from risk_platform.conversations.delegation import DelegationRow, association
        from sqlalchemy import func
        async with self.sessions.begin() as session:
            row = await session.get(DelegationRow, identity, with_for_update=True)
            if row is None:
                raise chat_store.ChatNotFoundError("委派不存在")
            owner, conversation, case_id, _ = await association(session, row)
            if owner != actor:
                raise chat_store.ChatNotFoundError("委派不可访问")
            chat_store.authorize(self.authorize_conversation, actor, "chat:send", conversation)
            await self._load_runtime(session, actor, case_id, execute=operation == "cancel")
            if operation == "cancel":
                if row.phase not in {"REPORT", "REPORT_FAILED", "DONE"}:
                    row.cancel_requested = True
                    if row.phase in {"WAITING_APPROVAL", "WAITING_VERIFICATION"}:
                        row.phase = "RUN"
            elif operation == "retry-report" and row.phase == "REPORT_FAILED":
                row.phase, row.report_attempts, row.available_at, row.error = "REPORT", 0, func.now(), None
            else:
                raise chat_store.ChatConflictError("当前状态不能执行此操作")
            return dict(delegation_id=identity, status=row.phase, cancel_requested=row.cancel_requested)

    async def download_report(self, action_id, *, actor):
        import hashlib
        from risk_platform.execution import report_export
        view = await self.inspect_action(action_id, actor=actor)
        if view["tool_name"] != report_export.ReportExportTool.name or view["status"] != "SUCCEEDED":
            raise ledger.LedgerConflictError("Report is not ready")
        from dataclasses import replace
        from risk_platform.workflow.runtime import check_runtime
        runtime = await self._runtime(actor, view["investigation_id"], execute=False)
        runtime = replace(runtime, tools=tuple(self.tools_for(actor, runtime.investigation.planning_input)))
        check_runtime(runtime, InvestigationAction.READ)
        from risk_platform.execution.actions import _authorize
        _authorize(actor, "action:download", view, self.authorize_resource)
        receipt = report_export.ReportReceipt.model_validate(view["result"]["payload"])
        path = report_export.artifact_path(report_export.binding(runtime).directory, action_id)
        content = await asyncio.to_thread(path.read_bytes)
        _authorize(actor, "action:download", view, self.authorize_resource)
        approved_hash = hashlib.sha256(view["material"]["markdown"].encode()).hexdigest()
        if receipt.artifact_id != action_id or hashlib.sha256(content).hexdigest() != receipt.sha256 or receipt.sha256 != approved_hash:
            raise ledger.LedgerIntegrityError("Report content differs from approved material")
        return content

    async def from_alert(self, request, *, actor):
        actor = TypeAdapter(Identity).validate_python(actor)
        request = AlertRequest.model_validate_json(request.model_dump_json())
        source = self._planning_source(actor, monitoring_alert=request)
        case_id = chat_store.stable_id("case-alert-", request.alert_id)
        await self._create_case(actor, case_id, source)
        result = await self._run_case(actor, case_id)
        return {"investigation_id": case_id, **result}

    async def _progress(self, actor, case_id):
        async with self.sessions() as session:
            latest = await session.scalar(select(RoundRow).where(RoundRow.investigation_id == case_id)
                                          .order_by(RoundRow.round_number.desc()))
            if latest is None:
                raise chat_store.ChatNotFoundError("案件不可访问")
            runtime = await load_runtime_context(session, investigation_id=case_id, round_id=latest.round_id,
                actor_id=actor, authorize_resource=self.authorize_resource, action=InvestigationAction.READ)
            plan = await session.scalar(select(AcceptedPlanRow).where(AcceptedPlanRow.round_id == runtime.round.round_id))
            run = await session.scalar(select(InvestigationRunRow).where(InvestigationRunRow.round_id == runtime.round.round_id))
            statuses, observation = [], "尚未形成"
            if run is not None:
                rows = list(await session.scalars(select(ResultRow).join(InvestigationRunSelectionRow,
                    InvestigationRunSelectionRow.result_id == ResultRow.result_id).where(
                    InvestigationRunSelectionRow.run_id == run.run_id)))
                for row in rows:
                    artifact = ledger.read_artifact(row)
                    if artifact.execution is not None:
                        statuses.append(f"{artifact.execution.task_id}: {artifact.execution.status.value}")
                    if artifact.observation is not None:
                        observation = artifact.observation.status
            # 仅输出进度，不把知识正文或历史 finding 绕过工具范围授权传给聊天。
            from risk_platform.workflow.persistence.models import RoundProgressionRow
            from risk_platform.workflow.persistence.contracts import RoundProgression
            progression = await session.get(RoundProgressionRow, runtime.round.round_id)
            reason = ledger._read(progression, RoundProgression).stop_reason if progression else None
            from risk_platform.workflow.persistence.models import ControlledActionRow
            pending = list(await session.scalars(select(ControlledActionRow).where(
                ControlledActionRow.plan_id == plan.plan_id, ControlledActionRow.result_id.is_(None)))) if plan else []
            awaiting = "；待处理动作：" + "、".join(f"{row.action_id}（{row.status}）" for row in pending) if pending else ""
            return (f"案件 {case_id} 仍为 OPEN。正式计划：{'已接受' if plan else '尚未接受'}；执行状态：{'、'.join(statuses) or '暂无已提交结果'}；本轮解释：{observation}。不表示已确认根因或关闭案件。"
                    + (f"停止原因：{reason}" if reason else "") + awaiting)
    @trace_chat
    async def chat(self, request, *, actor):
        """一次模型决策；查询立即执行，启动调查等待确认。"""
        view = await self.prepare_entry(request, actor=actor)
        if view.status == "READY":
            return await self.execute_entry(view.turn_id, actor=actor)
        return view

    async def confirm_chat(self, turn_id, confirmation, *, actor):
        """确认提交后执行同一次调用；取消不执行。"""
        view = await self.confirm_entry(turn_id, confirmation, actor=actor)
        if view.status == "READY":
            return await self.execute_entry(turn_id, actor=actor)
        return view

    async def prepare_entry(self, request, *, actor):
        from risk_platform.conversations import action_repository as actions
        from risk_platform.conversations.contracts import ChatDraft, ToolInvocation
        from risk_platform.conversations.tools import validate_entry_target, EntryTargetError
        actor = TypeAdapter(Identity).validate_python(actor)
# 同一个 request_id 再次提交时：
# - 输入不同：拒绝。
# - 已有保存结果：返回已有状态。
# - 原模型调用还没有可靠保存：提示处理中，避免重复调用模型。
        async with self.sessions.begin() as session:
            turn, existing = await actions.begin(session, request, actor=actor, authorize=self.authorize_conversation)
            turn_id, conversation_id = turn.turn_id, turn.conversation_id
            tag_chat_turn(conversation_id, turn_id, "ENTRY_DECISION", cached=existing is not None)
            if existing is not None:
                await self._authorize_entry_result(session, actor, existing)
                return existing
        # 模型调用发生在已提交用户消息之后，不持有事务或行锁。
        try:
            compaction_budget = {"remaining":8, "tokens_remaining":48000}
            async with self.sessions() as session:
                await actions.owned_turn(session, turn_id, actor=actor, authorize=self.authorize_conversation)
                previous = await chat_context.latest_summary(session, conversation_id, actor)
                turns = (await chat_store.history_turns(session, conversation_id, actor,
                    after_turn=previous.through_turn_number if previous else 0, include_reads=True))["turns"]
                memory_index = await personal.catalogue(session, actor, for_model=True)
            investigation_report = (await self.investigation_report(actor, conversation_id, request.investigation_id)
                                    if request.investigation_id else None)
            from risk_platform.core.token_budget import request_tokens
            report_tokens = request_tokens([investigation_report]) if investigation_report else 0
            async def read_investigation(result_id, start, budget):
                from risk_platform.workflow.observation import result_page
                from risk_platform.conversations.delegation import DelegationMaterial
                if investigation_report is None or result_id not in investigation_report["result_ids"]:
                    raise PermissionError("只能读取当前回报的正式来源")
                source = DelegationMaterial(investigation_id=request.investigation_id, question=request.message,
                    outcome="COMPLETED", observations=[], execution_statuses=[], result_ids=[result_id])
                async with self.sessions() as session:
                    await actions.owned_turn(session, turn_id, actor=actor, authorize=self.authorize_conversation)
                    await self.authorize_delegation_sources(session, actor, request.investigation_id, source)
                    row = await session.get(ResultRow, result_id)
                    artifact = ledger.read_artifact(row)
                    if artifact.execution is not None:
                        source.execution_statuses = [dict(tool_name=artifact.execution.tool_name, status=artifact.execution.status.value)]
                        response = dict(result_id=result_id, historical_not_current=True,
                            **result_page(artifact.execution, start_item=start, max_tokens=max(1,budget-256)))
                    else:
                        if start:
                            raise ValueError("非执行产物没有后续结果项")
                        value = artifact.model_dump(mode="json")
                        if request_tokens([value]) > budget-256:
                            raise ContextBudgetExceeded("正式产物超过剩余读取预算")
                        response = dict(result_id=result_id, historical_not_current=True, artifact=value)
                await self.authorize_delegation_remote(actor, request.investigation_id, source)
                async with self.sessions() as session:
                    await actions.owned_turn(session, turn_id, actor=actor, authorize=self.authorize_conversation)
                    await self.authorize_delegation_sources(session, actor, request.investigation_id, source)
                return response
            # 先提供个人笔记目录；正文由本次模型按需读取，身份不进入模型参数。
            async def read_memory(note_id):
                async with self.sessions() as session:
                    await actions.owned_turn(session, turn_id, actor=actor, authorize=self.authorize_conversation)
                    return await personal.read_note(session, actor, note_id, for_model=True)
            async def record_read(messages):
                async with self.sessions.begin() as session:
                    turn = await actions.owned_turn(session, turn_id, actor=actor,
                        authorize=self.authorize_conversation, write=True)
                    if turn.status != "STARTED":
                        raise chat_store.ChatConflictError("已结束的轮次不能追加读取")
                    # 模型等待后重新检查读取开关和笔记版本，失权材料不写入本轮。
                    value = json.loads(messages[1]["content"])
                    note_value = value if messages[0]["tool_calls"][0]["function"]["name"] == "read_memory" else value.get("note")
                    if note_value is not None:
                        note = await personal.read_note(session, actor, note_value["note_id"], for_model=True)
                        if not value.get("historical_not_current") and note.version != note_value["version"]:
                            raise chat_store.ChatConflictError("读取期间笔记已更新")
                    await chat_store.append_read(session, turn_id, messages)
            async def read_history(from_turn, to_turn, budget, read_interaction, start_paragraph):
                from risk_platform.core.token_budget import request_tokens, paragraph_page
                async with self.sessions() as session:
                    current = await actions.owned_turn(session, turn_id, actor=actor,
                        authorize=self.authorize_conversation)
                    if to_turn > current.turn_number or (to_turn == current.turn_number
                            and (read_interaction is None or from_turn != to_turn)):
                        raise ValueError("只能回查当前请求之前的历史")
                    if read_interaction is not None:
                        from risk_platform.conversations.models import ChatTurnRow
                        old_turn = await session.scalar(select(ChatTurnRow).where(
                            ChatTurnRow.conversation_id == conversation_id, ChatTurnRow.actor_id == actor,
                            ChatTurnRow.turn_number == from_turn))
                        pairs = await chat_store.read_interactions(session, old_turn.turn_id) if old_turn else []
                        if read_interaction >= len(pairs):
                            raise ValueError("历史读取记录不存在")
                        pair = pairs[read_interaction]
                        if pair[0]["tool_calls"][0]["function"]["name"] != "read_memory":
                            raise ValueError("此条不是笔记读取，请直接按轮次回查问答")
                        note = json.loads(pair[1]["content"])
                        await personal.read_note(session, actor, note["note_id"], for_model=True)
                        # 使用当时保存的正文，不用当前新版冒充历史依据。
                        note.update(snapshot_source_start=note["start_paragraph"],
                                    snapshot_source_next=note["next_paragraph"])
                        note.update(paragraph_page(note["content"], start=start_paragraph,
                                                   max_tokens=max(1,budget-256)))
                        return dict(from_turn=from_turn, to_turn=to_turn, historical_not_current=True,
                                    read_interaction=read_interaction, note=note)
                    page = await chat_store.history_turns(session, conversation_id, actor,
                        after_turn=from_turn-1, limit=min(100, to_turn-from_turn+1), include_reads=True)
                selected = []
                for item in page["turns"]:
                    if item["turn_number"] > to_turn:
                        break
                    if request_tokens([*selected, item]) > budget:
                        if not selected:
                            raise ContextBudgetExceeded("单个完整历史问答超过剩余预算")
                        break
                    selected.append(item)
                next_turn = selected[-1]["turn_number"]+1 if selected else page["through_turn_number"]+1
                return dict(from_turn=from_turn, to_turn=to_turn, turns=selected,
                            next_turn=next_turn if next_turn <= to_turn else None)
            async def fit_history(reserve=0):
                async with self.sessions() as session:
                    await actions.owned_turn(session, turn_id, actor=actor, authorize=self.authorize_conversation)
                    latest = await chat_context.latest_summary(session, conversation_id, actor)
                    remaining = (await chat_store.history_turns(session, conversation_id, actor,
                        after_turn=latest.through_turn_number if latest else 0, include_reads=True))["turns"]
                history, summary = await chat_context.compact_history(self.sessions, actor=actor,
                    turn_id=turn_id, request=request, agent=self.chat_agent, authorize=self.authorize_conversation,
                    previous=latest, turns=remaining, memory_index=memory_index, compaction_budget=compaction_budget,
                    reserve_tokens=reserve + report_tokens, history_reader=True, tool_names=self.entry_tools)
                from risk_platform.conversations.agent import entry_request
                return entry_request(request.message, history=history, summary=summary, memory_index=memory_index,
                    investigation_id=request.investigation_id, model_id=request.model_id, history_reader=True,
                    investigation_report=investigation_report, tool_names=self.entry_tools)[0]
            async def authorize_reads(pairs):
                # 摘要不能代替材料授权；被摘要覆盖的来源也须在后续使用前检查。
                result_ids, note_ids = set(), set()
                pending = list(pairs)
                for pair in pending:
                    value = json.loads(pair[1]["content"])
                    name = pair[0]["tool_calls"][0]["function"]["name"]
                    note = value if name == "read_memory" else value.get("note")
                    if note is not None:
                        note_ids.add(note["note_id"])
                    if name == "read_investigation_result":
                        result_ids.add(value["result_id"])
                    if name == "read_chat_history":
                        for historical in value.get("turns", []):
                            messages = historical.get("read_messages", [])
                            pending.extend([messages[i:i+2] for i in range(0, len(messages), 2)])
                material = None
                if result_ids:
                    from risk_platform.conversations.delegation import DelegationMaterial
                    material = DelegationMaterial(investigation_id=request.investigation_id, question=request.message,
                        outcome="COMPLETED", observations=[], execution_statuses=[], result_ids=sorted(result_ids))
                async with self.sessions() as session:
                    await actions.owned_turn(session, turn_id, actor=actor, authorize=self.authorize_conversation)
                    for note_id in note_ids:
                        await personal.read_note(session, actor, note_id, for_model=True)
                    if material is not None:
                        await self.authorize_delegation_sources(session, actor, request.investigation_id, material)
                if material is not None:
                    await self.authorize_delegation_remote(actor, request.investigation_id, material)
                    async with self.sessions() as session:
                        await actions.owned_turn(session, turn_id, actor=actor, authorize=self.authorize_conversation)
                        for note_id in note_ids:
                            await personal.read_note(session, actor, note_id, for_model=True)
                        await self.authorize_delegation_sources(session, actor, request.investigation_id, material)
            async def fit_context(messages, tools, *, reserve):
                return await chat_context.fit_reads(self.sessions, actor=actor, turn_id=turn_id,
                    initial=messages[:2], tools=tools, reserve=reserve, agent=self.chat_agent,
                    authorize=self.authorize_conversation, authorize_reads=authorize_reads,
                    fit_history=fit_history, compaction_budget=compaction_budget)
            async with asyncio.timeout(self.timeout_seconds):
                history, summary = await chat_context.compact_history(self.sessions, actor=actor,
                    turn_id=turn_id, request=request, agent=self.chat_agent, authorize=self.authorize_conversation,
                    previous=previous, turns=turns, memory_index=memory_index,
                    compaction_budget=compaction_budget, history_reader=True, reserve_tokens=report_tokens,
                    tool_names=self.entry_tools)
                decision = await self.chat_agent.decide(request.message,
                    history=history, summary=summary, memory_index=memory_index, read_memory=read_memory,
                    investigation_id=request.investigation_id, model_id=request.model_id,
                    read_history=read_history, record_read=record_read, fit_context=fit_context,
                    investigation_report=investigation_report, read_investigation=read_investigation,
                    tool_names=self.entry_tools)
            # 结果有两种结构：
            # - 工具调用：工具名称、参数、目标案件、目标模型。
            # - 普通回答：回答正文与可选记忆候选。
            rejection = None
            if isinstance(decision, ToolInvocation):
                if decision.name not in self.entry_tools:
                    decision = ChatDraft(answer="当前对话入口不提供案件操作。")
                else:
                    try:
                        validate_entry_target(request, decision)
                    except EntryTargetError as error:
                        rejection = str(error)
        except Exception as error:
            # 无可靠决策时，只保存失败结果；不生成替代动作或自动再次调用模型。
            code, answer = "DEPENDENCY", "入口决策未完成，没有执行入口工具。"
            if isinstance(error, PermissionError):
                code, answer = "FORBIDDEN", "当前账号没有读取该案件的权限。"
            elif isinstance(error, chat_store.ChatNotFoundError):
                code, answer = "NOT_FOUND", "案件或会话不可访问。"
            elif isinstance(error, ContextBudgetExceeded):
                code, answer = "CONTEXT_BUDGET", "会话输入超过预算，请缩小输入后使用新的 request_id 重试；原始历史已保留。"
            elif isinstance(error, chat_context.ConversationCompactionError):
                code, answer = "COMPACTION_FAILED", "会话摘要未完成，未执行入口工具；请使用新的 request_id 重试。"
            async with self.sessions.begin() as session:
                turn = await actions.owned_turn(session, turn_id, actor=actor, authorize=self.authorize_conversation, write=True)
                await chat_store.complete_turn(session, ChatResponse(conversation_id=conversation_id,turn_id=turn_id,
                    status="FAILED",answer=answer,error_code=code))
                return await actions.state(session, turn)
        async with self.sessions.begin() as session:
            turn = await actions.owned_turn(session, turn_id, actor=actor, authorize=self.authorize_conversation, write=True)
            if request.investigation_id is not None:
                await self._load_runtime(session, actor, request.investigation_id, execute=False)
                if investigation_report is not None:
                    await self.investigation_report(actor, conversation_id, request.investigation_id)
            await actions.save_decision(session, turn, request, decision, rejection=rejection)
            view = await actions.state(session, turn)
        if isinstance(decision, ChatDraft) and decision.memory_candidate and request.investigation_id is None:
            try:
                async with asyncio.timeout(min(12, self.timeout_seconds)):
                    await personal.maintenance(self.sessions, actor, turn_id, self.chat_agent,
                                               timeout_seconds=min(10, self.timeout_seconds))
            except Exception:
                # 回答已提交；连维护状态都无法写回时保留候选，允许显式重试。
                pass
        return view

    async def _authorize_entry_result(self, session, actor, view):
        if view.result is not None and view.result.investigation_id is not None:
            await self._load_runtime(session, actor, view.result.investigation_id, execute=False)
            from risk_platform.conversations.contracts import ChatDraft
            if isinstance(view.decision, ChatDraft):
                await self.investigation_report(actor, view.conversation_id, view.result.investigation_id)

    async def inspect_entry(self, turn_id, *, actor):
        """即使响应丢失，也可按原 turn 定位调用与预分配案件；不重新执行。"""
        from risk_platform.conversations import action_repository as actions
        async with self.sessions() as session:
            turn = await actions.owned_turn(session, turn_id, actor=actor, authorize=self.authorize_conversation)
            view = await actions.state(session, turn)
            await self._authorize_entry_result(session, actor, view)
            return view

    async def confirm_entry(self, turn_id, confirmation, *, actor):
        """确认事实来自已认证用户，不来自模型；确认本身不执行工具。"""
        from risk_platform.conversations import action_repository as actions
        from risk_platform.conversations.contracts import EntryConfirmation
        confirmation = EntryConfirmation.model_validate_json(confirmation.model_dump_json())
        async with self.sessions.begin() as session:
            turn = await actions.owned_turn(session, turn_id, actor=actor, authorize=self.authorize_conversation, write=True)
            row = await actions.confirm(session, turn, confirmation, actor=actor)
            if confirmation.confirmed and row.status == "READY":
                decision = actions.read_decision(row, turn)
                resource = InvestigationResource(row.investigation_id,
                    chat_store.stable_id("round-", row.investigation_id, 1), decision.arguments.model_id)
                # Bind the user's confirmation to current creation/continuation authority in this transaction.
                # execute_entry checks again after this transaction, before creating and enqueueing the case.
                for action in ("investigation:create", InvestigationAction.READ.value, InvestigationAction.CONTINUE.value):
                    self._resource_permission(actor, action, resource)
            view = await actions.state(session, turn)
            await self._authorize_entry_result(session, actor, view)
            return view

    async def execute_entry(self, turn_id, *, actor):
        """只推进已登记、已过 Gate 的单个调用；STARTED/终态直接返回，不盲目重试。
        找到某次聊天已经保存的工具请求，判断能不能执行，然后选择“登记后台调查”或“同步查询进度”，最后保存这次入口操作的结果。"""
        from risk_platform.conversations import action_repository as actions
        from risk_platform.conversations.models import EntryDecisionRow
        from risk_platform.conversations.contracts import ToolInvocation
        async with self.sessions.begin() as session:
            turn = await actions.owned_turn(session, turn_id, actor=actor, authorize=self.authorize_conversation, write=True)
            row = await session.get(EntryDecisionRow, turn_id, with_for_update=True)
            # with_for_update=True 表示取得数据库行锁：另一个请求如果也想锁定修改同一条决定，需要等待当前事务结束。
            if row is None:
                raise chat_store.ChatConflictError("入口决策尚未可靠登记")
            decision = actions.read_decision(row, turn)
            if row.status in actions.TERMINAL or row.status == "STARTED":
                view = await actions.state(session, turn)
                await self._authorize_entry_result(session, actor, view)
                return view
#  普通聊天回答不能进入工具执行流程。
# 注意：进度查询可以直接进入 READY；启动调查需要用户确认后才能进入 READY。
            if row.status != "READY" or not isinstance(decision, ToolInvocation):
                raise chat_store.ChatConflictError("入口调用尚未获得确认")

            # 聊天权限和案件权限是分开的。
            # 进度查询不需要权限，因为可以直接查询。
            # 启动调查需要权限，因为需要用户确认。
            if decision.name == "get_investigation_progress":
                await self._load_runtime(session, actor, row.investigation_id, execute=False)
            else:
                resource = InvestigationResource(row.investigation_id,
                    chat_store.stable_id("round-", row.investigation_id, 1), decision.arguments.model_id)
                for action in ("investigation:create", InvestigationAction.READ.value, InvestigationAction.CONTINUE.value):
                    self._resource_permission(actor, action, resource)
            # 启动调查分支：登记后台工作后返回
            if decision.name == "start_investigation":
                from risk_platform.conversations.delegation import enqueue
                question = await actions.investigation_question(session, turn, decision.arguments)
                source = self._planning_source(actor, user_query=UserQuery(
                    query=question, model_id=decision.arguments.model_id))
                await self._create_case(actor, row.investigation_id, source)
                await actions.start(session, turn)
                await enqueue(session, turn_id)
#                 分别是：
# 1. _create_case()：按稳定 ID 创建或核验案件。
# 2. actions.start()：将入口动作从 READY 改为 STARTED，记录开始时间。
# 3. enqueue()：向 PostgreSQL 登记委派工作。
# 这里的 enqueue() 不是直接往 Redis 发消息。Celery 扫描器后续读取这条可靠登记，再投递队列任务。
                # 接受委派与原问答结束同时提交；队列不可用时扫描器仍可找回工作。
                await actions.finish(session, turn, ChatResponse(conversation_id=turn.conversation_id,
                    turn_id=turn_id, status="SUCCEEDED", investigation_id=row.investigation_id,
                    answer=f"调查已接受，案件 ID：{row.investigation_id}。调查将在后台执行，完成后回报到本会话。"))
                return await actions.state(session, turn)
            # 查询进度分支：先领取，再到事务外查询
            row, claimed = await actions.start(session, turn)
            if not claimed:
                raise chat_store.ChatConflictError("调用已被其他执行者领取")
            conversation_id, case_id = turn.conversation_id, row.investigation_id
        # 进度读取仍同步完成；调查执行已经在上面的接受事务中交给后台。
        result_case = None
        uncertain = False
        try:
            answer = await self._progress(actor, case_id)
            result_case = case_id
            response = ChatResponse(conversation_id=conversation_id, turn_id=turn_id,
                status="SUCCEEDED",answer=answer,investigation_id=result_case)
        except Exception as error:
            known = isinstance(error,(PermissionError,chat_store.ChatNotFoundError,ledger.LedgerConflictError,RecoveryBlockedError))
            code = ("FORBIDDEN" if isinstance(error,PermissionError) else "NOT_FOUND" if isinstance(error,chat_store.ChatNotFoundError)
                    else "CONFLICT" if known else "DEPENDENCY")
            uncertain = not known
            response = ChatResponse(conversation_id=conversation_id,turn_id=turn_id,status="FAILED",
                answer="本次入口调用未完成；请按原 turn 查询关联案件，不能换请求身份重复启动。",
                investigation_id=result_case,error_code=code)
        # 外部等待后重新鉴权，响应与动作状态同时提交。
        async with self.sessions.begin() as session:
            turn = await actions.owned_turn(session, turn_id, actor=actor, authorize=self.authorize_conversation, write=True)
            await actions.finish(session, turn, response, uncertain=uncertain)
            return await actions.state(session, turn)

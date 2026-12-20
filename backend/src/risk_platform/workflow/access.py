"""8B 受控账本入口：读历史与继续执行分别鉴权，不调度或恢复节点。"""

from dataclasses import dataclass
from datetime import datetime

from risk_platform.workflow.knowledge_tool import knowledge_execution
from risk_platform.knowledge.contracts import KnowledgeFilters
from risk_platform.workflow.runtime import (
    InvestigationAccessError, InvestigationAction, InvestigationRuntimeContext, check_runtime,
)
from risk_platform.workflow.persistence import repository as ledger
from risk_platform.workflow.persistence.business_inputs import ToolAttemptAttribution, AgentOperationInput
from risk_platform.workflow.persistence.contracts import (
    InvestigationRecord, OperationType, RoundRecord, canonical_json, input_digest,
)
from risk_platform.workflow.persistence.recovery_contracts import AgentArtifact
from risk_platform.workflow.persistence.models import InvestigationRow, OperationRow, RoundRow


@dataclass(frozen=True)
class AttemptFact:
    attempt_id: str
    attempt_number: int
    status: str
    resolution_code: str | None
    started_at: datetime
    ended_at: datetime | None
    actor_id: str | None
    attribution: ToolAttemptAttribution
    artifact: AgentArtifact | None


async def load_runtime_context(session, *, investigation_id, round_id, actor_id, tools=(),
                               authorize_resource, action: InvestigationAction,
                               timeout_seconds=30.0) -> InvestigationRuntimeContext:
# 它们按主键取得：
# - 案件记录：案件 ID、创建者、原始调查输入等。
# - 轮次记录：轮次 ID、所属案件、第几轮等。
# session.get() 可能使用当前 Session 已加载的对象，因此不保证每次调用都会重新发送 SQL。
    
    investigation = await session.get(InvestigationRow, investigation_id)
    round_record = await session.get(RoundRow, round_id)
    if investigation is None or round_record is None:
        raise InvestigationAccessError("调查或轮次不可访问")
    context = InvestigationRuntimeContext(
        investigation=ledger._read(investigation, InvestigationRecord),
        round=ledger._read(round_record, RoundRecord),
        actor_id=actor_id, tools=tools, timeout_seconds=timeout_seconds,
        authorize_resource=authorize_resource,
    )
    check_runtime(context, action)
    return context


async def _bound_context(session, context, action):
    trusted = check_runtime(context, action)
    current = await load_runtime_context(session, investigation_id=context.investigation.investigation_id,
        round_id=context.round.round_id, actor_id=context.actor_id, tools=context.tools,
        authorize_resource=context.authorize_resource, action=action, timeout_seconds=context.timeout_seconds)
    if current.investigation != context.investigation or current.round != context.round:
        raise InvestigationAccessError("运行上下文与持久化调查事实不一致")
    return trusted
# 不过，_bound_context() 不只调用权限函数，它还核对：
# 案件与轮次是否匹配；
# 传入的案件事实是否与 PostgreSQL 记录一致；
# 已配置工具的身份、资源归属是否正确（不要求存在知识绑定）


def _belongs(value, context):
    if (value.investigation_id, value.round_id) != (context.investigation.investigation_id, context.round.round_id):
        raise InvestigationAccessError("不能跨调查或轮次访问操作")


def _scope_covers(scope: KnowledgeFilters, filters: KnowledgeFilters):
    for key in ("model_id", "document_id", "document_version"):
        allowed = getattr(scope, key)
        if allowed is not None and getattr(filters, key) != allowed:
            raise InvestigationAccessError("当前权限范围不能覆盖历史或请求数据")
    if scope.document_types and (not filters.document_types or not set(filters.document_types) <= set(scope.document_types)):
        raise InvestigationAccessError("当前权限类型范围不能覆盖历史或请求数据")


def _check_execution(result, trusted):
    if result.payload is None:
        return
    payload = result.payload
    if payload.retrieved.snapshot.index_profile != trusted.index_profile or payload.request.top_k > trusted.max_top_k:
        raise InvestigationAccessError("历史执行 profile 或数量超出当前允许范围")
    _scope_covers(trusted.scope, payload.request.filters)
    for item in payload.retrieved.hits:
        hit = item.hit
        _scope_covers(trusted.scope, KnowledgeFilters(model_id=hit.model_id, document_id=hit.source.document_id,
            document_version=hit.source.document_version, document_types=[hit.document_type]))


def _check_registered_result(result, context):
    from risk_platform.execution.tools import tool_definition
    definition = tool_definition(result.tool_name)
    if not any(binding.name == result.tool_name for binding in context.tools):
        raise InvestigationAccessError("历史结果工具当前未授权")
    if definition.authorize_result is None or definition.authorize_result(context, result) is not True:
        raise InvestigationAccessError("当前权限不能读取此工具结果")


async def _check_registered_operation(session, value, context):
    from risk_platform.execution.tools import tool_definition
    _belongs(value, context)
    inherited_results = {}
    if value.task_id is not None:
        from risk_platform.workflow.persistence.contracts import AcceptedPlan
        from risk_platform.workflow.persistence.models import AcceptedPlanRow
        plan = ledger._read(await session.get(AcceptedPlanRow, value.plan_id), AcceptedPlan)
        task = next(t for t in plan.plan.tasks if t.task_id == value.task_id)
        references = await ledger.referenced_execution_results(session, task, investigation_id=value.investigation_id)
        for result in references.values():
            _check_registered_result(result, context)
        inherited_results.update(references)
        if task.resume_from:
            from risk_platform.workflow.subagent_history import authorize_history
            history, results, _ = await authorize_history(session, task, runtime=context)
            allowed = set(history[-1][2].execution_refs)
            inherited_results.update({result.execution_id: result for result in results if result.execution_id in allowed})
    for name, recorded in value.tool_limits.items():
        definition = tool_definition(name)
        if value.capability is not None and definition.capability != value.capability:
            raise InvestigationAccessError("工具能力不属于当前正式任务")
        if not any(binding.name == name for binding in context.tools):
            raise InvestigationAccessError("工具当前未绑定")
        if definition.stage_limits(context) != recorded:
            raise InvestigationAccessError("工具范围或输入限制已变化，不能沿用原记录")
        if value.candidate_request is not None:
            request = definition.tool.args_schema.model_validate(value.candidate_request)
            definition.validate_request(context, request)
    if value.operation_type in (OperationType.OBSERVATION, OperationType.OBSERVATION_MODEL):
        for result in await ledger._observation_results(session, value):
            _check_registered_result(result, context)
    if value.operation_type == OperationType.AGENT_CONTEXT:
        for result in await ledger.task_execution_results(session, value, inherited_results=inherited_results):
            if result.execution_id not in inherited_results:
                _check_registered_result(result, context)
    return inherited_results


async def authorized_prior_results(session, operation, context, execution_ids):
    from dataclasses import replace
    results = []
    for prior, result in await ledger.prior_executions(session, operation, execution_ids):
        source_context = replace(context, round=prior)
        check_runtime(source_context, InvestigationAction.READ)
        _check_registered_result(result, source_context)
        results.append(result)
    return results


async def read_operation_history(session, expected: AgentOperationInput, *, context):
    await _bound_context(session, context, InvestigationAction.READ)
    expected = AgentOperationInput.model_validate_json(expected.model_dump_json())
    await _check_registered_operation(session, expected, context)
    history = await ledger.inspect_operation(session, expected)
    if history is None:
        return None
    output = []
    for attempt, artifact in history:
        if attempt.runtime_payload is None:
            raise ledger.LedgerIntegrityError("尝试缺少正式审计记录")
        attribution = ToolAttemptAttribution.model_validate_json(attempt.runtime_payload)
        if (input_digest(attribution) != attempt.runtime_digest or canonical_json(attribution) != attempt.runtime_payload
                or attribution.actor_id != attempt.actor_id):
            raise ledger.LedgerIntegrityError("尝试身份审计载荷损坏")
        if artifact is not None:
            if artifact.execution is not None:
                _check_registered_result(artifact.execution, context)
            elif artifact.observation is not None:
                from risk_platform.workflow.observation import historical_ids
                await authorized_prior_results(session, expected, context, historical_ids(artifact.observation))
        output.append(AttemptFact(attempt.attempt_id, attempt.attempt_number, attempt.status, attempt.resolution_code,
                                  attempt.started_at, attempt.ended_at, attempt.actor_id, attribution, artifact))
    return tuple(output)


async def authorize_run(session, context):
    """加载 canonical 归属并分别检查 CONTINUE 与 READ；二者不能互相推出。

    只有 READ：允许查看，但不能继续运行；只有 CONTINUE：仍不满足读取历史的权限。
    持久化执行需要两者都明确通过，不因检查顺序而赋予另一项权限。
    """
    # 顺序不赋予权限包含关系：恢复读取和继续始终分别显式检查。
    await _bound_context(session, context, InvestigationAction.CONTINUE)
    return await _bound_context(session, context, InvestigationAction.READ)
# 数据库外键只能保证写入记录之间的关联合法，不能单独保证“本次调用者提供的 runtime 就对应这些记录”，因此调用边界仍需要核对。

# 不过，“归属校验有必要”不等于“当前所有重复读取都必要”：
# - 入口及恢复时，加载并核对数据库正式记录，很有价值。
# - 等待模型后，重新检查当前权限有价值。
# - 同一事务中反复加载同一案件、轮次，通常可以合并。
# - 如果案件、轮次记录已被保证不可变，后续是否每次都重读，应按明确的信任边界决定。
# 所以这项保护应该保留；当前 authorize_run() 把归属校验与权限检查绑在一起，确实容易造成重复，也增加了阅读成本。它们可以在实现上分清，不能仅因为函数叫“鉴权”，就认定其中每次查询都不可省。

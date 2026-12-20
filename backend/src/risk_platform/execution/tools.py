"""注册 StructuredTool 及其结果协议；模型绑定与实际执行共用同一工具。

不动态导入、不自行调度、不自动重试；注册不等于本次运行绑定或授权。
"""

from dataclasses import dataclass
from types import MappingProxyType
from collections.abc import Callable, Awaitable
from typing import Literal

from pydantic import BaseModel
from langchain_core.tools import StructuredTool
from langchain_core.runnables import RunnableConfig

from risk_platform.execution import knowledge, csv_statistics, report_export, metrics
from risk_platform.execution.contracts import CsvStatisticsRequest, CsvStatisticsPayload, CsvStatisticsReference
from risk_platform.execution.contracts import KnowledgeSearchToolRequest, KnowledgeExecutionPayload, TaskExecutionResult
from risk_platform.workflow.contracts import CapabilityType
from risk_platform.workflow.runtime import InvestigationAction, InvestigationRuntimeContext, check_runtime
from risk_platform.execution.actions import ApprovalPolicy, _authorize

ResourceAccess = tuple[tuple[str, ...], Literal["READ", "WRITE"]]


async def knowledge_search(config: RunnableConfig, **arguments):
    # RunnableConfig 由执行节点注入，身份和客户端不出现在模型参数中。
    runtime_context = config["configurable"]["runtime"]
    task = config["configurable"]["task"]
    check_runtime(runtime_context, InvestigationAction.CONTINUE)
    request = KnowledgeSearchToolRequest.model_validate(arguments)
    _knowledge_validate_request(runtime_context, request)
    # 只有实际进入这个工具适配器，才获取它的范围与独立授权函数。
    from risk_platform.workflow.knowledge_tool import knowledge_tool
    binding = knowledge_tool(runtime_context)
    trusted = binding.execution_context(runtime_context.timeout_seconds)
    return await knowledge.execute_knowledge_search(task, request, context=trusted,
        authorize=binding.authorizer(runtime_context), session_factory=binding.session_factory,
        embedding_client=binding.embedding_client, milvus_client=binding.milvus_client,
        plan_search=binding.plan_search, rerank=binding.rerank)


def _knowledge_execution_limits(runtime):
    from risk_platform.workflow.knowledge_tool import knowledge_tool
    trusted = knowledge_tool(runtime).execution
    return {"max_top_k": trusted.max_top_k, "scope": trusted.scope.model_dump(mode="json"),
            "index_profile": trusted.index_profile.value}


def _knowledge_validate_request(runtime, request):
    from risk_platform.workflow.knowledge_tool import knowledge_tool
    if request.top_k > knowledge_tool(runtime).execution.max_top_k:
        raise ValueError("工具请求数量超过本次允许上限")


def _knowledge_authorize_result(runtime, result):
    from risk_platform.workflow.access import _check_execution
    from risk_platform.workflow.knowledge_tool import knowledge_tool
    binding = knowledge_tool(runtime)
    trusted = binding.execution_context(runtime.timeout_seconds)
    _check_execution(result, trusted)
    return binding.authorizer(runtime, action=InvestigationAction.READ)(
        trusted.actor_id, "knowledge:search", trusted)


@dataclass(frozen=True)
class ToolCall:
    """内部选择结果；保留名称，参数随后按所选工具的专用模型校验。"""
    tool_name: str
    arguments: object


class ToolUnavailableError(PermissionError):
    def __init__(self, code):
        self.code = code
        super().__init__("当前任务没有已绑定的可用工具")


@dataclass(frozen=True)
class ToolDefinition:
    tool: StructuredTool
    capability: CapabilityType
    # 本次执行的公开范围与限制，随阶段输入固定；不包含客户端、凭证或权限函数。
    execution_limits: Callable[[InvestigationRuntimeContext], dict]
    validate_request: Callable[[InvestigationRuntimeContext, BaseModel], None]
    # 显式声明结果与引用协议，不默认套用知识检索结构。
    result_model: type[BaseModel]
    to_observation_items: Callable[[BaseModel], list[dict]]
    reference_model: type[BaseModel]
    validate_reference: Callable[[dict, BaseModel], None]
    # 仅检查工具数据权限；案件归属和运行权由业务授权层检查。
    authorize_result: Callable[[InvestigationRuntimeContext, TaskExecutionResult], bool]
    # 核验结果与原请求、执行限制的对应关系。
    validate_result: Callable[[BaseModel, dict, BaseModel], None]
    parallel_read: bool = False
    result_version: str = "1"
    approval: ApprovalPolicy | None = None
    # 仅供有远端数据权限的工具，在复用历史结果前重新核验；本地结果校验仍独立保留。
    authorize_reuse: Callable[[InvestigationRuntimeContext], Awaitable[None]] | None = None
    task_accesses: Callable[[dict], tuple[ResourceAccess, ...]] | None = None
    request_accesses: Callable[[InvestigationRuntimeContext, BaseModel], tuple[ResourceAccess, ...]] | None = None
    continuation_arguments: Callable[[BaseModel], dict | None] | None = None

    def __post_init__(self):
        if (self.task_accesses is None) != (self.request_accesses is None):
            raise ValueError("资源工具必须同时声明任务范围和实际请求范围")
        if self.parallel_read and self.approval is not None:
            raise ValueError("An approval-controlled tool cannot be a parallel read")
        if not all(callable(function) for function in (
            self.execution_limits, self.validate_request,
            self.to_observation_items, self.validate_reference,
            self.authorize_result, self.validate_result,
        )):
            raise TypeError("工具执行、投影和校验字段必须是函数")
        if not all(isinstance(model, type) and issubclass(model, BaseModel) for model in (
            self.tool.args_schema, self.result_model, self.reference_model,
        )):
            raise TypeError("工具参数、结果和引用协议必须是 Pydantic 模型类")
        if self.tool.name != "knowledge_search" and "reference_id" not in self.reference_model.model_fields:
            raise ValueError("通用引用协议必须包含结果项 reference_id")

    def stage_limits(self, runtime):
        """阶段固定业务范围及批准策略，防止恢复时静默撤掉审批门槛。"""
        limits = dict(self.execution_limits(runtime))
        if self.approval is not None:
            limits["_approval"] = {"version": self.approval.version,
                "ttl_seconds": self.approval.ttl_seconds,
                "material_schema": self.approval.material_model.model_json_schema()}
        return limits

# 模型选择后怎么校验
# 链路是：
KNOWLEDGE_SEARCH = ToolDefinition(
    parallel_read=True,
    capability=CapabilityType.KNOWLEDGE_RETRIEVAL,
    tool=StructuredTool.from_function(
        coroutine=knowledge_search, name="knowledge_search",
        args_schema=KnowledgeSearchToolRequest, infer_schema=False,
        description="检索带来源的历史案例和模型背景，返回知识线索；query、top_k 必填，filters 可选。"
                    "只填写这些检索参数；不能确认当前案件根因，也不能执行写操作。",
    ),
    execution_limits=_knowledge_execution_limits, validate_request=_knowledge_validate_request,
    result_model=KnowledgeExecutionPayload,
    to_observation_items=knowledge.observation_items,
    authorize_result=_knowledge_authorize_result,
    validate_reference=knowledge.validate_reference,
    reference_model=knowledge.KnowledgeReference,
    validate_result=knowledge.validate_result,
)
CSV_SAMPLE_STATISTICS = ToolDefinition(
    capability=CapabilityType.COMPUTATION,
    tool=StructuredTool.from_function(
        coroutine=csv_statistics.sample_statistics, name="csv_sample_statistics",
        args_schema=CsvStatisticsRequest, infer_schema=False,
        description="只读授权的离线 CSV，按左闭右开时间窗口统计申请数、坏标签占比或字段缺失率。"
                    "dataset_id、statistic、window_start、window_end 必填；仅 MISSING_RATE 必须填写 field。"
                    "不填写 query、top_k、filters 或案件入口参数。"
                    "不计算模型 KS/AUC，不证明标签成熟、线上坏账率或异常根因。",
    ),
    execution_limits=csv_statistics.execution_limits, validate_request=csv_statistics.validate_request,
    result_model=CsvStatisticsPayload, to_observation_items=csv_statistics.observation_items,
    reference_model=CsvStatisticsReference, validate_reference=csv_statistics.validate_reference,
    authorize_result=csv_statistics.authorize_result, validate_result=csv_statistics.validate_result,
)
REPORT_EXPORT = ToolDefinition(
    tool=StructuredTool.from_function(coroutine=report_export.export_report,
        name=report_export.ReportExportTool.name, description="申请导出已提交的调查发现、未解决问题和证据来源。必须由用户批准后执行；不导出原始数据或内部配置。",
        args_schema=report_export.ReportRequest, infer_schema=False),
    capability=CapabilityType.COMPUTATION,
    execution_limits=lambda runtime: {"investigation_id": runtime.investigation.investigation_id},
    validate_request=report_export.validate_request,
    result_model=report_export.ReportReceipt,
    to_observation_items=lambda receipt: [{"reference_id": receipt.artifact_id, "content": receipt.model_dump(mode="json")}],
    reference_model=report_export.ReportReference, validate_reference=report_export.validate_reference,
    authorize_result=report_export.authorize_result, validate_result=report_export.validate_result,
    approval=ApprovalPolicy(ttl_seconds=900, material_model=report_export.ReportMaterial,
        prepare=report_export.prepare, authorize_material=report_export.precondition,
        precondition=report_export.precondition, verify=report_export.verify),
)
MODEL_METRICS = ToolDefinition(
    tool=StructuredTool.from_function(coroutine=metrics.query_model_metrics,
        name="query_model_metrics", description="查询已保存的模型指标；必须先读取指标定义，精确匹配口径版本和统计窗口。若结果给出 next_page_arguments，提交结果前用这些参数取下一页，保留已取得的各页证据。TEST结果不代表生产事实。",
        args_schema=metrics.MetricQuery, infer_schema=False),
    capability=CapabilityType.FACT_RETRIEVAL,
    execution_limits=metrics.execution_limits, validate_request=metrics.validate_request,
    result_model=metrics.MetricPage, to_observation_items=metrics.observation_items,
    reference_model=metrics.MetricReference, validate_reference=metrics.validate_reference,
    authorize_result=metrics.authorize_result, validate_result=metrics.validate_result,
    authorize_reuse=metrics.authorize_reuse,
    continuation_arguments=metrics.next_page_arguments,
)
METRIC_DEFINITIONS = ToolDefinition(
    tool=StructuredTool.from_function(coroutine=metrics.list_metric_definitions,
        name="list_metric_definitions", description="读取指标口径、版本、分组和窗口；返回元数据，不能作为指标异常证据。",
        args_schema=metrics.DefinitionRequest, infer_schema=False),
    capability=CapabilityType.FACT_RETRIEVAL,
    execution_limits=metrics.execution_limits, validate_request=metrics.validate_request,
    result_model=metrics.DefinitionPage, to_observation_items=metrics.definition_items,
    reference_model=metrics.MetricReference, validate_reference=metrics.validate_definition_reference,
    authorize_result=metrics.authorize_definitions, validate_result=metrics.validate_definitions,
    authorize_reuse=metrics.authorize_reuse,
)
TOOL_DEFINITIONS = MappingProxyType({tool.tool.name: tool for tool in (KNOWLEDGE_SEARCH, CSV_SAMPLE_STATISTICS, REPORT_EXPORT, MODEL_METRICS, METRIC_DEFINITIONS)})


def tool_definition(name: str) -> ToolDefinition:
    if not isinstance(name, str) or name not in TOOL_DEFINITIONS:
        raise ValueError("工具未注册")
    return TOOL_DEFINITIONS[name]


def validate_task_conflicts(tasks):
    """任务内部允许先读后写。只比较不同任务声明的资源范围。"""
    previous = {}
    for task in tasks:
        accesses = {}
        for name in task.agent_definition.tools:
            definition = TOOL_DEFINITIONS.get(name)
            if definition is None or definition.task_accesses is None:
                continue
            for resource, mode in definition.task_accesses(task.agent_arguments or {}):
                if mode == "WRITE" and definition.approval is None:
                    raise ValueError("写入工具必须配置审批")
                if mode == "WRITE" or resource not in accesses:
                    accesses[resource] = mode
        for resource, mode in accesses.items():
            if resource in previous:
                other_id, other_mode = previous[resource]
                if "WRITE" in (mode, other_mode):
                    raise ValueError(f"同轮任务 {other_id} 与 {task.task_id} 存在资源读写冲突")
            previous[resource] = (task.task_id, mode)


def validate_task_tool_access(definition, task, runtime, request):
    if definition.request_accesses is None:
        return
    declared = set(definition.task_accesses(task.agent_arguments or {}))
    actual = set(definition.request_accesses(runtime, request))
    if not actual or not actual <= declared:
        raise ValueError("工具调用超出正式任务的资源范围")


def available_tools(capability: CapabilityType, runtime: InvestigationRuntimeContext) -> tuple[ToolDefinition, ...]:
    """取注册、任务能力、本次可信绑定的交集；不以注册代替授权。"""
    matches = [tool for tool in TOOL_DEFINITIONS.values() if tool.capability == capability]
    if not matches:
        raise ToolUnavailableError("UNSUPPORTED_CAPABILITY")
    bound = {tool.name for tool in runtime.tools}
    available = tuple(tool for tool in matches if tool.tool.name in bound)
    if not available:
        raise ToolUnavailableError("TOOL_NOT_BOUND")
    source = runtime.investigation.planning_input
    resource = {"investigation_id": runtime.investigation.investigation_id,
        "round_id": runtime.round.round_id,
        "model_id": source.monitoring_alert.model_id if source.monitoring_alert else source.user_query.model_id}
    permitted = []
    for definition in available:
        if definition.approval is not None:
            try:
                _authorize(runtime.actor_id, "action:request", resource, runtime.authorize_resource)
            except PermissionError:
                continue
        permitted.append(definition)
    if not permitted:
        raise ToolUnavailableError("TOOL_NOT_AUTHORIZED")
    return tuple(permitted)


def validate_tool_call(call: ToolCall, capability: CapabilityType, runtime: InvestigationRuntimeContext) -> ToolCall:
    check_runtime(runtime, InvestigationAction.CONTINUE)
    available = {tool.tool.name: tool for tool in available_tools(capability, runtime)}
    if not isinstance(call, ToolCall) or not isinstance(call.tool_name, str) or call.tool_name not in available:
        raise ValueError("选择的工具未注册、能力不符或本次未绑定")
    definition = available[call.tool_name]
    arguments = call.arguments.model_dump(mode="json") if isinstance(call.arguments, BaseModel) else call.arguments
    request = definition.tool.args_schema.model_validate(arguments)
    definition.validate_request(runtime, request)
    return ToolCall(call.tool_name, request)
# 它返回校验后的工具名和参数，不执行工具，也不保存数据库。

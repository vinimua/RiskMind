"""调查任务工具：专属参数由模型填写，执行依赖由 Execute 注入。"""

from datetime import date
from types import MappingProxyType

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, model_validator
from risk_platform.workflow.contracts import SkillMaterialRef


class TaskArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    objective: str = Field(min_length=1, max_length=4000, description="本任务需要解决的问题")
    expected_result: str = Field(min_length=1, max_length=2000, description="预期取得的结果及证据要求")
    resume_agent_id: str | None = Field(default=None, min_length=1, description="仅可选择续接目录中的实例 ID")
    execution_refs: tuple[str, ...] = Field(default=(), max_length=16, description="本案已提交工具结果的 execution_id，可供子 Agent 补读")
    skill_refs: tuple[SkillMaterialRef, ...] = Field(default=(), max_length=8, description="本轮已读取的方法引用")

    @model_validator(mode="after")
    def references(self):
        if any(not ref.strip() for ref in self.execution_refs) or len(set(self.execution_refs)) != len(self.execution_refs):
            raise ValueError("执行结果引用不能为空或重复")
        return self


class KnowledgeInvestigationArguments(TaskArguments):
    research_question: str = Field(min_length=1, max_length=4000, description="需要检索和核对的知识问题，检索词由知识 Agent 生成")


class MetricInvestigationArguments(TaskArguments):
    metric_names: tuple[str, ...] = Field(default=(), max_length=16, description="已明确的指标名，未知时留空并先发现可用口径")
    baseline_start: date | None = None
    baseline_end: date | None = None
    current_start: date | None = None
    current_end: date | None = None

    @model_validator(mode="after")
    def windows(self):
        if any(not name for name in self.metric_names) or len(set(self.metric_names)) != len(self.metric_names):
            raise ValueError("指标名称不能为空或重复")
        for start, end in ((self.baseline_start, self.baseline_end), (self.current_start, self.current_end)):
            if (start is None) != (end is None) or (start is not None and not 1 <= (end-start).days <= 93):
                raise ValueError("比较区间必须成对提供，且为左闭右开的1至93天")
        return self


async def investigate_knowledge(config: RunnableConfig, **arguments):
    from risk_platform.agents.subagents import execute_task
    dependencies = config["configurable"]
    request = KnowledgeInvestigationArguments.model_validate(arguments)
    return await execute_task(dependencies["task"], dependencies["planning_input"],
        goal=dependencies["goal"], agent=dependencies["agent"], call=dependencies["call"],
        sessions=dependencies["sessions"], budget=dependencies["budget"], task_arguments=request)


async def investigate_metrics(config: RunnableConfig, **arguments):
    from risk_platform.agents.subagents import execute_task
    dependencies = config["configurable"]
    request = MetricInvestigationArguments.model_validate(arguments)
    return await execute_task(dependencies["task"], dependencies["planning_input"],
        goal=dependencies["goal"], agent=dependencies["agent"], call=dependencies["call"],
        sessions=dependencies["sessions"], budget=dependencies["budget"], task_arguments=request)


# 同一个工具对象用于模型声明、参数校验和正式执行，无额外分派包装。
TASK_TOOLS = MappingProxyType({
    "knowledge-investigator": StructuredTool.from_function(
        coroutine=investigate_knowledge, name="knowledge-investigator", infer_schema=False,
        args_schema=KnowledgeInvestigationArguments,
        description="委派独立的多轮知识调查，核对模型背景、历史案例和规范，返回有来源的线索及未解决问题。知识文档不能确认当前案件根因。"),
    "metric-investigator": StructuredTool.from_function(
        coroutine=investigate_metrics, name="metric-investigator", infer_schema=False,
        args_schema=MetricInvestigationArguments,
        description="委派独立的多轮指标调查，发现正式指标口径并比较指标数据，返回可核对的结果及缺口。指标或窗口未知时先查询口径，不编造数据。"),
})

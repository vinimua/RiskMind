"""Shared contracts for the investigation workflow."""

from datetime import datetime, timezone
from enum import StrEnum
from typing import Self
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from risk_platform.agents.subagents import AgentDefinition


class CapabilityType(StrEnum):
    KNOWLEDGE_RETRIEVAL = "KNOWLEDGE_RETRIEVAL"
    FACT_RETRIEVAL = "FACT_RETRIEVAL"
    COMPUTATION = "COMPUTATION"


class TaskStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    PARTIAL = "PARTIAL"
    CANCELLED = "CANCELLED"


class UserQuery(BaseModel):
    query: str
    model_id: str | None = None
    time_window: str | None = None


class MonitoringAlert(BaseModel):
    """已判定的不可变告警事件；统计窗口为带时区的 [start, end)。"""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    alert_id: str = Field(min_length=1, max_length=128)
    model_id: str = Field(min_length=1, max_length=128)
    metric: str = Field(min_length=1, max_length=128)
    symptom: str = Field(min_length=1, max_length=4000)
    window_start: AwareDatetime
    window_end: AwareDatetime
    current_value: float
    # 上游含义尚未确定：保留原名，不自动解释为阈值或基准分布。
    reference_value: float
    triggered_at: AwareDatetime

    @model_validator(mode="after")
    def validate_window(self) -> Self:
        if self.window_start >= self.window_end:
            raise ValueError("统计窗口开始时间必须早于结束时间")
        # 同一时刻的不同偏移写法归一化，避免重投告警产生不同摘要。
        self.window_start = self.window_start.astimezone(timezone.utc)
        self.window_end = self.window_end.astimezone(timezone.utc)
        self.triggered_at = self.triggered_at.astimezone(timezone.utc)
        return self


class InitialPlanningInput(BaseModel):
    user_query: UserQuery | None = None
    monitoring_alert: MonitoringAlert | None = None
    available_capabilities: list[CapabilityType]

    @model_validator(mode="after")
    def validate_investigation_source(self) -> Self:
        if (self.user_query is None) == (self.monitoring_alert is None):
            raise ValueError(
                "exactly one of user_query or monitoring_alert must be provided"
            )
        return self


class SkillMaterialRef(BaseModel):
    """任务引用本轮已读取的方法文件；正文归规划账本所有。"""
    model_config = ConfigDict(extra="forbid", frozen=True)
    skill_name: str = Field(min_length=1)
    resource: str = Field(min_length=1)


class InvestigationTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str = Field(default_factory=lambda: str(uuid4()))
    agent_id: str = Field(default_factory=lambda: "agent-" + uuid4().hex, min_length=1, max_length=128)
    resume_from: str | None = Field(default=None, min_length=1, max_length=128)
    objective: str
    agent_name: str
    agent_definition: AgentDefinition
    agent_arguments: dict | None = Field(default=None, exclude_if=lambda value: value is None)
    agent_materials: tuple[dict, ...] = ()
    expected_result: str
    skill_refs: tuple[SkillMaterialRef, ...] = ()
    status: TaskStatus = TaskStatus.PENDING

    @model_validator(mode="after")
    def selected_agent(self):
        if self.agent_name != self.agent_definition.name:
            raise ValueError("任务执行者与正式定义不一致")
        if self.agent_arguments is not None:
            from risk_platform.agents.task_tools import TASK_TOOLS
            if self.agent_name not in TASK_TOOLS:
                raise ValueError("任务执行者没有注册工具")
            request = TASK_TOOLS[self.agent_name].args_schema.model_validate(self.agent_arguments)
            if (request.objective, request.expected_result, request.resume_agent_id) != (
                    self.objective, self.expected_result, self.agent_id if self.resume_from else None):
                raise ValueError("工具参数与正式任务目标或续接身份不一致")
            if tuple(SkillMaterialRef.model_validate(ref) for ref in request.skill_refs) != self.skill_refs:
                raise ValueError("工具参数与正式方法引用不一致")
            self.agent_arguments = request.model_dump(mode="json")
        return self


class InvestigationPlan(BaseModel):
    goal: str
    tasks: list[InvestigationTask]

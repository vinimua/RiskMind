"""当前子 Agent 步骤输入与执行审计契约。"""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from .contracts import Identity, OperationType


class AgentOperationInput(BaseModel):
    """多步任务协议；步骤属于任务，不能伪装成新的正式任务。"""
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal[4] = 4
    investigation_id: Identity
    round_id: Identity
    plan_id: Identity
    task_id: Identity | None = None
    operation_type: OperationType
    capability: str | None = None
    tool_name: Identity | None = None
    candidate_request: dict | None = None
    tool_limits: dict = Field(default_factory=dict)
    model_name: Identity | None = None
    prompt_version: Identity | None = None
    execution_refs: tuple[Identity, ...] = ()
    step_id: Identity
    task_refs: tuple[Identity, ...] = ()

    @model_validator(mode="after")
    def validate_stage(self):
        if len(set(self.execution_refs)) != len(self.execution_refs) or len(set(self.task_refs)) != len(self.task_refs):
            raise ValueError("正式结果引用不能重复")
        if self.operation_type in (OperationType.OBSERVATION, OperationType.OBSERVATION_MODEL):
            if self.task_id is not None or not self.task_refs:
                raise ValueError("解释必须关联正式任务结果")
        elif self.task_id is None or self.task_refs:
            raise ValueError("子 Agent 步骤必须关联正式任务")
        if self.operation_type == OperationType.TOOL_EXECUTION:
            if self.tool_name is None or self.candidate_request is None or self.capability is None:
                raise ValueError("工具步骤必须保存工具、请求及能力")
            if self.model_name is not None or self.prompt_version is not None or self.execution_refs:
                raise ValueError("工具步骤不保存模型协议或任务汇总引用")
        elif self.operation_type not in (OperationType.AGENT_CONTEXT, OperationType.AGENT_MODEL, OperationType.AGENT_RESULT, OperationType.OBSERVATION, OperationType.OBSERVATION_MODEL):
            raise ValueError("子 Agent 不使用旧请求形成阶段")
        elif self.model_name is None or self.prompt_version is None:
            raise ValueError("模型步骤必须固定模型协议")
        elif self.tool_name is not None or self.candidate_request is not None or self.capability is not None:
            raise ValueError("模型及汇总步骤不预填工具请求")
        if self.operation_type == OperationType.AGENT_MODEL and self.execution_refs:
            raise ValueError("模型步骤不承担任务结果关联")
        if self.operation_type in (OperationType.AGENT_RESULT, OperationType.OBSERVATION, OperationType.OBSERVATION_MODEL) and self.tool_limits:
            raise ValueError("汇总步骤不承担工具执行配置")
        return self


class ToolAttemptAttribution(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal[2] = 2
    investigation_id: Identity
    round_id: Identity
    actor_id: Identity
    action: Literal["investigation:continue"] = "investigation:continue"
    tool_limits: dict = Field(default_factory=dict)

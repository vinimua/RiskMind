"""任务调查结果与工具执行事实分开；来源继续使用现有证据引用契约。"""

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from risk_platform.workflow.observation import Finding


class AgentAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    status: Literal["COMPLETED", "PARTIAL", "FAILED"]
    findings: tuple[Finding, ...] = Field(max_length=64)
    unresolved_questions: tuple[str, ...] = Field(max_length=64)
    stop_reason: str = Field(min_length=1, max_length=2000)


class AgentResult(AgentAnswer):
    task_id: str = Field(min_length=1)
    agent_name: str = Field(min_length=1)
    execution_refs: tuple[str, ...]
    model_calls: int = Field(ge=0)
    tool_calls: int = Field(ge=0)
    tokens_used: int = Field(ge=0)

    @model_validator(mode="after")
    def unique_executions(self):
        if len(set(self.execution_refs)) != len(self.execution_refs):
            raise ValueError("任务不能重复引用同一次工具执行")
        return self

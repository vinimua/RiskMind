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


class AgentFindingDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    statement: str = Field(min_length=1, max_length=4000)
    sources: tuple[str, ...] = Field(min_length=1, max_length=32)


class TaskProgress(BaseModel):
    """继续取证时随任意工具调用提交的增量记录，不作为正式证据。"""
    model_config = ConfigDict(extra="forbid", frozen=True)
    analyses: tuple[AgentFindingDraft, ...] = ()
    resolved_question_ids: tuple[str, ...] = ()
    unresolved_questions: tuple[str, ...] = ()


class AgentAnswerDraft(AgentAnswer):
    """模型只选择短编号，正式结果由服务端解析引用后生成。"""
    findings: tuple[AgentFindingDraft, ...] = Field(max_length=64)


class AgentResult(AgentAnswer):
    # CANCELLED 只能由服务端控制事实产生，不进入模型的 AgentAnswer 协议。
    status: Literal["COMPLETED", "PARTIAL", "FAILED", "CANCELLED"]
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

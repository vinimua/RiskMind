"""8A 账本契约：逻辑工作、调用尝试与已提交产物分别建模。"""

import hashlib
import json
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, model_validator

from risk_platform.workflow.contracts import InitialPlanningInput, InvestigationPlan, TaskStatus


Identity = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=128, pattern=r"^\S+$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class LedgerContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal[1] = 1


def canonical_json(value: BaseModel) -> str:
    """对象键排序，列表及正文原样保留；NaN/Infinity 不允许进入摘要。"""
    return json.dumps(value.model_dump(mode="json"), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def input_digest(value: BaseModel) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


class InvestigationRecord(LedgerContract):
    investigation_id: Identity
    created_by: Identity  # 审计身份，不是读取或恢复权限凭据。
    planning_input: InitialPlanningInput


class RoundRecord(LedgerContract):
    investigation_id: Identity
    round_id: Identity
    round_number: int = Field(gt=0, strict=True)


class SubagentBudget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    context_window: int = Field(default=32768, gt=3072, strict=True)
    input_limit: int = Field(default=24000, gt=0, strict=True)
    compact_at: int | None = Field(default=None, gt=0, strict=True)


class AcceptedPlan(LedgerContract):
    schema_version: Literal[5, 6] = 6
    investigation_id: Identity
    round_id: Identity
    plan_id: Identity
    plan_version: int = Field(gt=0, strict=True)
    plan: InvestigationPlan
    task_concurrency: int = Field(default=2, ge=1, le=8, strict=True)
    token_budget: int = Field(default=100000, gt=0, strict=True)
    subagent_budget: SubagentBudget | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def pending_unique_tasks(self) -> Self:
        if any((task.agent_arguments is not None) != (self.schema_version == 6) for task in self.plan.tasks):
            raise ValueError("v6 计划必须完整保存工具参数，v5 历史计划不得添加参数")
        ids = [task.task_id for task in self.plan.tasks]
        for key in ids:
            TypeAdapter(Identity).validate_python(key)
        if not ids or len(ids) != len(set(ids)) or any(t.status != TaskStatus.PENDING for t in self.plan.tasks):
            raise ValueError("接受的计划必须包含身份唯一且全部 PENDING 的正式任务")
        if sum(task.agent_definition.max_tokens for task in self.plan.tasks) > self.token_budget:
            raise ValueError("任务获配额度之和超过本轮预算")
        return self


class RoundProgression(LedgerContract):
    """已接受的轮次推进结果；引用正式 Observation，不复制模型解释。"""
    root_run_id: Identity
    source_run_id: Identity
    investigation_id: Identity
    source_round_id: Identity
    observation_result_id: Identity
    next_round_id: Identity | None = None
    next_run_id: Identity | None = None
    next_plan_id: Identity | None = None
    stop_reason: str | None = None

    @model_validator(mode="after")
    def complete_transition(self) -> Self:
        targets = (self.next_round_id, self.next_run_id, self.next_plan_id)
        if not (all(targets) and self.stop_reason is None or
                all(t is None for t in targets) and self.stop_reason and self.stop_reason.strip()):
            raise ValueError("推进必须有完整后继身份，停止必须有原因")
        return self


class OperationType(StrEnum):
    TOOL_EXECUTION = "TOOL_EXECUTION"
    OBSERVATION = "OBSERVATION"
    OBSERVATION_MODEL = "OBSERVATION_MODEL"
    AGENT_CONTEXT = "AGENT_CONTEXT"
    AGENT_MODEL = "AGENT_MODEL"
    AGENT_RESULT = "AGENT_RESULT"


def operation_key(value) -> str:
    """身份摘要不包含业务输入；相同逻辑身份的输入变化必须触发冲突。"""
    return operation_identity_key(value.investigation_id, value.round_id, value.plan_id,
                                  value.task_id, value.operation_type, step_id=value.step_id)


def operation_identity_key(investigation_id, round_id, plan_id, task_id, operation_type, *, step_id) -> str:
    """只根据逻辑操作身份定位历史；不需要当前模型配置。"""
    identity = [investigation_id, round_id, plan_id, task_id, OperationType(operation_type).value]
    identity.append(step_id)
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


class AttemptStatus(StrEnum):
    STARTED = "STARTED"
    COMMITTED = "COMMITTED"
    FAILED = "FAILED"
    UNCERTAIN = "UNCERTAIN"

"""当前账本身份、业务输入和正式计划的契约。"""
import pytest
from risk_platform.agents.subagents import AgentDefinition
from risk_platform.workflow.contracts import InitialPlanningInput, InvestigationPlan, InvestigationTask
from risk_platform.workflow.persistence.contracts import AcceptedPlan, InvestigationRecord, OperationType, canonical_json, input_digest, operation_key
from risk_platform.workflow.persistence.business_inputs import AgentOperationInput


def investigation():
    return InvestigationRecord(investigation_id="I", created_by="actor", planning_input=InitialPlanningInput(
        user_query={"query":"调查"}, available_capabilities=["KNOWLEDGE_RETRIEVAL"]))


def accepted_plan():
    definition = AgentDefinition(name="knowledge", description="查背景", tools=("knowledge_search",), model="inherit",
        max_model_calls=4, max_tool_calls=3, max_tokens=20000, timeout_seconds=60, system_prompt="调查指定任务")
    return AcceptedPlan(schema_version=5, investigation_id="I", round_id="R", plan_id="P", plan_version=1,
        plan=InvestigationPlan(goal="调查", tasks=[InvestigationTask(task_id="T0", objective="查历史",
            expected_result="线索", agent_name=definition.name, agent_definition=definition)]))


def operation(**changes):
    value = dict(investigation_id="I", round_id="R", plan_id="P", task_id="T0", step_id="tool-0",
        operation_type=OperationType.TOOL_EXECUTION, tool_name="knowledge_search", capability="KNOWLEDGE_RETRIEVAL",
        candidate_request={"query":"历史案例","top_k":1}, tool_limits={"knowledge_search":{}})
    return AgentOperationInput(**(value | changes))


def test_business_input_changes_digest_but_not_operation_identity():
    first = operation()
    changed = operation(candidate_request={"query":"另一个问题","top_k":1})
    assert operation_key(first) == operation_key(changed)
    assert input_digest(first) != input_digest(changed)
    assert operation_key(first) != operation_key(operation(step_id="tool-1"))


def test_current_protocol_rejects_old_version_and_context():
    for extra in ({"schema_version":1}, {"context":{"actor_id":"actor"}}):
        with pytest.raises(ValueError):
            operation(**extra)


def test_accepted_plan_pins_executor_and_definition():
    plan = accepted_plan()
    assert plan.plan.tasks[0].agent_name == plan.plan.tasks[0].agent_definition.name
    assert canonical_json(plan).encode("utf-8")

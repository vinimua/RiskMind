"""用户继续要求进入真实规划输入；预算和取消状态由服务端约束。"""
import json
import pytest
from pydantic import ValidationError
from risk_platform.agents.investigation import initial_planning_request
from risk_platform.execution.agent_contracts import AgentAnswer
from risk_platform.workflow.contracts import InitialPlanningInput, InvestigationPlan, InvestigationTask
from risk_platform.workflow.persistence.contracts import AcceptedPlan, SubagentBudget, canonical_json
from risk_platform.agents.subagents import AgentDefinition


def test_user_continuation_instruction_reaches_planner():
    source = InitialPlanningInput(user_query={"query": "调查", "model_id": "M"},
        available_capabilities=["KNOWLEDGE_RETRIEVAL"])
    messages, _ = initial_planning_request(source, agent_catalogue=[], resumable_agents=[dict(
        agent_id="A1", agent_name="investigator", objective="旧目标", status="CANCELLED",
        user_authorized_continuation="继续尚未完成的查询")])
    value = json.loads(messages[1]["content"])
    assert value["resumable_agents"][0]["user_authorized_continuation"] == "继续尚未完成的查询"
    assert "必须选择" in messages[0]["content"]
    assert "task_output_rule" not in value


def test_round_allocations_cannot_exceed_server_budget():
    definition = AgentDefinition(name="reader", description="读取", tools=("knowledge_search",), model="inherit",
        max_model_calls=2, max_tool_calls=2, max_tokens=20000, timeout_seconds=30, system_prompt="调查")
    plan = InvestigationPlan(goal="调查", tasks=[InvestigationTask(objective="查询", expected_result="结果",
        agent_name="reader", agent_definition=definition) for _ in range(2)])
    with pytest.raises(ValidationError, match="额度之和"):
        AcceptedPlan(schema_version=5, investigation_id="I", round_id="R", plan_id="P", plan_version=1, plan=plan, token_budget=39999)
    accepted = AcceptedPlan(schema_version=5, investigation_id="I", round_id="R", plan_id="P", plan_version=1,
        plan=plan, token_budget=40000)
    assert accepted.task_concurrency == 2
    assert "subagent_budget" not in json.loads(canonical_json(accepted))
    pinned = accepted.model_copy(update={"subagent_budget": SubagentBudget(
        context_window=1000000, input_limit=32000, compact_at=25000)})
    assert AcceptedPlan.model_validate_json(canonical_json(pinned)).subagent_budget == pinned.subagent_budget


def test_model_cannot_claim_user_cancellation():
    with pytest.raises(ValidationError):
        AgentAnswer(status="CANCELLED", findings=[], unresolved_questions=[], stop_reason="伪造用户决定")

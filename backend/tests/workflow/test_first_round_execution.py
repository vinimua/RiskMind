"""任务节点只负责顺序收集结果；真实模型、工具与恢复由账本集成测试覆盖。"""
import asyncio
import pytest
from risk_platform.agents import subagents
from risk_platform.execution.agent_contracts import AgentResult
from risk_platform.workflow.nodes import task_execution
from workflow_test_helpers import state
from test_observation import execution


@pytest.mark.parametrize("first_status", ["COMPLETED", "FAILED", "PARTIAL"])
def test_task_node_preserves_order_and_does_not_mutate_accepted_plan(monkeypatch, first_status):
    source = state(2)
    seen = []
    agent, call, sessions = object(), object(), object()
    async def execute(task, planning_input, **options):
        seen.append(task.task_id)
        assert options == dict(goal=source["investigation_plan"].goal,agent=agent,call=call,sessions=sessions)
        assert planning_input == source["planning_input"]
        facts = [] if task.task_id == "T0" and first_status != "COMPLETED" else [execution(int(task.task_id[1:]),empty=True)]
        outcome = AgentResult(task_id=task.task_id,agent_name=task.agent_name,
            status=first_status if task.task_id == "T0" else "COMPLETED",findings=(),unresolved_questions=(),
            stop_reason="测试完成",execution_refs=tuple(item.execution_id for item in facts),model_calls=1,
            tool_calls=len(facts),tokens_used=100)
        return outcome,facts
    monkeypatch.setattr(subagents,"execute_task",execute)
    update = asyncio.run(task_execution(source,investigation_agent=agent,call=call,sessions=sessions))
    assert seen == ["T0", "T1"]
    assert [item.task_id for item in update["agent_results"]] == seen
    assert [task.status.value for task in update["investigation_plan"].tasks] == [first_status,"COMPLETED"]
    assert all(task.status == "PENDING" for task in source["investigation_plan"].tasks)
    assert source["agent_results"] == [] and source["task_execution_results"] == []
    assert tuple(item.execution_id for item in update["task_execution_results"]) == tuple(
        ref for outcome in update["agent_results"] for ref in outcome.execution_refs)


def test_cancellation_stops_following_tasks_without_returning_partial_state(monkeypatch):
    source,seen = state(2),[]
    async def cancel(task,*args,**kwargs):
        seen.append(task.task_id)
        raise asyncio.CancelledError()
    monkeypatch.setattr(subagents,"execute_task",cancel)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(task_execution(source,investigation_agent=object(),call=object(),sessions=object()))
    assert seen == ["T0"] and source["task_execution_results"] == []

import asyncio
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from risk_platform.workflow.runtime import InvestigationAccessError

from risk_platform.workflow.contracts import (
    CapabilityType,
    InitialPlanningInput,
    UserQuery,
)
from risk_platform.workflow.graph import _route_after_observation, build_investigation_graph
from risk_platform.workflow.invocation import InvestigationInvocation
from test_runtime import make_runtime


def _graph():
    return build_investigation_graph(object(), session_factory=object(), checkpointer=InMemorySaver())


def _planning_input() -> InitialPlanningInput:
    return InitialPlanningInput(
        user_query=UserQuery(query="为什么 KS 下降？", model_id="credit_v3"),
        available_capabilities=list(CapabilityType),
    )


@pytest.mark.parametrize("missing", ["session_factory", "checkpointer"])
def test_graph_requires_persistence_dependencies(missing):
    dependencies = {"session_factory": object(), "checkpointer": InMemorySaver()}
    dependencies[missing] = None
    with pytest.raises(ValueError, match="账本会话与检查点"):
        build_investigation_graph(object(), **dependencies)


def test_single_persistent_topology() -> None:
    graph = _graph()
    assert set(graph.get_graph().nodes) == {
        "__start__", "prepare_plan", "read_skill", "task_execution", "observation", "__end__",
    }
    # 恢复模块只能提供执行机制，不能再构造自己的 StateGraph。
    import ast
    import inspect
    from risk_platform.workflow import runner, planning, phase_execution, run_guard, checkpoints
    for module in (runner, planning, phase_execution, run_guard, checkpoints):
        tree = ast.parse(inspect.getsource(module))
        assert not any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                       and node.func.id == "StateGraph" for node in ast.walk(tree))
        assert not hasattr(module, "RecoveryState")
    # 读取循环必须在唯一主图中可见，业务模块不得再创建或调用子图。
    edges = {(edge.source, edge.target) for edge in graph.get_graph().edges}
    assert ("prepare_plan", "read_skill") in edges
    assert ("read_skill", "prepare_plan") in edges
    assert ("prepare_plan", "task_execution") in edges


def test_state_cannot_enable_retired_direct_execution() -> None:
    source = _planning_input()
    graph = _graph()
    runtime = make_runtime(source, authorize_knowledge=lambda *_: False)
    with pytest.raises(InvestigationAccessError):
        asyncio.run(graph.ainvoke({
            "planning_input": source, "mode": "RECOVERY", "run_id": "untrusted",
            "plan_id": "untrusted", "checkpoint_schema_version": 2,
        }, config={"configurable": {"thread_id": "rejected-direct"}},
           context=InvestigationInvocation(runtime=runtime)))


def test_routing_uses_round_end_not_case_completion() -> None:
    assert _route_after_observation({"round_complete": True, "investigation_status": "OPEN"}) == "round_complete"
    assert _route_after_observation({"round_complete": False, "investigation_status": "OPEN"}) == "continue"
    assert _route_after_observation({"investigation_complete": True}) == "continue"

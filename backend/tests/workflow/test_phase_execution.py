"""8D-2：唯一业务循环通过可替换的阶段执行机制运行。"""

from functools import partial

import asyncio
from workflow_test_helpers import runtime_for, tool_call

from risk_platform.execution import knowledge as registered_knowledge

import pytest

from risk_platform.workflow import nodes
from risk_platform.workflow.persistence.contracts import OperationType
from workflow_test_helpers import context, state


@pytest.mark.parametrize("change", ["tool_name", "result_version", "request"])
def test_structured_tool_result_is_validated_at_ledger_boundary(change):
    from risk_platform.workflow.persistence import repository as ledger
    from risk_platform.workflow.persistence.business_inputs import AgentOperationInput
    from risk_platform.workflow.persistence.recovery_contracts import AgentArtifact
    from risk_platform.execution.tools import KNOWLEDGE_SEARCH
    from risk_platform.execution.contracts import KnowledgeSearchToolRequest
    from test_observation import execution
    source = state(1)
    runtime = runtime_for(source["planning_input"], context())
    result = execution(empty=True).model_copy(update={"tool_name": "knowledge_search", "result_version": "1"})
    candidate = result.payload.request
    if change == "request":
        candidate = KnowledgeSearchToolRequest(query="a different request", top_k=1)
    else:
        result = result.model_copy(update={change: "wrong"})
    operation = AgentOperationInput(step_id="tool-0", investigation_id="I", round_id="R", plan_id="P",
        task_id=result.task_id, operation_type=OperationType.TOOL_EXECUTION,
        candidate_request=candidate.model_dump(mode="json"), tool_name="knowledge_search",
        capability=result.capability, tool_limits={"knowledge_search": KNOWLEDGE_SEARCH.execution_limits(runtime)})
    with pytest.raises(ValueError):
        asyncio.run(ledger._validate_artifact(None, operation, AgentArtifact(execution=result)))

"""历史授权不生成模型输入；消息投影保留一份最终回答和完整工具配对。"""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage

from risk_platform.execution.agent_contracts import AgentResult
from risk_platform.workflow.persistence.recovery_contracts import AgentArtifact
from risk_platform.workflow import subagent_history as history


@pytest.mark.parametrize("final", [True, False])
def test_final_answer_is_not_repeated_and_budget_result_is_preserved(final, monkeypatch):
    method = dict(name="method", resource="SKILL.md", digest="a" * 64, content="METHOD_BODY")
    previous = SimpleNamespace(task_id="T1", objective="旧任务", expected_result="旧目标", agent_materials=(method,))
    outcome = AgentResult(task_id="T1", agent_name="agent", status="PARTIAL", findings=(),
        unresolved_questions=("仍有缺口",), stop_reason="FINAL_MARKER", execution_refs=(),
        model_calls=1 if final else 0, tool_calls=0, tokens_used=0)
    response = AIMessage(content=json.dumps(dict(status="PARTIAL", findings=[],
        unresolved_questions=["仍有缺口"], stop_reason="FINAL_MARKER")))
    rows = [(SimpleNamespace(step_id="model-0"), AgentArtifact(message=response.model_dump(mode="json")))] if final else []
    async def execute(*_):
        return rows
    monkeypatch.setattr(history.ledger, "read_operation", lambda row: row)
    monkeypatch.setattr(history.ledger, "read_artifact", lambda row: row)
    plan = SimpleNamespace(plan_id="P", plan=SimpleNamespace(goal="总目标"))
    messages, shown = asyncio.run(history.history_messages(SimpleNamespace(execute=execute), [(previous, plan, outcome, {})]))
    content = "\n".join(m.content for m in messages)
    assert content.count("FINAL_MARKER") == 1
    assert "METHOD_BODY" not in content
    assert json.loads(messages[0].content)["method_refs"][0]["digest"] == method["digest"]
    assert len(messages) == 2
    assert shown == {}


def test_history_projection_once_produces_messages_and_reference_scope(monkeypatch):
    previous = SimpleNamespace(task_id="T1", objective="任务", expected_result="结果", agent_materials=())
    plan = SimpleNamespace(plan_id="P", plan=SimpleNamespace(goal="目标"))
    result = SimpleNamespace(execution_id="E1", tool_name="search")
    response = AIMessage(content="", tool_calls=[dict(id="call", name="search", args={})])
    outcome = AgentResult(task_id="T1", agent_name="agent", status="PARTIAL", findings=(),
        unresolved_questions=("尚未结束",), stop_reason="预算耗尽", execution_refs=("E1",),
        model_calls=1, tool_calls=1, tokens_used=0)
    async def execute(*_):
        return [(SimpleNamespace(step_id="model-0"), AgentArtifact(message=response.model_dump(mode="json")))]
    projections = []
    def project(results, **kwargs):
        projections.extend(results)
        return [dict(execution_id="E1", items=[dict(reference_id="P1", content="模型实际看到的内容")])]
    monkeypatch.setattr(history.ledger, "read_operation", lambda row: row)
    monkeypatch.setattr(history.ledger, "read_artifact", lambda row: row)
    monkeypatch.setattr(history, "project_tool_results", project)
    messages, shown = asyncio.run(history.history_messages(SimpleNamespace(execute=execute),
        [(previous, plan, outcome, {"tool-0": SimpleNamespace(execution=result)})]))
    assert projections == [result]
    page = json.loads(next(m.content for m in messages if m.type == "tool"))
    assert shown == {page["execution_id"]: {item["reference_id"] for item in page["items"]}}


@pytest.mark.parametrize("had_final_answer", [True, False])
def test_covered_final_answer_is_not_reintroduced_but_uncovered_budget_outcome_remains(had_final_answer):
    previous = SimpleNamespace(task_id="T1", objective="旧任务", expected_result="目标", agent_materials=())
    plan = SimpleNamespace(plan_id="P", plan=SimpleNamespace(goal="目标"))
    outcome = AgentResult(task_id="T1", agent_name="agent", status="PARTIAL", findings=(),
        unresolved_questions=(), stop_reason="OUTCOME_MARKER", execution_refs=(), model_calls=1,
        tool_calls=0 if had_final_answer else 1, tokens_used=1)
    async def execute(*args):
        return []
    async def scalar(*args):
        return had_final_answer
    context = dict(summary="已总结旧交互", through=dict(task_id="T1", step=0))
    messages, _ = asyncio.run(history.history_messages(SimpleNamespace(execute=execute, scalar=scalar),
        [(previous, plan, outcome, {})], context=context))
    assert any(m.type == "ai" and "OUTCOME_MARKER" in m.content for m in messages) is not had_final_answer


@pytest.mark.parametrize("known", [True, False])
def test_context_authorization_reuses_validated_history_sources_without_second_chain_walk(monkeypatch, known):
    from risk_platform.workflow import access
    from risk_platform.workflow.persistence.contracts import OperationType
    task = SimpleNamespace(task_id="T2", resume_from="R1")
    plan = SimpleNamespace(plan=SimpleNamespace(tasks=[task]))
    source = SimpleNamespace(execution_id="E1")
    checks = []
    async def get(*args):
        return plan
    async def scalar(*args):
        if known:
            raise AssertionError("已授权来源不得再次查询")
        return None
    monkeypatch.setattr(access, "_belongs", lambda *args: None)
    monkeypatch.setattr(history.ledger, "_read", lambda row, contract: row)
    monkeypatch.setattr(access, "_check_registered_result", lambda result, runtime: checks.append(result.execution_id))
    async def authorize(session, current, *, runtime):
        access._check_registered_result(source, runtime)
        return [(task, plan, SimpleNamespace(execution_refs=("E1",)), {})], [source], "model"
    monkeypatch.setattr(history, "authorize_history", authorize)
    async def forbidden(*args, **kwargs):
        raise AssertionError("同一授权中不得重复遍历续接链")
    monkeypatch.setattr(history, "history_chain", forbidden)
    operation = SimpleNamespace(task_id="T2", plan_id="P2", tool_limits={},
        operation_type=OperationType.AGENT_CONTEXT, execution_refs=("E1",) if known else ("UNKNOWN",),
        investigation_id="I")
    if known:
        asyncio.run(access._check_registered_operation(SimpleNamespace(get=get, scalar=scalar), operation, object()))
    else:
        with pytest.raises(history.ledger.LedgerIntegrityError):
            asyncio.run(access._check_registered_operation(SimpleNamespace(get=get, scalar=scalar), operation, object()))
    assert checks == ["E1"]


def test_remote_authorization_wait_rechecks_local_access(monkeypatch):
    state = dict(revoked=False, checks=0)
    @asynccontextmanager
    async def sessions():
        yield object()
    async def authorize(*args, **kwargs):
        pass
    async def local(*args, **kwargs):
        state["checks"] += 1
        if state["revoked"]:
            raise PermissionError("权限已撤销")
        return [], [SimpleNamespace(tool_name="remote", payload={})], "model"
    async def remote(runtime):
        state["revoked"] = True
    monkeypatch.setattr(history.access, "authorize_run", authorize)
    monkeypatch.setattr(history, "authorize_history", local)
    monkeypatch.setattr("risk_platform.execution.tools.tool_definition", lambda _: SimpleNamespace(authorize_reuse=remote))
    with pytest.raises(PermissionError):
        asyncio.run(history.load_authorized_history(sessions, object(), runtime=SimpleNamespace(timeout_seconds=5)))
    assert state["checks"] == 2

"""7C 的执行事实、来源链与解释失败语义；不使用真实模型。"""

import asyncio
from workflow_test_helpers import runtime_for, tool_call

from risk_platform.execution import knowledge as registered_knowledge
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from workflow_test_helpers import run_phase
from risk_platform.workflow.invocation import InvestigationInvocation
from risk_platform.execution.contracts import (
    ExecutionError, KnowledgeExecutionContext, KnowledgeExecutionPayload, KnowledgeSearchToolRequest, TaskExecutionResult,
)
from risk_platform.knowledge.context_resolution import ContextResolutionResult
from risk_platform.knowledge.contracts import KnowledgeHit, KnowledgeSourceRef
from risk_platform.knowledge.indexing.profiles import IndexProfile
from risk_platform.knowledge.retrieval import DenseChildRetrievalResult, RetrievedKnowledgeHit
from risk_platform.knowledge.serving_contracts import KnowledgeContext, RetrievalRouteSnapshot
from risk_platform.workflow import nodes
from risk_platform.workflow.contracts import CapabilityType, InitialPlanningInput, InvestigationPlan, InvestigationTask, TaskStatus, UserQuery
from test_runtime import make_runtime
from risk_platform.workflow.observation import (
    ObservationDraft, ObservationIntegrityError, validate_round_inputs,
)


def execution(index=0, status="SUCCEEDED", empty=False):
    now = datetime.now(timezone.utc)
    payload = None
    error = None
    if status == "SUCCEEDED":
        snapshot = RetrievalRouteSnapshot(index_profile=IndexProfile.PARENT_CHILD, collection="pc", route_version=1)
        hit = KnowledgeHit(source=KnowledgeSourceRef(document_id=f"D{index}", document_version="v1", chunk_id=f"C{index}"),
                           document_type="INCIDENT_REPORT", title="历史报告", section_path="根因", content="标签未成熟", rank=1)
        retrieved = DenseChildRetrievalResult(snapshot=snapshot, hits=() if empty else (RetrievedKnowledgeHit(hit=hit, score=.8),))
        resolved = ContextResolutionResult(snapshot=snapshot, contexts=() if empty else (
            KnowledgeContext(context_id=f"P{index}", content="历史案例中标签未成熟导致指标低估。", supporting_hits=(hit,)),))
        payload = KnowledgeExecutionPayload(request=KnowledgeSearchToolRequest(query="历史案例", top_k=1),
                                            retrieved=retrieved, resolved=resolved)
    else:
        error = ExecutionError(category="DEPENDENCY" if status=="FAILED" else "AUTHORIZATION",
                               code="DEPENDENCY_FAILURE" if status=="FAILED" else "TOOL_NOT_AUTHORIZED",
                               message="执行未能完成", retryable=False)
    return TaskExecutionResult(tool_name="knowledge_search", result_version="1", execution_id=f"E{index}", task_id=f"T{index}", capability="KNOWLEDGE_RETRIEVAL",
                               status=status, started_at=now, completed_at=now, payload=payload, error=error)


def current(results):
    from workflow_test_helpers import state
    from risk_platform.execution.agent_contracts import AgentResult
    value = state(len(results))
    for task, result in zip(value["investigation_plan"].tasks, results):
        task.status = TaskStatus.COMPLETED if result.status == "SUCCEEDED" else TaskStatus.FAILED
    value["task_execution_results"] = results
    value["agent_results"] = [AgentResult(task_id=r.task_id, agent_name="knowledge",
        status="COMPLETED" if r.status == "SUCCEEDED" else "FAILED", findings=(), unresolved_questions=(),
        stop_reason="已结算", execution_refs=(r.execution_id,), model_calls=1, tool_calls=1, tokens_used=0) for r in results]
    value["planning_input"] = value["planning_input"].model_copy(update={"user_query": UserQuery(query="为什么下降？")})
    return value


def draft(results):
    available = next(r for r in results if r.payload and r.payload.resolved.contexts)
    context = available.payload.resolved.contexts[0]
    return {"findings": [{"statement": "Historical labels can underestimate metrics; current case unverified",
              "sources": [{"execution_id": available.execution_id, "context_id": context.context_id,
                           "source": context.supporting_hits[0].source.model_dump(mode="json"),
                           "quote": context.content}]}],
            "unresolved_questions": ["Are current labels mature?"], "action": "CONTINUE"}



def run(results, data=None, failure=None):
    class Agent:
        async def observe_round(self, *_, **__):
            if failure:
                raise failure
            return ObservationDraft.model_validate(data if data is not None else draft(results))
    return asyncio.run(nodes.observation(current(results), investigation_agent=Agent(), runtime_context=runtime_for((current(results))["planning_input"], KnowledgeExecutionContext(
        actor_id="trusted", index_profile=IndexProfile.PARENT_CHILD)), observation_phase=run_phase))['observation']


def test_observation_validates_round_once_before_entering_stage(monkeypatch):
    calls = []
    original = nodes.validate_round_inputs
    def validate(plan, results, **kwargs):
        calls.append(True)
        return original(plan, results, **kwargs)
    monkeypatch.setattr(nodes, "validate_round_inputs", validate)
    assert run([execution()]).status == "SUCCEEDED"
    assert len(calls) == 1


def test_mixed_results_keep_failure_facts_and_traceable_historical_finding():
    results = [execution(), execution(1, "FAILED"), execution(2, "REJECTED"), execution(3, empty=True)]
    observed = run(results)
    assert observed.status == "SUCCEEDED" and observed.error is None
    assert observed.knowledge_scope == "TOOL_RESULTS_ONLY"
    assert [s.outcome for s in observed.execution_summaries] == ["RESULT_AVAILABLE", "EXECUTION_FAILED", "EXECUTION_REJECTED", "EMPTY_RESULT"]
    assert len(observed.execution_summaries) == 4 and observed.unresolved_questions  # 三项系统缺口 + 一项模型建议的信息缺口。
    source = observed.findings[0].sources[0]
    assert source.execution_id == "E0" and source.context_id == "P0" and source.source.chunk_id == "C0"
    assert observed.observation_id.startswith("obs-") and observed.created_at.tzinfo




def test_tool_projection_preserves_states_and_sources_without_mutating_results():
    import json
    from risk_platform.core.token_budget import estimate_tokens
    from risk_platform.workflow.observation import project_tool_results
    results = [execution(), execution(1, empty=True), execution(2, "FAILED"), execution(3, "REJECTED")]
    before = [r.model_dump_json() for r in results]
    projected = project_tool_results(results, max_tokens=4000)
    assert [item["outcome"] for item in projected] == [
        "RESULT_AVAILABLE", "EMPTY_RESULT", "EXECUTION_FAILED", "EXECUTION_REJECTED"]
    assert projected[0]["items"][0]["content"] == results[0].payload.resolved.contexts[0].content
    assert projected[0]["items"][0]["sources"][0] == results[0].payload.resolved.contexts[0].supporting_hits[0].source.model_dump(mode="json")
    assert projected[0]["tool_name"] == "knowledge_search"
    assert projected[0]["reference_schema"]
    child = project_tool_results(results, max_tokens=4000, include_reference_schema=False)
    assert all("reference_schema" not in item for item in child)
    assert child[0]["items"] == projected[0]["items"]
    assert projected[2]["error"]["retryable"] is False
    assert estimate_tokens(json.dumps(projected, ensure_ascii=False, separators=(",", ":"))) <= 4000
    assert [r.model_dump_json() for r in results] == before


def test_tool_projection_omits_whole_context_instead_of_changing_meaning():
    from risk_platform.workflow.observation import project_tool_results
    result = execution()
    full = project_tool_results([result], max_tokens=None, context_tokens=1, include_reference_schema=False)
    assert full[0]["items"][0]["content"] == result.payload.resolved.contexts[0].content
    from risk_platform.workflow.observation import result_page
    assert full[0]["items"] == result_page(result)["items"]
    projected = project_tool_results([result], context_tokens=1)
    assert projected[0]["items"] == []
    assert projected[0]["omitted_items"] == 1
    assert projected[0]["outcome"] == "RESULT_AVAILABLE"  # 省略不是零命中。
    assert result.payload.resolved.contexts  # 完整材料仍在权威结果中。


def test_projection_cannot_drop_failed_execution_to_meet_budget():
    from risk_platform.core.token_budget import ContextBudgetExceeded
    from risk_platform.workflow.observation import project_tool_results
    with pytest.raises(ContextBudgetExceeded):
        project_tool_results([execution(), execution(1, "FAILED")], max_tokens=1)


def test_observation_input_budget_failure_is_visible_as_inconclusive():
    from risk_platform.core.token_budget import ContextBudgetExceeded
    observed = run([execution()], failure=ContextBudgetExceeded("internal details"))
    assert observed.status == "INCONCLUSIVE"
    assert observed.error.code == "OBSERVATION_INPUT_BUDGET_EXCEEDED"
    assert "internal details" not in observed.model_dump_json()


@pytest.mark.parametrize("status,empty,outcome", [("SUCCEEDED", True, "EMPTY_RESULT"),
                                                  ("FAILED", False, "EXECUTION_FAILED"),
                                                  ("REJECTED", False, "EXECUTION_REJECTED")])
def test_no_available_knowledge_never_calls_explanation_model(status, empty, outcome):
    result = execution(status=status, empty=empty)
    observed = run([result], failure=AssertionError("不应调用模型"))
    assert observed.status == "INCONCLUSIVE" and observed.error.code == "NO_KNOWLEDGE_AVAILABLE"
    assert not observed.findings and observed.action == "STOP"
    assert observed.execution_summaries[0].outcome == outcome


@pytest.mark.parametrize("fault", ["unknown", "duplicate", "incomplete", "wrong-context", "wrong-source", "wrong-quote", "failure-source"])
def test_invalid_draft_rejects_entire_interpretation(fault, caplog):
    results = [execution(), execution(1, "FAILED")]
    data = draft(results)
    finding = data["findings"][0]
    if fault == "unknown":
        finding["sources"][0]["execution_id"] = "old-round-execution"
    elif fault == "duplicate":
        finding["sources"].append(dict(finding["sources"][0]))
    elif fault == "incomplete":
        finding["sources"] = []
    elif fault == "wrong-context":
        finding["sources"][0]["context_id"] = "OTHER"
    elif fault == "wrong-source":
        finding["sources"][0]["source"]["document_version"] = "v999"
    elif fault == "wrong-quote":
        finding["sources"][0]["quote"] = "不存在的引文"
    else:
        finding["sources"][0]["execution_id"] = "E1"
    observed = run(results, data)
    assert observed.status == "INCONCLUSIVE" and observed.error.code == "OBSERVATION_INVALID"
    assert not observed.findings and observed.action == "STOP"
    if fault == "wrong-quote":
        assert "stage=formal_observation" in caplog.text and "unsupported_reference" in caplog.text
        assert "不存在的引文" not in caplog.text


@pytest.mark.parametrize("field", ["observation_id", "status", "created_at", "root_cause", "hypotheses", "evidence"])
def test_model_cannot_add_system_identity_or_root_cause_fields(field):
    results = [execution()]
    data = {**draft(results), field: "forged"}
    assert run(results, data).error.code == "OBSERVATION_INVALID"


@pytest.mark.parametrize("failure,code", [(TimeoutError("secret"), "OBSERVATION_TIMEOUT"),
                                         (ValueError("secret"), "OBSERVATION_INVALID"),
                                         (RuntimeError("secret"), "OBSERVATION_FAILED")])
def test_model_failure_has_no_partial_draft_and_no_secret(failure, code):
    observed = run([execution()], failure=failure)
    assert observed.status == "INCONCLUSIVE" and observed.error.code == code
    assert not observed.findings and "secret" not in observed.model_dump_json()


@pytest.mark.parametrize("fault", ["missing", "duplicate-task", "duplicate-execution", "wrong-task", "status"])
def test_round_input_corruption_rejected_before_model(fault):
    results = [execution(), execution(1)]
    state = current(results)
    if fault == "missing":
        state["investigation_plan"].tasks[0].status = TaskStatus.PENDING
    elif fault == "duplicate-task":
        state["investigation_plan"].tasks[1].task_id = "T0"
    elif fault == "duplicate-execution":
        results[1] = results[1].model_copy(update={"execution_id": "E0"})
    elif fault == "wrong-task":
        results[1] = results[1].model_copy(update={"task_id": "OTHER"})
    else:
        state["investigation_plan"].tasks[0].status = TaskStatus.PENDING
    with pytest.raises(ObservationIntegrityError):
        validate_round_inputs(state["investigation_plan"], results)


def test_cancellation_propagates():
    with pytest.raises(asyncio.CancelledError):
        run([execution()], failure=asyncio.CancelledError())


def test_actual_deadline_without_partial_output():
    import time
    results = [execution()]
    class Slow:
        async def observe_round(self, *_, **__):
            await asyncio.sleep(.04)
            return ObservationDraft.model_validate(draft(results))
    ctx = KnowledgeExecutionContext(actor_id="a", index_profile=IndexProfile.PARENT_CHILD, timeout_seconds=.001)
    result = asyncio.run(nodes.observation(current(results), investigation_agent=Slow(), runtime_context=runtime_for((current(results))["planning_input"], ctx), observation_phase=run_phase))
    assert result["observation"].error.code == "OBSERVATION_TIMEOUT"


@pytest.mark.parametrize("bad_model", [False, True])
def test_business_observation_does_not_close_case_or_change_execution_results(monkeypatch, bad_model):
    results = [execution()]
    state = current(results)
    class Agent:
        async def observe_round(self, *_, **__):
            if bad_model:
                raise ValueError("private")
            return ObservationDraft.model_validate(draft(results))
    update = asyncio.run(nodes.observation(state, investigation_agent=Agent(),
        runtime_context=runtime_for(state["planning_input"], KnowledgeExecutionContext(
            actor_id="a", index_profile=IndexProfile.PARENT_CHILD)), observation_phase=run_phase))
    output = state | update | {"round_complete": True, "investigation_status": "OPEN"}
    assert output["round_complete"] is True and output["investigation_status"] == "OPEN"
    assert output["task_execution_results"] == [
        r.model_copy(update={"tool_name": "knowledge_search", "result_version": "1"}) for r in results
    ]
    assert output["observation"].status == ("INCONCLUSIVE" if bad_model else "SUCCEEDED")
    assert "hypotheses" not in output and "investigation_complete" not in output


def test_source_quote_must_belong_to_same_execution_even_if_context_id_repeats():
    results = [execution(), execution(1)]
    data = draft(results)
    data["findings"][0]["sources"][0]["source"] = results[1].payload.retrieved.hits[0].hit.source.model_dump(mode="json")
    assert run(results, data).error.code == "OBSERVATION_INVALID"


def test_invalid_second_finding_does_not_keep_valid_first_finding():
    import copy
    results = [execution()]
    data = draft(results)
    bad = copy.deepcopy(data["findings"][0])
    bad["sources"][0]["quote"] = "模型虚构的引文"
    data["findings"].append(bad)
    observed = run(results, data)
    assert observed.status == "INCONCLUSIVE" and observed.findings == ()


def test_explanation_input_copy_cannot_replace_authoritative_result():
    results = [execution()]
    original_text = results[0].payload.resolved.contexts[0].content
    class MutatingAgent:
        async def observe_round(self, plan, supplied, **options):
            # 模拟调用方代码误改模型嵌套对象；系统校验仍须对照原输入，而非此副本。
            supplied[0].payload.resolved.contexts[0].supporting_hits[0].source.document_version = "forged"
            data = draft(supplied)
            return ObservationDraft.model_validate(data)
    output = asyncio.run(nodes.observation(current(results), investigation_agent=MutatingAgent(),
        runtime_context=runtime_for((current(results))["planning_input"], KnowledgeExecutionContext(actor_id="a", index_profile=IndexProfile.PARENT_CHILD)), observation_phase=run_phase))
    assert output["observation"].error.code == "OBSERVATION_INVALID"
    assert results[0].payload.resolved.contexts[0].content == original_text
    assert results[0].payload.retrieved.hits[0].hit.source.document_version == "v1"


def test_saved_result_pages_preserve_full_items_and_explicit_end():
    from risk_platform.workflow.observation import result_page
    from risk_platform.core.token_budget import ContextBudgetExceeded
    result = execution()
    page = result_page(result)
    assert page["execution_id"] == result.execution_id and page["status"] == "SUCCEEDED"
    assert page["items"][0]["reference_id"] == "P0"
    assert page["next_item"] is None and page["total_items"] == 1
    with pytest.raises(ContextBudgetExceeded):
        result_page(result, max_tokens=10)
    with pytest.raises(ValueError):
        result_page(result, start_item=2)


def test_saved_failed_result_page_does_not_turn_failure_into_empty_success():
    from risk_platform.workflow.observation import result_page
    page = result_page(execution(status="FAILED"))
    assert page["status"] == "FAILED" and page["items"] == []
    assert page["error"]["code"] == "DEPENDENCY_FAILURE" and page["next_item"] is None


def test_observer_filters_reads_and_validates_visible_evidence(monkeypatch):
    import json
    from openai.types.chat import ChatCompletionMessage
    from risk_platform.agents import investigation
    from risk_platform.workflow.observation import ObservationResponseError

    results = [execution(0), execution(1)]
    state = current(results)
    outcomes = state["agent_results"]
    outcomes[0] = outcomes[0].model_copy(update={"findings": ObservationDraft.model_validate(draft(results)).findings})
    seen = []

    def create(**request):
        seen.append(request)
        name, arguments = steps.pop(0)
        message = ChatCompletionMessage(role="assistant", content=None, tool_calls=[
            dict(id=str(len(seen)), type="function", function=dict(name=name, arguments=json.dumps(arguments)))])
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason="tool_calls", message=message)])

    agent = investigation.InvestigationAgent(SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=create))), "test-model", tool_model=None)

    async def step(index, digest, generate):
        return await generate()

    def observe():
        return asyncio.run(agent.observe_round(state["investigation_plan"], results,
            agent_results=outcomes, model_step=step))

    submit = ("submit_observation", draft(results[1:]))
    steps = [submit]
    with pytest.raises(ObservationResponseError, match="reference_not_presented"):
        observe()
    initial = json.loads(seen[0]["messages"][1]["content"])
    assert [row["execution_id"] for row in initial["executions"]] == ["E0"]
    assert "E1" not in json.dumps(initial) and "execution_refs" not in json.dumps(initial)
    assert [t["function"]["name"] for t in seen[0]["tools"]] == ["submit_observation","read_execution_result"]
    read = "read_execution_result"
    for args in ({"execution_id":"foreign"}, {"task_id":"T1","execution_id":"E1"},
                 {"task_id":"T1","observation_progress":{"analyses":[{"statement":"x",
                 "sources":[{"execution_id":"E1","reference_id":"P1"}]}]}}):
        steps = [(read,args)]
        with pytest.raises(ValueError):
            observe()
    steps = [(read,dict(task_id="T1",observation_progress=dict(unresolved_questions=["check"]))),
             (read,dict(execution_id="E1",observation_progress=dict(resolved_question_ids=["Q1"],
                 analyses=[dict(statement="note",sources=[dict(execution_id="E0",reference_id="P0")])]))),submit]
    assert observe().findings[0].sources[0].execution_id == "E1"
    messages = seen[-1]["messages"]
    assert json.loads(messages[1]["content"])["working_memory"]["analyses"][0]["statement"] == "note"
    assert json.loads(messages[1]["content"])["working_memory"]["unresolved_questions"] == []
    assert "observation_progress" not in json.dumps(messages[2:])
    assert json.loads(messages[-1]["content"])["items"][0]["reference_id"] == "P1"
    from risk_platform.core.token_budget import request_tokens
    # 预算仅比原请求少一个 token，引用仍在任务里，移出的正文不能支持新结论。
    limit = request_tokens(seen[0]["messages"], seen[0]["tools"]) - 1
    with monkeypatch.context() as limited:
        limited.setattr(investigation, "OBSERVATION_INPUT", limit)
        steps = [("submit_observation", draft(results))]
        with pytest.raises(ObservationResponseError, match="reference_not_presented"):
            observe()
        assert json.loads(seen[-1]["messages"][1]["content"])["executions"] == []
    monkeypatch.setattr(investigation, "OBSERVATION_READS", 1)
    steps = [(read,dict(task_id="T1")), (read,dict(execution_id="E1"))]
    with pytest.raises(ObservationResponseError, match="read_limit"):
        observe()
    assert len(seen[-1]["tools"]) == 1


def test_compressed_round_keeps_locators_and_requires_visible_prior_page(monkeypatch):
    import json
    from risk_platform.agents import investigation
    from risk_platform.workflow.observation import complete_observation, ObservationReply, ObservationResponseError
    from risk_platform.core.token_budget import request_tokens
    old, recent, current_result = execution(1), execution(2), execution(3)
    first = complete_observation([old], ObservationDraft.model_validate(draft([old])))
    # Long reference metadata creates pressure without enlarging the actual result page.
    first = first.model_copy(update={"findings": first.findings * 16})
    second = complete_observation([recent], ObservationDraft.model_validate(draft([recent])))
    tasks = [dict(round_id=rid, observation_id=o.observation_id, task_id="same",
                  execution_refs=[e.execution_id], status="COMPLETED", objective="check",
                  findings=[draft([e])["findings"][0]], unresolved_questions=[])
             for rid, o, e in [("R1",first,old),("R2",second,recent)]]
    requests = []
    reads = []
    state = current([current_result])
    agent = investigation.InvestigationAgent(None, "test-model", tool_model=None)

    async def load(eid):
        reads.append(eid)
        assert eid == old.execution_id
        return old

    async def step(index, digest, generate):
        name, args = steps.pop(0)
        return ObservationReply(finish_reason="tool_calls", calls=[dict(id=str(index), type="function",
            function=dict(name=name, arguments=json.dumps(args)))])

    from risk_platform.core import token_budget
    original = token_budget.check_request_budget
    def capture(request, **kwargs):
        requests.append(request)
        return original(request, **kwargs)

    monkeypatch.setattr(token_budget, "check_request_budget", capture)
    def run():
        return asyncio.run(agent.observe_round(state["investigation_plan"], [current_result],
            agent_results=state["agent_results"], previous_observations=[first, second],
            previous_tasks=tasks, observation_sources={first.observation_id:"S1",second.observation_id:"S2"},
            model_step=step, read_prior=load))

    submit = ("submit_observation", draft([old]))
    steps = [submit]
    with pytest.raises(ObservationResponseError, match="reference_not_presented"):
        run()
    limit = request_tokens(**requests[0]) - 1
    monkeypatch.setattr(investigation, "OBSERVATION_INPUT", limit)
    task = ("read_execution_result", dict(round_id="R1",task_id="same"))
    steps = [task,submit]
    with pytest.raises(ObservationResponseError, match="reference_not_presented"):
        run()
    assert not reads
    assert json.loads(requests[-1]["messages"][-1]["content"])["items"] == tasks[0]["findings"]
    steps = [task, ("read_execution_result", dict(execution_id=old.execution_id)),submit]
    assert run().findings == first.findings[:1]
    data = json.loads(requests[-1]["messages"][1]["content"])
    record, = data["historical_memory"]
    assert record["source_id"] == "S1" and record["round_id"] == "R1"
    assert record["execution_summaries"][0]["execution_id"] == old.execution_id
    assert record["task_refs"][0]["execution_ids"] == [old.execution_id]
    assert [r["round_id"] for r in data["previous_observations"]] == ["R2"]
    assert reads == [old.execution_id]

import asyncio
from openai.types.chat import ChatCompletionMessage
import json
from types import SimpleNamespace

import pytest

from risk_platform.agents.investigation import InvestigationAgent
from risk_platform.workflow.contracts import InvestigationPlan
from risk_platform.workflow.observation import ObservationResponseError


async def model_step(index, digest, generate):
    return await generate()


def agent(content, finish="tool_calls"):
    calls = []
    def create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason=finish, message=ChatCompletionMessage(
            role="assistant", content=None, tool_calls=[dict(id="submit",type="function",
            function=dict(name="submit_observation",arguments=content or ""))]))])
    return InvestigationAgent(SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), "test-model", tool_model=None), calls


def test_observation_prompt_and_structured_response():
    content = {"findings": [], "unresolved_questions": [],
               "action": "STOP", "stop_reason": "No further knowledge question"}
    model, calls = agent(json.dumps(content, ensure_ascii=False))
    result = asyncio.run(model.observe_round(InvestigationPlan(goal="背景", tasks=[]), [], model_step=model_step))
    assert result.stop_reason == content["stop_reason"]
    assert calls[0]["max_tokens"] == 4096
    system = calls[0]["messages"][0]["content"]
    assert "历史报告只能解释为历史知识线索" in system and "待分析数据" in system
    assert "该步骤的适用条件" in system and "哪些条件已核对、哪些仍缺证据" in system
    assert "不得虚构来源" in system
    data = json.loads(calls[0]["messages"][1]["content"])
    assert "output_schema" not in data and "actor_id" not in data and "authorize" not in data


@pytest.mark.parametrize("content,finish,reason", [
    (None, "stop", "expected_single_tool_call"), ("", "stop", "expected_single_tool_call"),
    ("{}", "length", "expected_single_tool_call"), ("not-json", "tool_calls", "invalid_json"),
    ('{"private-key":"private-value"}', "tool_calls", "invalid_schema"),
])
def test_invalid_or_truncated_explanation_not_accepted(content, finish, reason):
    model, _ = agent(content, finish)
    with pytest.raises(ObservationResponseError) as caught:
        asyncio.run(model.observe_round(InvestigationPlan(goal="背景", tasks=[]), [], model_step=model_step))
    diagnostic = caught.value.diagnostic
    assert diagnostic["reason"] == reason
    assert diagnostic["finish_reason"] == finish
    assert diagnostic["call_count"] == 1
    assert "private-key" not in str(diagnostic) and "private-value" not in str(diagnostic)


@pytest.mark.parametrize("changes", [
    {"action": "CONTINUE", "unresolved_questions": []},
    {"action": "CONTINUE", "unresolved_questions": ["Q"], "stop_reason": "stop"},
    {"action": "STOP", "stop_reason": None},
    {"unresolved_questions": ["Q", " Q "]},
    {"next_focus": "obsolete"},
    {"narrative": "obsolete"},
])
def test_observation_decision_fields_have_no_redundant_branches(changes):
    from risk_platform.workflow.observation import ObservationDraft
    value = {"findings": [], "unresolved_questions": [], "action": "STOP", "stop_reason": "done"}
    with pytest.raises(ValueError):
        ObservationDraft.model_validate(value | changes)


def test_next_planning_keeps_multiple_observation_sources_and_failures():
    from datetime import datetime, timezone
    from risk_platform.workflow.observation import RoundObservation, ExecutionObservation
    from risk_platform.workflow.contracts import InitialPlanningInput, UserQuery

    def observed(identity, question, action):
        return RoundObservation(observation_id=identity, created_at=datetime.now(timezone.utc),
            status="SUCCEEDED", execution_summaries=(ExecutionObservation(
                execution_id="E" + identity, task_id="T" + identity, status="SUCCEEDED", outcome="EMPTY_RESULT"),),
            findings=(), unresolved_questions=(question,), action=action,
            stop_reason="This agent cannot continue" if action == "STOP" else None)

    observations = [observed("A", "Q1", "STOP"), observed("B", "Q2", "CONTINUE")]
    from test_investigation import Client, proposal
    response = proposal()
    response.tool_calls.append(proposal().tool_calls[0].model_copy(update={"id": "call-2"}))
    client = Client(response)
    model = InvestigationAgent(client, "test-model", tool_model=None)
    calls = client.calls
    source = InitialPlanningInput(user_query=UserQuery(query="Original goal"),
                                  available_capabilities=["KNOWLEDGE_RETRIEVAL"])
    history = [{"task_id": "T0", "status": "FAILED", "outcome": "EXECUTION_FAILED", "request": None}]
    raw = model.initial_plan(source, previous_observations=observations,
                              previous_tasks=history, remaining_task_budget=2, agent_catalogue=[model.definitions["knowledge-investigator"].model_dump(mode="json")], skill_catalogue=model.skill_directory.snapshot())
    plan = model.plan_from_tool_calls(raw, source, agent_catalogue=[model.definitions["knowledge-investigator"].model_dump(mode="json")],
        remaining_task_budget=2)
    payload = json.loads(calls[0]["messages"][1]["content"])
    assert [o["observation_id"] for o in payload["observations"]] == ["A", "B"]
    assert payload["previous_tasks"] == history and len(plan.tasks) == 2
    with pytest.raises(ValueError, match="预算"):
        model.plan_from_tool_calls(raw, source, remaining_task_budget=1,
            agent_catalogue=[model.definitions["knowledge-investigator"].model_dump(mode="json")])

def test_large_replanning_history_is_bounded_repeatable_and_keeps_sources():
    from datetime import datetime, timezone
    from risk_platform.agents.investigation import initial_planning_request
    from risk_platform.workflow.observation import RoundObservation, ExecutionObservation
    from risk_platform.workflow.contracts import InitialPlanningInput
    from risk_platform.core.token_budget import request_tokens, ContextBudgetExceeded

    query = InitialPlanningInput(user_query={"query":"核查KS"}, available_capabilities=["KNOWLEDGE_RETRIEVAL"])
    obs = RoundObservation(observation_id="O", created_at=datetime.now(timezone.utc), status="SUCCEEDED",
        execution_summaries=(ExecutionObservation(execution_id="E", task_id="T", status="SUCCEEDED",
            outcome="RESULT_AVAILABLE"),), findings=(), unresolved_questions=("核查成熟度",), action="CONTINUE")
    tasks = [dict(task_id=str(i), status="PARTIAL", execution_refs=[str(i)],
        unresolved_questions=["核对口径"], findings=[dict(statement="样本尚未成熟" + str(j) + "样本"*150,
        sources=[dict(execution_id=str(i), reference={"id":j})]) for j in range(64)]) for i in range(4)]
    opts = dict(previous_observations=[obs], previous_tasks=tasks, remaining_task_budget=1, agent_catalogue=[])
    with pytest.raises(ContextBudgetExceeded):
        initial_planning_request(query, **opts)
    for task in tasks:
        task["findings"] = task["findings"][:4]
    before = json.dumps(tasks)
    messages, tools = initial_planning_request(query, **opts)
    payload = json.loads(messages[1]["content"])
    assert payload["observations"][0]["unresolved_questions"] == ["核查成熟度"]
    assert payload["previous_tasks"] == tasks
    assert "task_supplements" not in payload
    assert json.dumps(tasks) == before
    assert initial_planning_request(query, skill_messages=[dict(role="user",content="历史摘要")], **opts)[0][:2] == messages


def test_replanning_compacts_older_evidence_without_losing_counterexample(monkeypatch):
    from risk_platform.agents import investigation as module
    from risk_platform.workflow.contracts import InitialPlanningInput
    from risk_platform.workflow.observation import RoundObservation
    from risk_platform.memory import investigation_memory
    fact = dict(statement="KS 0.289，尚不能确认根因", sources=[dict(execution_id="E",reference=dict(item_id="X"))])
    other = dict(statement=fact["statement"], sources=[dict(execution_id="E",reference=dict(item_id="Y"))])
    old = RoundObservation(observation_id="O", created_at="2026-01-01T00:00:00Z", status="SUCCEEDED",
        execution_summaries=[dict(execution_id="E",task_id="T",status="SUCCEEDED",outcome="RESULT_AVAILABLE")],
        findings=[fact], unresolved_questions=["还有漂移吗"], action="CONTINUE")
    recent = old.model_copy(update={"observation_id":"N","findings":()})
    query = InitialPlanningInput(user_query={"query":"KS"},available_capabilities=["FACT_RETRIEVAL"])
    counter = dict(statement="另一批次未回升", sources=other["sources"])
    calls = []
    compact = investigation_memory.compact_round
    def tracked(obs, tasks, source, **kwargs):
        calls.append(obs["observation_id"])
        return compact(obs, tasks, source, **kwargs)
    monkeypatch.setattr(investigation_memory, "compact_round", tracked)
    opts = dict(previous_observations=[old,recent], observation_sources={"O":"R"},
        previous_tasks=[dict(task_id="T",round_id="R1",observation_id="O",objective="检查KS",expected_result="核对样本"*100,status="COMPLETED",findings=[fact,other,counter],unresolved_questions=["还有漂移吗","复核窗口","复核窗口"],execution_refs=["E"])],
        remaining_task_budget=1, agent_catalogue=[])
    def build():
        return json.loads(module.initial_planning_request(query, **opts)[0][1]["content"])
    full = build()
    assert calls == []
    assert "historical_memory" not in full and len(full["observations"]) == 2
    assert full["previous_tasks"][0]["findings"] == [fact,other,counter]
    monkeypatch.setattr(module,"PLANNING_DIALOGUE",module.PLANNING_INPUT-513)
    short = build()
    assert calls == ["O"]
    assert short == build()
    assert short["observations"] == full["observations"][1:]
    entry = short["historical_memory"][0]
    assert entry["source_id"] == "R" and entry["unresolved_questions"] == ["还有漂移吗"]
    assert entry["summary"]["statements"] == [fact["statement"]]
    assert "observation_statements" not in entry["summary"]
    assert entry["task_refs"][0]["unresolved_questions"] == ["还有漂移吗","复核窗口","复核窗口"]
    assert entry["task_refs"][0]["execution_ids"] == ["E"]
    assert entry["task_refs"][0]["task_id"] == "T"
    assert short["previous_tasks"] == []
    assert len(json.dumps(short,ensure_ascii=False)) < len(json.dumps(full,ensure_ascii=False))
    assert entry["task_refs"][0]["statements"] == [fact["statement"],other["statement"],counter["statement"]]
    assert len(short["historical_memory"]) == 1
    opts["observation_sources"] = {}
    with pytest.raises(ValueError, match="缺失"):
        build()

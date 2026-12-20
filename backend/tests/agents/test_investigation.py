"""模型选择真实注册工具，程序固定任务身份、定义和专属参数。"""
import asyncio
import json
from types import SimpleNamespace
from uuid import UUID

import pytest
from openai.types.chat import ChatCompletionMessage

from risk_platform.agents.investigation import InvestigationAgent
from risk_platform.agents.task_tools import TASK_TOOLS
from risk_platform.core.case_reference import resolve_case_reference
from risk_platform.workflow.contracts import InitialPlanningInput
from risk_platform.workflow.persistence.contracts import AcceptedPlan, canonical_json, input_digest
from risk_platform.workflow.persistence.planning_contracts import PlanningCandidate


class Client:
    def __init__(self, message, reason="tool_calls"):
        self.calls = []
        self.message, self.reason = message, reason
        self.chat = SimpleNamespace(completions=self)

    def create(self, **options):
        self.calls.append(options)
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason=self.reason, message=self.message)])


def request():
    return InitialPlanningInput(user_query={"query": "调查 M", "model_id": "M"},
        available_capabilities=["KNOWLEDGE_RETRIEVAL", "FACT_RETRIEVAL"])


def test_planning_model_receives_case_reference_and_original_request():
    question = "只看开发报告，能确认本案 KS 下降吗？"
    source = InitialPlanningInput(user_query={"query": question, "model_id": "M"},
        available_capabilities=["KNOWLEDGE_RETRIEVAL"])
    client = Client(proposal())
    agent = InvestigationAgent(client, "test-model", tool_model=None)
    agent.initial_plan(source,
        agent_catalogue=[d.model_dump(mode="json") for d in agent.definitions.values()],
        case_reference=resolve_case_reference(question, investigation_id="001"))
    messages = client.calls[0]["messages"]
    data = json.loads(messages[1]["content"])
    assert data["query"] == question
    assert data["case_reference"]["investigation_id"] == "001"
    assert "遵守用户指定的材料范围" in messages[0]["content"]


def proposal(name="knowledge-investigator", **changes):
    args = dict(objective="查背景", expected_result="有来源的线索")
    if name == "knowledge-investigator":
        args["research_question"] = "模型背景及历史验证记录"
    args.update(changes)
    return ChatCompletionMessage(role="assistant", content=None, tool_calls=[dict(
        id="call-1", type="function", function=dict(name=name, arguments=json.dumps(args)))])


def plan(message, **options):
    client = Client(message)
    agent = InvestigationAgent(client, "test-model", tool_model=None)
    catalogue = [d.model_dump(mode="json") for d in agent.definitions.values()]
    kwargs = dict(agent_catalogue=catalogue, skill_catalogue=agent.skill_directory.snapshot(), **options)
    raw = agent.initial_plan(request(), **kwargs)
    return agent.plan_from_tool_calls(raw, request(), agent_catalogue=catalogue, **options), client, agent


@pytest.mark.parametrize("name", TASK_TOOLS)
def test_native_tool_selection_pins_definition_and_arguments_without_execution(name, monkeypatch):
    async def forbidden(*args, **kwargs):
        raise AssertionError("规划阶段不能启动子 Agent")
    monkeypatch.setattr("risk_platform.agents.subagents.execute_task", forbidden)
    result, client, agent = plan(proposal(name))
    task = result.tasks[0]
    assert task.agent_name == name and task.agent_definition == agent.definitions[name]
    assert task.agent_arguments["objective"] == task.objective
    assert task.agent_materials == () and task.skill_refs == ()
    assert not task.agent_definition.skills
    payload = json.loads(client.calls[0]["messages"][1]["content"])
    assert "available_skills" not in payload
    system = client.calls[0]["messages"][0]["content"]
    expected = [{k: item[k] for k in ("name", "description")} for item in agent.skill_directory.snapshot()]
    assert expected and json.loads(system.split("available_skills=")[1]) == expected
    assert any(t["function"]["name"] == "read_skill" for t in client.calls[0]["tools"])
    assert str(UUID(task.task_id)) == task.task_id and task.status == "PENDING"
    declarations = {t["function"]["name"]: t["function"] for t in client.calls[0]["tools"]}
    assert TASK_TOOLS[name].args_schema.model_config["extra"] == "forbid"
    assert "objective" in declarations[name]["parameters"]["required"]
    assert "config" not in declarations[name]["parameters"]["properties"]
    assert "response_format" not in client.calls[0]
    assert "Return the plan as JSON" not in client.calls[0]["messages"][0]["content"]
    assert "available_agents" not in json.loads(client.calls[0]["messages"][1]["content"])
    assert "research_question" in declarations["knowledge-investigator"]["parameters"]["properties"]
    assert "metric_names" in declarations["metric-investigator"]["parameters"]["properties"]


@pytest.mark.parametrize("changes", [
    {"task_id": "model-id"}, {"status": "COMPLETED"}, {"agent_definition": {}},
    {"runtime": {}}, {"agent_id": "model-created-id"}, {"resume_agent_id": "unknown"},
    {"research_question": ""}, {"execution_refs": ["E", "E"]},
])
def test_invalid_parameters_and_server_fields_are_rejected(changes):
    with pytest.raises(ValueError):
        plan(proposal(**changes))


@pytest.mark.parametrize("changes", [
    {"baseline_start": "2026-11-01"},
    {"current_start": "2026-11-03", "current_end": "2026-11-01"},
    {"metric_names": [""]},
])
def test_metric_specific_parameters_are_validated(changes):
    with pytest.raises(ValueError):
        plan(proposal("metric-investigator", **changes))


@pytest.mark.parametrize("reason", ["stop", "length", "content_filter"])
def test_text_or_incomplete_responses_cannot_become_plans(reason):
    agent = InvestigationAgent(Client(proposal(), reason), "test-model", tool_model=None)
    with pytest.raises(ValueError):
        agent.initial_plan(request(), agent_catalogue=[d.model_dump(mode="json") for d in agent.definitions.values()])


def test_resume_uses_original_definition_and_formal_source():
    agent = InvestigationAgent(Client(proposal(resume_agent_id="A1")), "test-model", tool_model=None)
    old = agent.definitions["knowledge-investigator"].model_copy(update={"system_prompt": "旧实例的固定指令"})
    continuation = dict(agent_id="A1", agent_name=old.name, objective="此前工作", status="PARTIAL",
        result_id="result-old", agent_definition=old.model_dump(mode="json"), agent_materials=[])
    raw = proposal(resume_agent_id="A1").model_dump(exclude_none=True)
    result = agent.plan_from_tool_calls(raw, request(), agent_catalogue=[], resumable_agents=[continuation])
    task = result.tasks[0]
    assert task.agent_id == "A1" and task.resume_from == "result-old" and task.agent_definition == old


def test_versioned_parameters_roundtrip_and_old_plan_digest_stays_unchanged():
    result, _, _ = plan(proposal())
    accepted = AcceptedPlan(schema_version=6, investigation_id="I", round_id="R", plan_id="P", plan_version=1, plan=result)
    assert AcceptedPlan.model_validate_json(canonical_json(accepted)) == accepted
    assert PlanningCandidate(schema_version=5, plan=result).schema_version == 5
    legacy = result.model_copy(deep=True)
    legacy.tasks[0].agent_arguments = None
    old = AcceptedPlan(schema_version=5, investigation_id="I", round_id="R", plan_id="P", plan_version=1, plan=legacy)
    assert "agent_arguments" not in json.loads(canonical_json(old))["plan"]["tasks"][0]
    assert input_digest(AcceptedPlan.model_validate_json(canonical_json(old))) == input_digest(old)
    with pytest.raises(ValueError):
        AcceptedPlan(schema_version=5, investigation_id="I", round_id="R", plan_id="P", plan_version=1, plan=result)


@pytest.mark.parametrize("name", TASK_TOOLS)
def test_registered_tool_executes_with_server_dependencies_and_typed_input(name, monkeypatch):
    calls = []
    async def execute(task, planning_input, **kwargs):
        calls.append(dict(task=task, planning_input=planning_input, **kwargs))
        return "structured-task-result"
    monkeypatch.setattr("risk_platform.agents.subagents.execute_task", execute)
    args = json.loads(proposal(name).tool_calls[0].function.arguments)
    dependencies = {key: object() for key in ("task", "planning_input", "goal", "agent", "call", "sessions", "budget")}
    assert asyncio.run(TASK_TOOLS[name].ainvoke(args, config={"configurable": dependencies})) == "structured-task-result"
    assert all(calls[0][key] is value for key, value in dependencies.items())
    assert isinstance(calls[0]["task_arguments"], TASK_TOOLS[name].args_schema)


def test_mixed_task_and_read_calls_and_task_budget_are_rejected():
    agent = InvestigationAgent(Client(proposal()), "test-model", tool_model=None)
    raw = proposal().model_dump(exclude_none=True)
    raw["tool_calls"].append(dict(id="read", type="function", function=dict(name="read_skill", arguments='{}')))
    with pytest.raises(ValueError):
        agent.plan_from_tool_calls(raw, request(), agent_catalogue=[])
    with pytest.raises(ValueError):
        agent.plan_from_tool_calls(raw, request(), agent_catalogue=[], remaining_task_budget=1)


def test_planning_directory_is_request_scoped():
    from risk_platform.agents.investigation import initial_planning_request

    calls = []
    for name in ("first", "second", None):
        skills = [dict(name=name, description="专项方法", files={"private": "hidden"})] if name else []
        messages, tools = initial_planning_request(request(), agent_catalogue=[], skill_catalogue=skills)
        assert "hidden" not in messages[0]["content"]
        calls.append([t["function"]["parameters"]["properties"]["name"]["enum"]
                      for t in tools if t["function"]["name"] == "read_skill"])
    assert calls == [[["first"]], [["second"]], []]
    assert "read_skill" not in messages[0]["content"]
    assert any(t["function"]["name"] == "read_execution_result" for t in tools)

def test_planner_sends_one_current_memory_and_preserves_tool_pairs():
    client = Client(proposal())
    agent = InvestigationAgent(client, "test-model", tool_model=None)
    fact = dict(statement="需要验证KS口径", sources=[dict(execution_id="E1", reference_id="P1")])
    history = []
    for i, note in enumerate([dict(analyses=[fact], unresolved_questions=["标签成熟了吗？"]),
                              dict(analyses=[fact], resolved_question_ids=["Q1"])]):
        history.extend([dict(role="assistant", content=json.dumps(dict(planning_progress=note)),
                             tool_calls=[dict(id=str(i), type="function", function=dict(name="read_execution_result", arguments="{}"))]),
                        dict(role="tool", tool_call_id=str(i), content="{}")])
    agent.initial_plan(request(), agent_catalogue=[], skill_messages=history)
    sent = client.calls[-1]["messages"]
    assert json.loads(sent[1]["content"])["working_memory"] == dict(
        analyses=[dict(id="A1", **fact)], unresolved_questions=[])
    assert sent[2]["content"] == sent[4]["content"] == ""
    assert sent[3:] == [history[1], dict(history[2], content=""), history[3]]
    assert "planning_progress" in history[0]["content"]

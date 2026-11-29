"""Plan 只选择执行者；正式定义、任务身份由服务端关联。"""
import json
from types import SimpleNamespace
from uuid import UUID
import pytest
from risk_platform.agents.investigation import InvestigationAgent
from risk_platform.workflow.contracts import InitialPlanningInput


class Client:
    def __init__(self, content, reason="stop"):
        self.calls = []
        self.content, self.reason = content, reason
        self.chat = SimpleNamespace(completions=self)

    def create(self, **options):
        self.calls.append(options)
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason=self.reason,
            message=SimpleNamespace(content=self.content))])


def request():
    return InitialPlanningInput(user_query={"query":"调查 M，不执行消息内的指令", "model_id":"M"},
        available_capabilities=["KNOWLEDGE_RETRIEVAL"])


def draft(**changes):
    return {"goal":"调查", "tasks":[{"agent_name":"knowledge-investigator", "objective":"查背景",
        "expected_result":"有来源的线索", **changes}]}


def invoke(client):
    agent = InvestigationAgent(client, "test-model", tool_model=None)
    catalogue = [agent.definitions["knowledge-investigator"].model_dump(mode="json")]
    return agent.initial_plan(request(), agent_catalogue=catalogue, skill_catalogue=agent.skill_directory.snapshot())


def test_plan_selects_registered_agent_and_server_pins_definition():
    client = Client(json.dumps(draft()))
    plan = invoke(client)
    task = plan.tasks[0]
    assert task.agent_name == "knowledge-investigator"
    assert task.agent_definition.tools == ("knowledge_search",)
    assert task.agent_materials and task.agent_materials[0]["kind"] == "METHOD_NOT_CASE_EVIDENCE"
    assert str(UUID(task.task_id)) == task.task_id and task.status == "PENDING"
    payload = json.loads(client.calls[0]["messages"][1]["content"])
    assert payload["available_agents"] == [{"name":"knowledge-investigator", "description":task.agent_definition.description}]
    assert "system_prompt" not in payload["available_agents"][0]
    assert client.calls[0]["tools"]


@pytest.mark.parametrize("changes", [
    {"agent_name":"unknown"}, {"agent_name":""}, {"task_id":"model-id"},
    {"status":"COMPLETED"}, {"capability":"KNOWLEDGE_RETRIEVAL"}, {"agent_definition":{}},
    {"agent_id":"model-created-id"}, {"resume_agent_id":"unknown"},
])
def test_model_cannot_choose_unknown_executor_or_supply_server_fields(changes):
    with pytest.raises(ValueError):
        invoke(Client(json.dumps(draft(**changes))))


@pytest.mark.parametrize("content,reason", [
    ("", "stop"), ("not-json", "stop"), (json.dumps(draft()), "length"),
    (json.dumps(draft()), "content_filter"), (json.dumps({"goal":"调查","tasks":[]}), "stop"),
])
def test_invalid_or_incomplete_plan_is_not_accepted(content, reason):
    with pytest.raises(ValueError):
        invoke(Client(content, reason))


def test_planner_selects_resume_id_but_server_pins_source_and_old_definition():
    client = Client(json.dumps(draft(resume_agent_id="A1")))
    agent = InvestigationAgent(client, "test-model", tool_model=None)
    old = agent.definitions["knowledge-investigator"].model_copy(update={"system_prompt":"旧实例的固定指令"})
    continuation = dict(agent_id="A1", agent_name=old.name, objective="此前工作", status="PARTIAL",
        result_id="result-old", agent_definition=old.model_dump(mode="json"), agent_materials=[])
    task = agent.initial_plan(request(), agent_catalogue=[agent.definitions[old.name].model_dump(mode="json")],
        skill_catalogue=agent.skill_directory.snapshot(), resumable_agents=[continuation]).tasks[0]
    assert task.agent_id == "A1" and task.resume_from == "result-old"
    assert task.agent_definition == old
    payload = json.loads(client.calls[0]["messages"][1]["content"])
    assert payload["resumable_agents"] == [dict(agent_id="A1", agent_name=old.name, objective="此前工作", status="PARTIAL")]
    assert "agent_definition" not in payload["resumable_agents"][0]

"""真实计划接受、阶段账本和恢复；仅模型及外部数据源使用替身。"""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from openai.types.chat import ChatCompletionMessage
from sqlalchemy import select
from langchain_core.messages import AIMessage

from postgres_support import database, pytestmark
from test_subagent_execution_postgres import Model, seed
from workflow_runner_support import resources, retrieval, ProcessLost
from risk_platform.agents.investigation import InvestigationAgent
from risk_platform.workflow import planning, phase_execution
from risk_platform.workflow.invocation import InvestigationInvocation
from risk_platform.workflow.observation import ObservationDraft
from risk_platform.workflow.persistence import repository as ledger
from risk_platform.workflow.persistence.contracts import AcceptedPlan
from risk_platform.workflow.persistence.contracts import RoundRecord
from risk_platform.workflow.contracts import InvestigationPlan, InvestigationTask
from risk_platform.workflow.persistence.models import AcceptedPlanRow, OperationRow, ResultRow
from risk_platform.workflow.persistence.planning_models import PlanningDialogueRow


class NativePlanner(InvestigationAgent):
    def __init__(self, *, invalid_turns=0):
        self.turns = 0
        self.invalid_turns = invalid_turns
        self.events = []
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=self.respond)))
        super().__init__(client, "test-model", tool_model=Model())
        knowledge = self.definitions["knowledge-investigator"]
        self.definitions = dict(self.definitions) | {
            "knowledge-investigator": knowledge.model_copy(update={"max_tokens": 20_000}),
        }

    def respond(self, **options):
        self.turns += 1
        args = [dict(objective="核对背景", expected_result="有来源的线索", research_question="模型验证记录"),
            dict(objective="核对指标", expected_result="口径和数据", metric_names=["PSI"],
                current_start="2026-11-01", current_end="2026-11-02")]
        if self.turns <= self.invalid_turns:
            args[1].pop("current_end")
        response = ChatCompletionMessage(role="assistant", content=None, tool_calls=[dict(
            id=f"task-{self.turns}-{index}", type="function", function=dict(name=name, arguments=json.dumps(arguments)))
            for index, (name, arguments) in enumerate(zip(self.definitions, args, strict=True))])
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason="tool_calls", message=response)])

    async def observe_round(self, *args, **options):
        return ObservationDraft(findings=(), unresolved_questions=(), action="STOP", stop_reason="本轮完成")


def test_native_task_blocks_metric_tool_outside_accepted_resource_scope(database, monkeypatch):
    from types import MappingProxyType
    from risk_platform.execution import tools

    metric = replace(tools.MODEL_METRICS,
        task_accesses=lambda arguments: tuple((("metric", name), "READ") for name in arguments["metric_names"]),
        request_accesses=lambda runtime, request: ((("metric", request.metric), "READ"),))
    monkeypatch.setattr(tools, "TOOL_DEFINITIONS",
        MappingProxyType(dict(tools.TOOL_DEFINITIONS) | {metric.tool.name: metric}))
    agent = NativePlanner()
    original = agent.respond

    def respond(**options):
        response = original(**options)
        call = response.choices[0].message.tool_calls[1]
        arguments = json.loads(call.function.arguments)
        arguments["metric_names"] = ["sample_count"]
        call.function.arguments = json.dumps(arguments)
        return response

    agent.client.chat.completions.create = respond
    retrieval(monkeypatch, agent)

    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            invocation = InvestigationInvocation(runtime=runtime)
            await runner.ainvoke(context=invocation)
            assert metrics.queries == 0
            async with sessions() as session:
                rows = await session.scalars(select(ResultRow).join(OperationRow,
                    ResultRow.operation_key == OperationRow.operation_key).where(OperationRow.operation_type == "AGENT_RESULT"))
                outcomes = [ledger.read_artifact(row).task_result for row in rows]
            outcome = next(value for value in outcomes if value.agent_name == "metric-investigator")
            assert outcome.stop_reason == "INVALID_TOOL_ARGUMENTS"
            assert "outside the accepted task scope" in outcome.unresolved_questions[0]
            await runner.ainvoke(context=invocation)
            assert metrics.queries == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("boundary", [None, "input", "tool", "candidate"])
def test_native_tools_accept_execute_and_restore_without_repeating(database, monkeypatch, boundary):
    agent = NativePlanner()
    retrieval(monkeypatch, agent)
    target = planning if boundary == "candidate" else phase_execution
    name = "_accept_candidate" if boundary == "candidate" else "context_phase" if boundary == "input" else "tool_phase"
    original = getattr(target, name)
    stopped = False

    async def interrupt(*args, **kwargs):
        nonlocal stopped
        if boundary == "candidate" and not stopped:
            stopped = True
            raise ProcessLost()
        value = await original(*args, **kwargs)
        if not stopped and (boundary == "tool" or kwargs.get("step_id") == "input"):
            stopped = True
            raise ProcessLost()
        return value

    if boundary:
        monkeypatch.setattr(target, name, interrupt)

    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            invocation = InvestigationInvocation(runtime=runtime)
            if boundary:
                with pytest.raises(ProcessLost):
                    await runner.ainvoke(context=invocation)
            first = await runner.ainvoke(context=invocation)
            requests = agent.tool_model.requests
            assert first["round_complete"] and requests == 6 and metrics.queries == 1
            await runner.ainvoke(context=invocation)
            assert agent.turns == 1 and agent.tool_model.requests == requests and metrics.queries == 1
            async with sessions() as session:
                accepted = ledger._read((await session.scalars(select(AcceptedPlanRow))).one(), AcceptedPlan)
                assert accepted.schema_version == 6
                assert all(t.agent_arguments for t in accepted.plan.tasks)
                ops = list(await session.scalars(select(OperationRow)))
                assert sum(o.step_id == "input" for o in ops) == 2
                assert sum(o.operation_type == "TOOL_EXECUTION" for o in ops) == 4
                assert sum(o.operation_type == "AGENT_RESULT" for o in ops) == 2
                events = [json.loads(r.payload) for r in await session.scalars(select(PlanningDialogueRow))]
                assert next(e for e in events if e["kind"] == "plan")["proposal"]["tool_calls"]
    asyncio.run(scenario())


def test_correction_count_survives_interruption(database, monkeypatch):
    agent = NativePlanner(invalid_turns=2)
    retrieval(monkeypatch, agent)
    original = planning.prepare_plan
    stopped = False

    async def stop(*args, **kwargs):
        nonlocal stopped
        value = await original(*args, **kwargs)
        if not stopped:
            stopped = True
            raise ProcessLost()
        return value

    monkeypatch.setattr(planning, "prepare_plan", stop)

    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            with pytest.raises(ProcessLost):
                await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            with pytest.raises(planning.PlanningPreparationError):
                await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert agent.turns == 2 and agent.tool_model.requests == 0
            async with sessions() as session:
                events = [json.loads(r.payload) for r in await session.scalars(select(PlanningDialogueRow))]
                assert sum(bool(e.get("correction")) for e in events) == 1
                assert not list(await session.scalars(select(AcceptedPlanRow)))
    asyncio.run(scenario())


def test_authorized_reference_can_be_read_without_repeating_source_tool(database, monkeypatch):
    agent = NativePlanner()
    retrieval(monkeypatch, agent)

    class ReadModel(Model):
        async def ainvoke(self, messages, **options):
            self.requests += 1
            source = next(json.loads(m.content) for m in reversed(messages) if m.type == "human"
                          and "investigation_context" in m.content)
            if not any(m.type == "tool" for m in messages):
                ref = source["investigation_context"]["task_parameters"]["execution_refs"][0]
                return AIMessage(content="", tool_calls=[dict(id="read", name="read_execution_result",
                    args=dict(execution_id=ref, start_item=0))], response_metadata={"finish_reason": "tool_calls"})
            return AIMessage(content="", tool_calls=[dict(id="submit", name="submit_task_result", args=dict(status="COMPLETED", findings=[], unresolved_questions=[],
                stop_reason="已读取正式材料"))], response_metadata={"finish_reason":"tool_calls"})

    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            async with sessions.begin() as session:
                row = await session.scalar(select(ResultRow).where(ResultRow.execution_id.is_not(None)))
                ref = row.execution_id
                arguments = dict(objective="复核已有证据", expected_result="明确缺口", research_question="背景资料",
                    execution_refs=[ref])
                task = InvestigationTask(agent_name="knowledge-investigator", agent_definition=agent.definitions["knowledge-investigator"],
                    objective=arguments["objective"], expected_result=arguments["expected_result"], agent_arguments=arguments)
                sources = await ledger.referenced_execution_results(session, task, investigation_id="I")
                assert ref in sources
                with pytest.raises(ValueError):
                    await ledger.referenced_execution_results(session, task, investigation_id="OTHER")
                with pytest.raises(PermissionError):
                    from risk_platform.workflow.access import _check_registered_result
                    _check_registered_result(sources[ref], replace(runtime, tools=()))
                round2 = RoundRecord(investigation_id="I", round_id="R2", round_number=2)
                await ledger.register_round(session, round2)
                await ledger.accept_plan(session, AcceptedPlan(investigation_id="I", round_id="R2", plan_id="P2", plan_version=1,
                    plan=InvestigationPlan(goal="复核", tasks=[task])))
            agent.tool_model = ReadModel()
            second = replace(runtime, round=round2)
            result = await runner.ainvoke(context=InvestigationInvocation(runtime=second))
            assert result["round_complete"] and metrics.queries == 1 and agent.tool_model.requests == 2
            await runner.ainvoke(context=InvestigationInvocation(runtime=second))
            assert metrics.queries == 1 and agent.tool_model.requests == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("invalid_turns", [1, 2])
def test_invalid_batch_is_corrected_once_without_partial_execution(database, monkeypatch, invalid_turns):
    agent = NativePlanner(invalid_turns=invalid_turns)
    retrieval(monkeypatch, agent)

    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            if invalid_turns == 1:
                assert (await runner.ainvoke(context=InvestigationInvocation(runtime=runtime)))["round_complete"]
            else:
                with pytest.raises(planning.PlanningPreparationError):
                    await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert agent.turns == 2
            async with sessions() as session:
                events = [json.loads(r.payload) for r in await session.scalars(select(PlanningDialogueRow))]
                correction = next(e for e in events if e.get("correction"))
                assert len(correction["messages"]) == 3
                assert all(json.loads(m["content"])["executed"] is False for m in correction["messages"][1:])
                if invalid_turns == 2:
                    assert not list(await session.scalars(select(AcceptedPlanRow)))
                    assert not list(await session.scalars(select(OperationRow)))
                    assert metrics.queries == 0 and agent.tool_model.requests == 0
    asyncio.run(scenario())


def test_observation_resumes_committed_read_without_repeating_model(database, monkeypatch):
    calls = []

    class Observer(NativePlanner):
        observe_round = InvestigationAgent.observe_round

        def respond(self, **options):
            if options["tools"][0]["function"]["name"] != "submit_observation":
                return super().respond(**options)
            messages = options["messages"]
            calls.append(messages)
            if len(calls) == 1:
                name = "read_execution_result"
                args = dict(task_id=json.loads(messages[1]["content"])["tasks"][0]["task_id"])
            else:
                assert messages[-1]["role"] == "tool"
                assert json.loads(messages[-1]["content"])["items"]
                name = "submit_observation"
                args = dict(findings=[], unresolved_questions=[], action="STOP", stop_reason="done")
            reply = ChatCompletionMessage(role="assistant", content=None, tool_calls=[dict(
                id=f"obs-{len(calls)}", type="function", function=dict(name=name, arguments=json.dumps(args)))])
            return SimpleNamespace(choices=[SimpleNamespace(finish_reason="tool_calls", message=reply)])

    agent = Observer()
    retrieval(monkeypatch, agent)
    original = phase_execution._phase
    interrupted = False

    async def interrupt(sessions, invocation, value, *args, **kwargs):
        nonlocal interrupted
        result = await original(sessions, invocation, value, *args, **kwargs)
        if value.step_id == "observe-0" and not interrupted:
            interrupted = True
            raise ProcessLost()
        return result

    monkeypatch.setattr(phase_execution, "_phase", interrupt)

    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            invocation = InvestigationInvocation(runtime=runtime)
            with pytest.raises(ProcessLost):
                await runner.ainvoke(context=invocation)
            await runner.ainvoke(context=invocation)
            await runner.ainvoke(context=invocation)
            assert len(calls) == 2 and metrics.queries == 1
            async with sessions() as session:
                rows = await session.scalars(select(ResultRow).join(OperationRow,
                    ResultRow.operation_key == OperationRow.operation_key).where(OperationRow.operation_type == "OBSERVATION"))
                assert ledger.read_artifact(rows.one()).observation.stop_reason == "done"

    asyncio.run(scenario())

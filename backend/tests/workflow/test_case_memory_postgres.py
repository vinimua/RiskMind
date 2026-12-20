"""真实 PG：只从正式账本构造本次规划输入。"""
import json
import asyncio
from dataclasses import replace
import pytest
from sqlalchemy import select
from postgres_support import database, pytestmark
from workflow_runner_support import Agent, resources, seed, context, retrieval
from risk_platform.workflow.invocation import InvestigationInvocation
from risk_platform.workflow.persistence import repository as ledger
from risk_platform.workflow.persistence.contracts import RoundRecord
from risk_platform.workflow.persistence.models import ResultRow
from risk_platform.memory.models import CaseMemoryRow, ContextSnapshotRow
from risk_platform.workflow.runtime import InvestigationAccessError


def test_ledger_history_is_authorized_without_derived_memory(database, monkeypatch):
    from risk_platform.workflow.planning import round_material
    from types import SimpleNamespace
    agent = Agent()
    retrieval(monkeypatch, agent)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            await seed(sessions)
            runtime = await context(sessions)
            first = await runner.ainvoke(plan_id="P", context=InvestigationInvocation(runtime=runtime))
            second = RoundRecord(investigation_id="I", round_id="R2", round_number=2)
            later = replace(runtime, round=second)
            invocation = SimpleNamespace(max_tasks=10)
            async with sessions.begin() as session:
                await ledger.register_round(session, second)
                assert not await round_material(session, invocation, runtime)
                history = await round_material(session, invocation, later)
                assert history["previous_observations"][0].observation_id == first["observation"].observation_id
                assert len(history["previous_tasks"]) == 2
                assert not (await session.scalars(select(CaseMemoryRow))).all()
                assert not (await session.scalars(select(ContextSnapshotRow))).all()
            revoked = replace(later.tools[0], authorize=lambda *_: False)
            with pytest.raises(InvestigationAccessError):
                async with sessions.begin() as session:
                    await round_material(session, invocation, replace(later, tools=(revoked,)))
    asyncio.run(scenario())


@pytest.mark.parametrize("tight", [False, True])
def test_three_rounds_only_compact_under_pressure(database, monkeypatch, tight):
    from risk_platform.agents import investigation
    from risk_platform.memory import investigation_memory
    from risk_platform.workflow.observation import ObservationDraft
    from risk_platform.workflow.contracts import InvestigationPlan, InvestigationTask
    produced, payloads = [], []
    compact = investigation_memory.compact_round
    def track(*args, **kwargs):
        record = compact(*args, **kwargs)
        produced.append(record)
        return record

    monkeypatch.setattr(investigation_memory, "compact_round", track)
    if tight:
        monkeypatch.setattr(investigation, "PLANNING_DIALOGUE", investigation.PLANNING_INPUT - 513)

    class Planner(Agent):
        def initial_plan(self, source, **kwargs):
            messages, _ = investigation.initial_planning_request(source, **kwargs)
            payloads.append(json.loads(messages[1]["content"]))
            return InvestigationPlan(goal="后续调查", tasks=[InvestigationTask(
                task_id=f"NEXT{len(payloads)}", objective="调查历史记录", agent_name="knowledge",
                agent_definition=self.definition, expected_result="线索"*120)])

        async def observe_round(self, *args, **kwargs):
            if len(payloads) < 2:
                return ObservationDraft(findings=(), unresolved_questions=("待核实",), action="CONTINUE")
            return await super().observe_round(*args, **kwargs)

    agent = Planner()
    retrieval(monkeypatch, agent)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            await seed(sessions)
            runtime = await context(sessions)
            await runner.ainvoke(plan_id="P", context=InvestigationInvocation(runtime=runtime))
            assert len(payloads) == 2
            assert "historical_memory" not in payloads[0]
            if tight:
                assert payloads[1]["historical_memory"] == [produced[0]]
                assert [r["round_id"] for r in produced] == ["R"]
                assert len(payloads[1]["observations"]) == 1
                assert [t["task_id"] for t in payloads[1]["previous_tasks"]] == ["NEXT1"]
            else:
                assert not produced and "historical_memory" not in payloads[1]
                assert len(payloads[1]["observations"]) == 2
                assert len(payloads[1]["previous_tasks"]) == 3
            count = len(produced)
            await runner.ainvoke(plan_id="P", context=InvestigationInvocation(runtime=runtime))
            assert len(produced) == count and len(payloads) == 2
            async with sessions() as session:
                assert not (await session.scalars(select(CaseMemoryRow))).all()
                assert not (await session.scalars(select(ContextSnapshotRow))).all()
                assert len((await session.scalars(select(ResultRow).where(ResultRow.observation_id.is_not(None)))).all()) == 3
    asyncio.run(scenario())


def test_observation_prior_evidence_scope_and_replay(database, monkeypatch):
    from types import SimpleNamespace
    from openai.types.chat import ChatCompletionMessage
    from risk_platform.agents.investigation import InvestigationAgent
    from risk_platform.workflow.contracts import InvestigationPlan, InvestigationTask
    from risk_platform.workflow import phase_execution, access
    from risk_platform.workflow.persistence.models import OperationRow
    from workflow_runner_support import ProcessLost

    calls = []
    class Planner(Agent):
        observe_round = InvestigationAgent.observe_round

        def initial_plan(self, source, **kwargs):
            return InvestigationPlan(goal="verify", tasks=[InvestigationTask(task_id="T0",
                objective="check", agent_name="knowledge", agent_definition=self.definition,
                expected_result="evidence")])

        def respond(self, **request):
            messages = request["messages"]
            data = json.loads(messages[1]["content"])
            calls.append(data)
            name = "submit_observation"
            if not data["previous_observations"]:
                args = dict(findings=[], unresolved_questions=["verify"], action="CONTINUE")
            elif len(messages) == 2:
                old = data["previous_observations"][0]
                assert old["round_id"] == "R" and old["source_id"]
                name = "read_execution_result"
                args = dict(execution_id=old["task_refs"][0]["execution_ids"][0])
            else:
                page = json.loads(messages[-1]["content"])
                assert page["round_id"] == "R"
                item = page["items"][0]
                source = dict(execution_id=page["execution_id"], context_id=item["reference_id"],
                              source=item["sources"][0], quote=item["content"])
                args = dict(findings=[dict(statement="verified", sources=[source])],
                            unresolved_questions=[], action="STOP", stop_reason="done")
            reply = ChatCompletionMessage(role="assistant", content=None, tool_calls=[dict(
                id=f"call-{len(calls)}", type="function", function=dict(name=name, arguments=json.dumps(args)))])
            return SimpleNamespace(choices=[SimpleNamespace(finish_reason="tool_calls", message=reply)])

    agent = Planner()
    agent.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=agent.respond)))
    retrieval(monkeypatch, agent)
    original = phase_execution._phase
    interrupted = False

    async def interrupt(sessions, invocation, value, *args, **kwargs):
        nonlocal interrupted
        result = await original(sessions, invocation, value, *args, **kwargs)
        if value.step_id == "observe-0" and value.round_id != "R" and not interrupted:
            interrupted = True
            raise ProcessLost()
        return result

    monkeypatch.setattr(phase_execution, "_phase", interrupt)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            await seed(sessions, count=1)
            runtime = await context(sessions)
            invocation = InvestigationInvocation(runtime=runtime)
            with pytest.raises(ProcessLost):
                await runner.ainvoke(plan_id="P", context=invocation)
            final = await runner.ainvoke(plan_id="P", context=invocation)
            assert len(calls) == 3
            observation = final["observation"]
            assert observation.status == "SUCCEEDED", observation
            prior_id = observation.findings[0].sources[0].execution_id
            assert prior_id not in observation.execution_refs
            await runner.ainvoke(plan_id="P", context=invocation)
            assert len(calls) == 3
            async with sessions() as session:
                row = await session.scalar(select(OperationRow).where(
                    OperationRow.operation_type == "OBSERVATION", OperationRow.round_id != "R"))
                operation = ledger.read_operation(row)
                with pytest.raises(ledger.LedgerIntegrityError):
                    await ledger.prior_executions(session, operation, observation.execution_refs)
                with pytest.raises(ledger.LedgerIntegrityError):
                    await ledger.prior_executions(session, operation.model_copy(update={"investigation_id":"other"}), [prior_id])
                denied = replace(runtime, authorize_resource=lambda *_: False)
                with pytest.raises(InvestigationAccessError):
                    await access.authorized_prior_results(session, operation, denied, [prior_id])
    asyncio.run(scenario())

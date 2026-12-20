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
    def track(*args):
        record = compact(*args)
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

        def observe_round(self, *args, **kwargs):
            if len(payloads) < 2:
                return ObservationDraft(findings=(), unresolved_questions=("待核实",), action="CONTINUE")
            return super().observe_round(*args, **kwargs)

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

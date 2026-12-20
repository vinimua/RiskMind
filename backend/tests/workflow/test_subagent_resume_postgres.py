"""续接复用唯一主图和正式账本；不把历史工具调用重新执行。"""
import asyncio
import json
from dataclasses import replace

import pytest
from sqlalchemy import select

from postgres_support import database, pytestmark
from workflow_runner_support import resources, retrieval
from test_subagent_execution_postgres import Model, Planner, seed
from risk_platform.workflow.contracts import InvestigationTask, InvestigationPlan
from risk_platform.workflow.observation import ObservationDraft
from risk_platform.workflow.persistence import repository as ledger
from risk_platform.workflow.persistence.contracts import AcceptedPlan, RoundRecord
from risk_platform.workflow.persistence.models import AcceptedPlanRow, PlanTaskRow, ResultRow, OperationRow
from risk_platform.workflow.invocation import InvestigationInvocation


class ResumeModel(Model):
    async def ainvoke(self, messages, **options):
        response = await super().ainvoke(messages, **options)
        old = [json.loads(m.content) for m in messages if m.type == "tool" and json.loads(m.content).get("historical")]
        if old and not response.tool_calls:
            page = old[-1]
            item = page["items"][0]
            answer = json.loads(response.content)
            answer["findings"] = [dict(statement="此前已取得的调查材料", sources=[item["source_id"]])]
            response.content = json.dumps(answer)
        return response


class ContinuingPlanner(Planner):
    def __init__(self):
        super().__init__(max_model_calls=2)
        self.tool_model = ResumeModel()
        self.rounds = 0

    def initial_plan(self, source, **options):
        if not options["resumable_agents"]:
            return super().initial_plan(source, **options)
        tasks = []
        for item in options["resumable_agents"]:
            tasks.append(InvestigationTask(objective="继续此前调查", expected_result="完成剩余调查",
                agent_name=item["agent_name"], agent_id=item["agent_id"], resume_from=item["result_id"],
                agent_definition=item["agent_definition"], agent_materials=tuple(item["agent_materials"])))
        return InvestigationPlan(goal="继续调查", tasks=tasks)

    async def observe_round(self, *args, **options):
        self.rounds += 1
        more = self.rounds == 1
        from risk_platform.execution.agent_contracts import AgentResult
        findings = () if more else tuple(f for result in options["agent_results"]
            for f in AgentResult.model_validate(result).findings)
        return ObservationDraft(findings=findings, unresolved_questions=("继续此前调查",) if more else (),
            action="CONTINUE" if more else "STOP", stop_reason=None if more else "已完成")


@pytest.mark.parametrize("interrupted", [False, True])
def test_two_agent_types_continue_without_repeating_tools_and_replay(database, monkeypatch, interrupted):
    agent = ContinuingPlanner()
    retrieval(monkeypatch, agent)
    if interrupted:
        from workflow_runner_support import ProcessLost
        from risk_platform.workflow import phase_execution
        original = phase_execution.model_phase
        lost = False
        async def commit_then_interrupt(*args, **kwargs):
            nonlocal lost
            response = await original(*args, **kwargs)
            if kwargs["task"].resume_from and not lost:
                lost = True
                raise ProcessLost()
            return response
        monkeypatch.setattr(phase_execution, "model_phase", commit_then_interrupt)

    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            if interrupted:
                with pytest.raises(ProcessLost):
                    await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            output = await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert agent.rounds == 2 and agent.tool_model.requests == 6
            assert metrics.queries == 1
            assert len(output["task_execution_results"]) == 4
            requests = agent.tool_model.requests
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert agent.tool_model.requests == requests and metrics.queries == 1
            async with sessions() as session:
                bindings = list(await session.scalars(select(PlanTaskRow)))
                assert len(bindings) == 4 and len({b.agent_id for b in bindings}) == 2
                assert sum(b.resume_from is not None for b in bindings) == 2
                rows = list(await session.scalars(select(ResultRow).join(OperationRow,
                    ResultRow.operation_key == OperationRow.operation_key).where(OperationRow.operation_type == "AGENT_RESULT")))
                outcomes = [ledger.read_artifact(row).task_result for row in rows]
                assert sorted(o.status for o in outcomes) == ["COMPLETED", "COMPLETED", "PARTIAL", "PARTIAL"]
                assert all(len(o.execution_refs) == 2 for o in outcomes)
                assert sorted(o.tool_calls for o in outcomes) == [0, 0, 2, 2]
                assert sum(len(o.findings) for o in outcomes) == 2
                assert len(output["observation"].findings) == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("invalid", ["fork", "other_case", "definition", "permission", "budget"])
def test_resume_rejects_invalid_source_or_context_without_new_tools(database, monkeypatch, invalid):
    agent = ContinuingPlanner()
    agent.observe_round = Planner.observe_round.__get__(agent)
    retrieval(monkeypatch, agent)

    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            async with sessions.begin() as session:
                plan_row = await session.scalar(select(AcceptedPlanRow))
                plan = ledger._read(plan_row, AcceptedPlan)
                previous = plan.plan.tasks[0]
                result = await session.scalar(select(ResultRow).join(OperationRow,
                    ResultRow.operation_key == OperationRow.operation_key).where(
                        OperationRow.task_id == previous.task_id, OperationRow.operation_type == "AGENT_RESULT"))
                task = InvestigationTask(agent_id=previous.agent_id, resume_from=result.result_id,
                    objective="继续", expected_result="完成", agent_name=previous.agent_name,
                    agent_definition=previous.agent_definition)
                await ledger.register_round(session, RoundRecord(investigation_id="I", round_id="R2", round_number=2))
            if invalid in ("fork", "other_case", "definition"):
                if invalid == "other_case":
                    target = "OTHER"
                else:
                    target = "I"
                if invalid == "definition":
                    task.agent_definition = task.agent_definition.model_copy(update={"system_prompt":"变更定义"})
                async def accept(plan_id):
                    async with sessions.begin() as session:
                        return await ledger.accept_plan(session, AcceptedPlan(schema_version=5, investigation_id=target, round_id="R2",
                            plan_id=plan_id, plan_version=1 if plan_id == "P2" else 2,
                            plan=InvestigationPlan(goal="继续", tasks=[task])))
                if invalid == "fork":
                    accepted = await asyncio.gather(accept("P2"), accept("P3"), return_exceptions=True)
                    assert sum(isinstance(item, ledger.LedgerConflictError) for item in accepted) == 1
                    winner = "P2" if not isinstance(accepted[0], Exception) else "P3"
                    # 相同正式请求重投仍返回原计划。
                    assert (await accept(winner)).plan_id == winner
                else:
                    with pytest.raises((ledger.LedgerIntegrityError, ledger.LedgerConflictError)):
                        await accept("P2")
            else:
                from risk_platform.workflow.subagent_history import authorize_history
                if invalid == "permission":
                    async with sessions() as session:
                        with pytest.raises(PermissionError):
                            await authorize_history(session, task, runtime=replace(runtime, tools=()))
                else:
                    # 必需输入已超预算时返回 PARTIAL，不登记新的模型调用。
                    from risk_platform.agents.subagents import execute_task
                    monkeypatch.setattr("risk_platform.core.token_budget.request_tokens", lambda *a, **k: 30000)
                    async def save_partial(outcome, **kwargs):
                        assert outcome.status == "PARTIAL" and outcome.model_calls == 0
                        return outcome
                    monkeypatch.setattr("risk_platform.workflow.phase_execution.task_result_phase", save_partial)
                    from types import SimpleNamespace
                    outcome, _ = await execute_task(task, runtime.investigation.planning_input, goal="继续", agent=agent,
                        call=SimpleNamespace(runtime=runtime, execution=SimpleNamespace(
                            identity=SimpleNamespace(plan_id="P2"))), sessions=sessions)
                    assert outcome.stop_reason == "INPUT_OR_TOKEN_BUDGET_EXHAUSTED"
            assert metrics.queries == 1
            assert agent.tool_model.requests == 4
    asyncio.run(scenario())


def test_authorization_and_catalogue_do_not_build_model_messages(database, monkeypatch):
    from risk_platform.workflow import subagent_history
    agent = Planner()
    retrieval(monkeypatch, agent)

    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            async with sessions() as session:
                catalogue = await subagent_history.resumable_agents(session, runtime=runtime)
                model_keys = set(await session.scalars(select(OperationRow.operation_key).where(
                    OperationRow.operation_type == "AGENT_MODEL")))
            source = catalogue[0]
            task = InvestigationTask(objective="继续", expected_result="结果", agent_id=source["agent_id"],
                resume_from=source["result_id"], agent_name=source["agent_name"], agent_definition=source["agent_definition"])
            def forbidden(*args, **kwargs):
                raise AssertionError("授权或目录查询不应生成模型消息")
            monkeypatch.setattr(subagent_history, "project_tool_results", forbidden)
            monkeypatch.setattr(subagent_history, "history_messages", forbidden)
            from sqlalchemy import event
            def reject_model_read(row, context):
                assert row.operation_key not in model_keys, "授权查询不应读取旧模型结果行"
            event.listen(ResultRow, "load", reject_model_read)
            try:
                history, results, _ = await subagent_history.load_authorized_history(sessions, task, runtime=runtime)
            finally:
                event.remove(ResultRow, "load", reject_model_read)
            assert len(history) == 1 and len(results) == 2
            monkeypatch.setattr(subagent_history, "history_chain", forbidden)
            async with sessions() as session:
                assert len(await subagent_history.resumable_agents(session, runtime=runtime)) == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("invalid", [None, "version", "window"])
def test_continued_metric_query_uses_authorized_prior_definition(database, monkeypatch, invalid):
    from langchain_core.messages import AIMessage
    agent = ContinuingPlanner()
    agent.definitions = {name: d.model_copy(update={"max_model_calls": 1}) for name, d in agent.definitions.items()}
    original = agent.tool_model.ainvoke

    async def choose(messages, **options):
        response = await original(messages, **options)
        if response.tool_calls and response.tool_calls[0]["name"] == "query_model_metrics":
            if invalid == "version":
                response.tool_calls[0]["args"]["definition_version"] = "unknown"
            elif invalid == "window":
                response.tool_calls[0]["args"]["start_date"] = "2026-10-01"
        return response
    agent.tool_model.ainvoke = choose
    retrieval(monkeypatch, agent)

    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, client = await seed(sessions)
            output = await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert agent.rounds == 2
            assert client.queries == (1 if invalid is None else 0)
            directory = [r for r in output["task_execution_results"] if r.tool_name == "list_metric_definitions"]
            queries = [r for r in output["task_execution_results"] if r.tool_name == "query_model_metrics"]
            assert len(directory) == len(queries) == 1
            assert directory[0].task_id != queries[0].task_id
            assert queries[0].status == ("SUCCEEDED" if invalid is None else "REJECTED")
            requests = agent.tool_model.requests
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert agent.tool_model.requests == requests
            assert client.queries == (1 if invalid is None else 0)
    asyncio.run(scenario())


@pytest.mark.parametrize("change_version", [False, True])
def test_method_bodies_are_sent_once_across_resume(database, monkeypatch, change_version):
    agent = ContinuingPlanner()
    initial = agent.initial_plan
    method = dict(name="method", resource="SKILL.md", digest="a" * 64, content="UNIQUE_METHOD_BODY")
    newer = method | dict(digest="b" * 64, content="NEW_METHOD_BODY")
    def plan(*args, **kwargs):
        result = initial(*args, **kwargs)
        for task in result.tasks:
            task.agent_materials = (newer if change_version and kwargs["resumable_agents"] else method,)
        return result
    agent.initial_plan = plan
    choose = agent.tool_model.ainvoke
    async def inspect(messages, **options):
        assert sum(m.content.count("UNIQUE_METHOD_BODY") for m in messages) == 1
        current = json.loads([m.content for m in messages if m.type == "human"][-1])
        continued = current["task"] == "继续此前调查"
        expected = newer if change_version and continued else method
        assert current["method_refs"] == [{key: expected[key] for key in ("name", "resource", "digest")}]
        assert sum(m.content.count("NEW_METHOD_BODY") for m in messages) == int(change_version and continued)
        if continued:
            old = [json.loads(m.content) for m in messages if m.type == "human" and json.loads(m.content).get("historical")]
            assert old[0]["method_refs"][0]["digest"] == method["digest"]
        return await choose(messages, **options)
    agent.tool_model.ainvoke = inspect
    retrieval(monkeypatch, agent)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert agent.rounds == 2
    asyncio.run(scenario())


def test_resume_rebuilds_parallel_batch_and_cites_both_sources(database, monkeypatch):
    from langchain_core.messages import AIMessage

    agent = ContinuingPlanner()
    agent.definitions = {name: definition for name, definition in agent.definitions.items()
                         if "knowledge_search" in definition.tools}
    retrieval(monkeypatch, agent)
    source_ids = []

    class BatchModel(Model):
        async def ainvoke(self, messages, **options):
            self.requests += 1
            replies = [m for m in messages if m.type == "tool"]
            if not replies:
                return AIMessage(content="", tool_calls=[
                    dict(id=key, name="knowledge_search", args={"query": key, "top_k": 1})
                    for key in ("background", "validation")],
                    response_metadata={"finish_reason": "tool_calls"})
            assert [m.tool_call_id for m in replies] == ["background", "validation"]
            batch = next(i for i, m in enumerate(messages) if getattr(m, "tool_calls", []))
            assert messages[batch + 1:batch + 3] == replies
            pages = [json.loads(m.content) for m in replies]
            findings = []
            if all(page.get("historical") for page in pages):
                source_ids.extend(page["execution_id"] for page in pages)
                findings = [dict(statement="Historical material",
                    sources=[page["items"][0]["source_id"] for page in pages])]
            return AIMessage(content="", tool_calls=[dict(id="submit", name="submit_task_result", args=dict(status="COMPLETED", findings=findings,
                unresolved_questions=[], stop_reason="done"))], response_metadata={"finish_reason":"tool_calls"})

    agent.tool_model = BatchModel()

    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            invocation = InvestigationInvocation(runtime=runtime)
            output = await runner.ainvoke(context=invocation)
            assert output["round_complete"] and agent.rounds == 2
            assert agent.tool_model.requests == 3
            assert sorted(event for event in agent.events if event.startswith("search:")) == [
                "search:background", "search:validation"]
            assert len(set(source_ids)) == 2
            finding, = output["observation"].findings
            assert [source.execution_id for source in finding.sources] == source_ids
            async with sessions() as session:
                bindings = list(await session.scalars(select(PlanTaskRow)))
                assert len(bindings) == 2 and len({b.agent_id for b in bindings}) == 1
                assert sum(b.resume_from is not None for b in bindings) == 1
            await runner.ainvoke(context=invocation)
            assert agent.tool_model.requests == 3

    asyncio.run(scenario())

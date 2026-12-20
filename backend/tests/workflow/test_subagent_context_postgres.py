"""真实阶段账本验证预算超限、恢复与只读补回。"""
import json
import pytest
from sqlalchemy import select
from langchain_core.messages import AIMessage
from postgres_support import database, pytestmark
from workflow_runner_support import resources, retrieval, ProcessLost
from test_subagent_execution_postgres import Planner, Model, seed
from risk_platform.workflow.invocation import InvestigationInvocation
from risk_platform.workflow.persistence.models import OperationRow, ResultRow
from risk_platform.workflow.persistence import repository as ledger


def test_current_assignment_precedes_calls_and_projection_survives_replay(database, monkeypatch):
    import asyncio
    monkeypatch.setenv("RISK_SUBAGENT_COMPACT_AT", "1")
    # 让旧正文大于定位信息和补入的发现，确保这次压缩确实节省预算。
    from risk_platform.workflow import observation
    original_projection = observation.project_tool_results

    def large_page(results, **options):
        pages = original_projection(results, **options)
        if options.get("include_reference_schema") is False:
            assert options["max_tokens"] is None
            for page in pages:
                for item in page["items"]:
                    item["details"] = "历史查询明细" * 150
        return pages

    monkeypatch.setattr(observation, "project_tool_results", large_page)
    agent = Planner()
    retrieval(monkeypatch, agent)
    choose = agent.tool_model.ainvoke
    seen, corrected = [], []

    async def inspect(messages, **options):
        assert [m.type for m in messages[:2]] == ["system", "human"]
        assignment = json.loads(messages[1].content)
        assert assignment["task"] and "tool_limits" in assignment
        if len(messages) < 6:
            response = await choose(messages, **options)
            if len(messages) == 4:
                response.tool_calls[0]["args"]["task_progress"] = dict(
                    analyses=[dict(statement="已取得首项材料", sources=["S1"])],
                    unresolved_questions=["还需要核对第二项吗？"])
            return response
        assert [m.type for m in messages[2:6]] == ["ai", "tool"] * 2
        if len(messages) == 6:
            old, recent = (json.loads(messages[i].content) for i in (3, 5))
            assert old["execution_id"] and old["body_omitted"] and "items" not in old
            assert recent["items"][0]["source_id"] == "S2"
            progress = assignment["working_memory"]
            assert set(progress) == {"analyses", "unresolved_questions"}
            assert progress["analyses"][0]["statement"] == "已取得首项材料"
            assert progress["analyses"][0]["sources"][0]["execution_id"] == old["execution_id"]
            assert progress["unresolved_questions"] == [dict(id="Q1", question="还需要核对第二项吗？")]
            assert "task_progress" not in messages[4].tool_calls[0]["args"]
            seen.append(assignment["task"])
            source = "S1"  # 故意引用已移出的结果，必须触发修正。
        else:
            assert len(messages) == 7 and "引用未通过校验" in messages[-1].content
            corrected.append(assignment["task"])
            source = "S2"
        return AIMessage(content="", tool_calls=[dict(id="submit", name="submit_task_result", args=dict(status="COMPLETED",
            findings=[dict(statement="已取得本次查询结果", sources=[source])],
            unresolved_questions=[], stop_reason="完成"))], response_metadata={"finish_reason":"tool_calls"},
            usage_metadata={"input_tokens":100,"output_tokens":50,"total_tokens":150})

    monkeypatch.setattr(agent.tool_model, "ainvoke", inspect)
    from risk_platform.workflow import phase_execution
    original = phase_execution.model_phase
    interrupted = False

    async def stop_after_progress(*args, **kwargs):
        nonlocal interrupted
        response, failure = await original(*args, **kwargs)
        if kwargs["step_id"] == "model-1" and not interrupted:
            assert "task_progress" in response.tool_calls[0]["args"]
            interrupted = True
            raise ProcessLost()
        return response, failure

    monkeypatch.setattr(phase_execution, "model_phase", stop_after_progress)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            invocation = InvestigationInvocation(runtime=runtime)
            with pytest.raises(ProcessLost):
                await runner.ainvoke(context=invocation)
            await runner.ainvoke(context=invocation)
            await runner.ainvoke(context=invocation)
            assert agent.tool_model.requests == 4
            assert len(seen) == len(set(seen)) == 2
            assert sorted(corrected) == sorted(seen)
            async with sessions() as session:
                rows = await session.scalars(select(ResultRow).join(OperationRow,
                    OperationRow.operation_key == ResultRow.operation_key).where(
                    OperationRow.operation_type == "AGENT_RESULT"))
                outcomes = [ledger.read_artifact(row).task_result for row in rows]
            assert len(outcomes) == 2
            for outcome in outcomes:
                assert outcome.status == "COMPLETED"
                assert outcome.findings[0].sources[0].execution_id == outcome.execution_refs[1]
            assert metrics.queries == 1
    asyncio.run(scenario())


class ReadModel(Model):
    async def ainvoke(self, messages, **options):
        pages = [json.loads(m.content) for m in messages if m.type == "tool"]
        if len(pages) == 1:
            self.requests += 1
            return AIMessage(content="", tool_calls=[dict(id="recall", name="read_execution_result",
                args={"execution_id": pages[0]["execution_id"]})],
                response_metadata={"finish_reason":"tool_calls"},
                usage_metadata={"input_tokens":100,"output_tokens":50,"total_tokens":150})
        return await super().ainvoke(messages, **options)


class OverflowModel(Model):
    def __init__(self, always=False):
        super().__init__()
        self.always = always

    async def ainvoke(self, messages, **options):
        assert not options.get("response_format")
        assert all("有损摘要" not in str(m.content) for m in messages)
        if sum(m.type == "tool" for m in messages) >= (1 if self.always else 2):
            import httpx
            from openai import BadRequestError
            raise BadRequestError("context full", response=httpx.Response(400,
                request=httpx.Request("POST", "https://model.invalid")), body={"code":"context_length_exceeded"})
        return await super().ainvoke(messages, **options)


def test_no_complete_old_interaction_to_compact_returns_partial_not_uncertain(database, monkeypatch):
    from risk_platform.workflow.persistence.models import AttemptRow
    agent = Planner()
    agent.tool_model = OverflowModel(always=True)
    retrieval(monkeypatch, agent)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            output = await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert output["round_complete"]
            async with sessions() as session:
                rows = await session.scalars(select(ResultRow).join(OperationRow,
                    OperationRow.operation_key == ResultRow.operation_key).where(
                    OperationRow.operation_type == "AGENT_RESULT"))
                outcomes = [ledger.read_artifact(row).task_result for row in rows]
                assert len(outcomes) == 2 and all(o.status == "PARTIAL" for o in outcomes)
                attempts = list(await session.scalars(select(AttemptRow)))
                assert not any(a.status == "UNCERTAIN" for a in attempts)
                assert sum(a.resolution_code == "CONTEXT_BUDGET_EXHAUSTED" for a in attempts) == 2
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert metrics.queries == 0
    import asyncio
    asyncio.run(scenario())


def test_overflow_and_interrupted_partial_commit_do_not_trigger_summary(database, monkeypatch):
    from risk_platform.workflow import phase_execution
    agent = Planner()
    agent.tool_model = OverflowModel()
    retrieval(monkeypatch, agent)
    saved = phase_execution.task_result_phase
    lost = False
    async def interrupt_result(outcome, **kwargs):
        nonlocal lost
        assert outcome.status == "PARTIAL" and outcome.tokens_used == 300
        if not lost:
            lost = True
            raise ProcessLost()
        return await saved(outcome, **kwargs)
    monkeypatch.setattr(phase_execution, "task_result_phase", interrupt_result)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            invocation = InvestigationInvocation(runtime=runtime)
            with pytest.raises(ProcessLost):
                await runner.ainvoke(context=invocation)
            output = await runner.ainvoke(context=invocation)
            assert output["round_complete"]
            assert metrics.queries == 1
    import asyncio
    asyncio.run(scenario())


def test_read_saved_results_never_reexecutes_business_tool(database, monkeypatch):
    agent = Planner()
    agent.tool_model = ReadModel()
    retrieval(monkeypatch, agent)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            async with sessions() as session:
                rows = list(await session.scalars(select(OperationRow)))
                assert sum(r.operation_type == "TOOL_EXECUTION" for r in rows) == 2
                assert sum(r.operation_type == "AGENT_CONTEXT" for r in rows) == 2
            assert metrics.queries == 0
            requests = agent.tool_model.requests
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert agent.tool_model.requests == requests and metrics.queries == 0
    import asyncio
    asyncio.run(scenario())


@pytest.mark.parametrize("error_type", [ledger.LedgerIntegrityError, ledger.LedgerConflictError])
def test_read_ledger_errors_propagate_without_committing_fake_parameter_failure(database, monkeypatch, error_type):
    from risk_platform.workflow import phase_execution
    agent = Planner()
    agent.tool_model = ReadModel()
    retrieval(monkeypatch, agent)
    original = phase_execution.context_phase
    async def broken_read(*args, **kwargs):
        if kwargs["step_id"].startswith("read-"):
            raise error_type("READ_LEDGER_BROKEN")
        return await original(*args, **kwargs)
    monkeypatch.setattr(phase_execution, "context_phase", broken_read)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            with pytest.raises(error_type, match="READ_LEDGER_BROKEN"):
                await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            async with sessions() as session:
                assert not list(await session.scalars(select(OperationRow).where(
                    OperationRow.operation_type == "AGENT_RESULT")))
    import asyncio
    asyncio.run(scenario())


def test_read_page_respects_single_request_window_with_large_total_budget(database, monkeypatch):
    from risk_platform.core import token_budget
    from risk_platform.workflow import observation
    agent = Planner()
    agent.definitions = {name: value.model_copy(update={"max_tokens": 100000})
        for name, value in agent.definitions.items()}
    agent.tool_model = ReadModel()
    retrieval(monkeypatch, agent)
    original = token_budget.request_tokens
    def cost(messages, tools=()):
        if any(c["name"] == "read_execution_result" for m in messages for c in getattr(m, "tool_calls", [])):
            reads = [m for m in messages if getattr(m, "tool_call_id", None) == "recall"]
            return 23500 + (original(reads) if reads else 0)
        return original(messages, tools)
    monkeypatch.setattr(token_budget, "request_tokens", cost)
    pages = []
    def page(result, *, start_item, max_tokens):
        value = dict(execution_id=result.execution_id,
            items=[dict(reference_id=f"P{i}", content='\\"' * 30) for i in range(4)],
            next_item=None, total_items=4)
        pages.append(value)
        return value
    monkeypatch.setattr(observation, "result_page", page)
    async def scenario():
        async with resources(database, agent, setup=True, round_token_budget=200000) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert len(pages) == 2
            for value in pages:
                assert 0 < len(value["items"]) < 4
                assert value["next_item"] == len(value["items"])
                from langchain_core.messages import ToolMessage
                message = ToolMessage(tool_call_id="recall", content=json.dumps(value, ensure_ascii=False))
                assert original([message]) <= 500
    import asyncio
    asyncio.run(scenario())


def test_invalid_page_is_known_request_failure_without_swallowing_ledger_errors(database, monkeypatch):
    from risk_platform.workflow.persistence.models import AttemptRow
    agent = Planner()
    agent.tool_model = ReadModel()
    original = agent.tool_model.ainvoke
    async def invalid_page(messages, **options):
        response = await original(messages, **options)
        for selected in response.tool_calls:
            if selected["name"] == "read_execution_result":
                selected["args"]["start_item"] = 999
        return response
    agent.tool_model.ainvoke = invalid_page
    retrieval(monkeypatch, agent)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            async with sessions() as session:
                rows = list(await session.scalars(select(ResultRow).join(OperationRow,
                    OperationRow.operation_key == ResultRow.operation_key).where(
                    OperationRow.operation_type == "AGENT_RESULT")))
                assert len(rows) == 2
                assert all(ledger.read_artifact(row).task_result.stop_reason == "INVALID_HISTORY_READ" for row in rows)
                assert not list(await session.scalars(select(AttemptRow).where(AttemptRow.status == "STARTED")))
    import asyncio
    asyncio.run(scenario())

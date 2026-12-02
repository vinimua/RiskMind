"""真实阶段账本验证压缩提交、恢复与只读补回。"""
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
from risk_platform.workflow.persistence.contracts import AcceptedPlan


class CompactModel(Model):
    def __init__(self):
        super().__init__()
        self.summaries = 0

    async def ainvoke(self, messages, **options):
        if options.get("response_format"):
            self.summaries += 1
            return AIMessage(content=json.dumps({"summary": "已查询初始材料，仍需完成任务。"}),
                response_metadata={"finish_reason": "stop"},
                usage_metadata={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120})
        # 摘要后仅剩最近一组结果，仍然可以完成任务。
        if any("有损摘要" in str(m.content) for m in messages):
            self.requests += 1
            return AIMessage(content=json.dumps(dict(status="COMPLETED", findings=[],
                unresolved_questions=[], stop_reason="已完成")), response_metadata={"finish_reason":"stop"},
                usage_metadata={"input_tokens":100,"output_tokens":50,"total_tokens":150})
        return await super().ainvoke(messages, **options)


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


class OverflowModel(CompactModel):
    def __init__(self, always=False):
        super().__init__()
        self.always = always

    async def ainvoke(self, messages, **options):
        if not options.get("response_format") and (self.always or not any(
                "有损摘要" in str(m.content) for m in messages)) and sum(m.type == "tool" for m in messages) >= (1 if self.always else 2):
            import httpx
            from openai import BadRequestError
            raise BadRequestError("context full", response=httpx.Response(400,
                request=httpx.Request("POST", "https://model.invalid")), body={"code":"context_length_exceeded"})
        return await super().ainvoke(messages, **options)


def test_explicit_provider_overflow_retries_only_model_once(database, monkeypatch):
    agent = Planner()
    agent.tool_model = OverflowModel()
    retrieval(monkeypatch, agent)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            output = await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert output["round_complete"] and agent.tool_model.summaries == 2
            assert metrics.queries == 1
            requests = agent.tool_model.requests
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert agent.tool_model.requests == requests and agent.tool_model.summaries == 2
    import asyncio
    asyncio.run(scenario())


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
            assert metrics.queries == 0 and agent.tool_model.summaries == 0
    import asyncio
    asyncio.run(scenario())


def test_repeated_overflow_and_interrupted_partial_commit_preserve_summary_usage(database, monkeypatch):
    import httpx
    from openai import BadRequestError
    from risk_platform.workflow import phase_execution
    class RepeatedOverflow(OverflowModel):
        async def ainvoke(self, messages, **options):
            if not options.get("response_format") and any("有损摘要" in str(m.content) for m in messages):
                raise BadRequestError("still full", response=httpx.Response(400,
                    request=httpx.Request("POST", "https://model.invalid")), body={"code":"context_length_exceeded"})
            return await super().ainvoke(messages, **options)
    agent = Planner()
    agent.tool_model = RepeatedOverflow()
    retrieval(monkeypatch, agent)
    saved = phase_execution.task_result_phase
    lost = False
    async def interrupt_result(outcome, **kwargs):
        nonlocal lost
        assert outcome.status == "PARTIAL" and outcome.tokens_used == 420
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
            assert output["round_complete"] and agent.tool_model.summaries == 2
            assert metrics.queries == 1
    import asyncio
    asyncio.run(scenario())


def test_timeout_after_committed_overflow_summary_preserves_usage_on_recovery(database, monkeypatch):
    from risk_platform.workflow import phase_execution
    class RetryTimeout(OverflowModel):
        async def ainvoke(self, messages, **options):
            if not options.get("response_format") and any("有损摘要" in str(m.content) for m in messages):
                raise TimeoutError("补救请求超时")
            return await super().ainvoke(messages, **options)
    agent = Planner()
    agent.tool_model = RetryTimeout()
    retrieval(monkeypatch, agent)
    saved = phase_execution.task_result_phase
    lost = False
    async def interrupt_result(outcome, **kwargs):
        nonlocal lost
        assert outcome.status == "PARTIAL" and outcome.stop_reason == "AGENT_REQUEST_TIMEOUT"
        assert outcome.tokens_used == 420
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
            assert output["round_complete"] and agent.tool_model.summaries == 2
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
                from risk_platform.workflow.subagent_context import mark
                from langchain_core.messages import ToolMessage
                message = mark(ToolMessage(tool_call_id="recall", content=json.dumps(value, ensure_ascii=False)),
                    "knowledge", 1)
                assert original([message]) <= 500
    import asyncio
    asyncio.run(scenario())


def test_reused_summary_does_not_subtract_historical_duration_from_new_model_requests(database, monkeypatch):
    import asyncio
    from risk_platform.workflow import phase_execution, subagent_context
    from risk_platform.workflow.persistence.recovery_contracts import RecoveryPolicy
    class DelayedOverflow(OverflowModel):
        async def ainvoke(self, messages, **options):
            await asyncio.sleep(0.02)
            return await super().ainvoke(messages, **options)
    agent = Planner()
    agent.definitions = {"knowledge": agent.definitions["knowledge"]}
    agent.tool_model = DelayedOverflow()
    retrieval(monkeypatch, agent)
    summarize = subagent_context.summarize_context
    async def slow_historical_summary(*args, **kwargs):
        context = await summarize(*args, **kwargs)
        return context | {"elapsed": 10.0}
    monkeypatch.setattr(subagent_context, "summarize_context", slow_historical_summary)
    original = phase_execution.context_phase
    lost = False
    async def interrupt_after_summary(*args, **kwargs):
        nonlocal lost
        context = await original(*args, **kwargs)
        if kwargs["step_id"].startswith("overflow-") and not lost:
            lost = True
            raise ProcessLost()
        return context
    monkeypatch.setattr(phase_execution, "context_phase", interrupt_after_summary)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            invocation = InvestigationInvocation(runtime=runtime)
            with pytest.raises(ProcessLost):
                await runner.ainvoke(context=invocation)
            await runner.ainvoke(context=invocation, policy=RecoveryPolicy(retry_uncertain=True))
            async with sessions() as session:
                row = await session.scalar(select(ResultRow).join(OperationRow,
                    OperationRow.operation_key == ResultRow.operation_key).where(
                    OperationRow.operation_type == "AGENT_MODEL", OperationRow.step_id == "model-2"))
                response = ledger.read_artifact(row).message
                assert response["response_metadata"]["agent_elapsed_seconds"] >= 0.03
            assert agent.tool_model.summaries == 1
    asyncio.run(scenario())


def test_final_answer_covered_by_summary_is_not_loaded_or_duplicated(database, monkeypatch):
    from risk_platform.workflow import subagent_history
    from risk_platform.workflow.persistence.models import AcceptedPlanRow
    agent = Planner()
    retrieval(monkeypatch, agent)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            async with sessions() as session:
                plan = ledger._read(await session.scalar(select(AcceptedPlanRow)), AcceptedPlan)
                previous = plan.plan.tasks[0]
                row = await session.scalar(select(ResultRow).join(OperationRow,
                    OperationRow.operation_key == ResultRow.operation_key).where(
                    OperationRow.task_id == previous.task_id, OperationRow.operation_type == "AGENT_RESULT"))
                outcome = ledger.read_artifact(row).task_result
                task = previous.model_copy(update={"task_id":"next", "resume_from":row.result_id})
            history, _, _ = await subagent_history.load_authorized_history(sessions, task, runtime=runtime)
            context = dict(summary="旧任务已总结", through=dict(task_id=previous.task_id, step=outcome.model_calls-1))
            async with sessions() as session:
                messages, shown = await subagent_history.history_messages(session, history, context=context)
                assert len(messages) == 1 and "旧任务已总结" in messages[0].content
                assert shown == {}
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


def test_new_tasks_inherit_committed_summary_without_reading_covered_model_rows(database, monkeypatch):
    from test_subagent_resume_postgres import ContinuingPlanner
    from risk_platform.core import token_budget
    from sqlalchemy import event
    agent = ContinuingPlanner()
    agent.definitions = {name: value.model_copy(update={"max_model_calls": 5})
        for name, value in agent.definitions.items()}
    agent.tool_model = CompactModel()
    retrieval(monkeypatch, agent)
    original = token_budget.request_tokens
    def cost(messages, tools=()):
        if sum(getattr(m, "type", None) == "tool" for m in messages) >= 2 and not any(
                "有损摘要" in str(getattr(m, "content", "")) for m in messages):
            return 25000
        return original(messages, tools)
    monkeypatch.setattr(token_budget, "request_tokens", cost)
    # 捕捉第二轮历史组装，不允许读取被摘要覆盖的 model-0。
    from risk_platform.workflow import subagent_history
    saved = subagent_history.history_messages
    async def check_history(session, history, *, context=None):
        assert context and context["through"]["step"] == 0
        keys = set(await session.scalars(select(OperationRow.operation_key).where(
            OperationRow.task_id.in_([entry[0].task_id for entry in history]),
            OperationRow.operation_type == "AGENT_MODEL", OperationRow.step_id == "model-0")))
        def loaded(target, _):
            assert target.operation_key not in keys
        event.listen(ResultRow, "load", loaded)
        try:
            return await saved(session, history, context=context)
        finally:
            event.remove(ResultRow, "load", loaded)
    monkeypatch.setattr(subagent_history, "history_messages", check_history)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            output = await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert output["round_complete"] and agent.rounds == 2
            assert agent.tool_model.summaries == 2 and metrics.queries == 1
    import asyncio
    asyncio.run(scenario())


@pytest.mark.parametrize("interrupt", [False, True])
def test_two_agent_types_commit_compaction_before_model_and_reuse_it(database, monkeypatch, interrupt):
    from risk_platform.workflow import phase_execution
    agent = Planner()
    agent.tool_model = CompactModel()
    retrieval(monkeypatch, agent)
    # execute_task 局部导入预算函数，使用真实消息形状触发低窗口测试。
    from risk_platform.core import token_budget
    original = token_budget.request_tokens
    def cost(messages, tools=()):
        if sum(getattr(m, "type", None) == "tool" for m in messages) >= 2 and not any(
                "有损摘要" in str(getattr(m, "content", "")) for m in messages):
            return 25000
        return original(messages, tools)
    monkeypatch.setattr(token_budget, "request_tokens", cost)
    saved = phase_execution.context_phase
    lost = False
    async def commit_then_interrupt(*args, **kwargs):
        nonlocal lost
        context = await saved(*args, **kwargs)
        if interrupt and not lost:
            lost = True
            raise ProcessLost()
        return context
    monkeypatch.setattr(phase_execution, "context_phase", commit_then_interrupt)

    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            invocation = InvestigationInvocation(runtime=runtime)
            if interrupt:
                with pytest.raises(ProcessLost):
                    await runner.ainvoke(context=invocation)
            output = await runner.ainvoke(context=invocation)
            assert output["round_complete"]
            assert agent.tool_model.summaries == 2
            assert metrics.queries == 1
            async with sessions() as session:
                rows = await session.scalars(select(ResultRow).join(OperationRow,
                    OperationRow.operation_key == ResultRow.operation_key).where(
                    OperationRow.operation_type == "AGENT_CONTEXT"))
                contexts = [ledger.read_artifact(row).context for row in rows]
                assert len(contexts) == 2
                assert all(c["kind"] == "compact" and c["through"]["step"] == 0 for c in contexts)
                outcomes = await session.scalars(select(ResultRow).join(OperationRow,
                    OperationRow.operation_key == ResultRow.operation_key).where(
                    OperationRow.operation_type == "AGENT_RESULT"))
                assert all(ledger.read_artifact(row).task_result.status == "COMPLETED" for row in outcomes)
            await runner.ainvoke(context=invocation)
            assert agent.tool_model.summaries == 2 and metrics.queries == 1
    import asyncio
    asyncio.run(scenario())

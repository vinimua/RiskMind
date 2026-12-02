"""真实账本验收任务并发、等待、取消与重新授权；不依赖真实模型服务。"""
import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from langchain_core.runnables import RunnableConfig
from sqlalchemy import select, func, text
from sqlalchemy.exc import DBAPIError

from postgres_support import database, pytestmark
from workflow_runner_support import resources, retrieval
from test_subagent_execution_postgres import Planner, Model, seed, definition
from risk_platform.workflow.invocation import InvestigationInvocation
from risk_platform.workflow.persistence import repository as ledger
from risk_platform.workflow.persistence.models import AcceptedPlanRow, OperationRow, ResultRow, TaskControlRow
from risk_platform.workflow.task_control import decide
from risk_platform.workflow.contracts import InvestigationTask, InvestigationPlan
from risk_platform.execution import actions


@pytest.mark.parametrize("after_tool", [False, True])
def test_model_timeout_is_local_and_replay_does_not_retry(database, monkeypatch, after_tool):
    from risk_platform.workflow.persistence.models import AttemptRow
    from workflow_runner_support import ProcessLost
    agent = Planner()
    retrieval(monkeypatch, agent)
    original_model, original_commit = Model.ainvoke, ledger.commit_result
    timed_out, interrupted = [], []
    async def model(model, messages, **options):
        import json
        task = json.loads(messages[-1].content)["task"]
        if task == "调查 knowledge" and (not after_tool or any(m.type == "tool" for m in messages)):
            timed_out.append(task)
            raise TimeoutError("模型请求超时")
        return await original_model(model, messages, **options)
    async def commit(session, attempt_id, result_id, artifact):
        if artifact.task_result is not None and artifact.task_result.stop_reason == "AGENT_REQUEST_TIMEOUT" and not interrupted:
            interrupted.append(True)
            raise ProcessLost()
        return await original_commit(session, attempt_id, result_id, artifact)
    monkeypatch.setattr(Model, "ainvoke", model)
    monkeypatch.setattr(ledger, "commit_result", commit)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            with pytest.raises(ProcessLost):
                await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            result = await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert [t.status for t in result["investigation_plan"].tasks] == ["PARTIAL", "COMPLETED"]
            assert metrics.queries == 1 and len(timed_out) == 1
            assert len([r for r in result["task_execution_results"] if r.task_id == "knowledge"]) == int(after_tool)
            async with sessions() as session:
                attempts = list(await session.scalars(select(AttemptRow)))
                assert not any(a.status in {"STARTED", "UNCERTAIN"} for a in attempts)
                assert sum(a.resolution_code == "AGENT_REQUEST_TIMEOUT" for a in attempts) == 1
    asyncio.run(scenario())


def test_outer_readonly_tool_timeout_does_not_stop_sibling(database, monkeypatch):
    from risk_platform.execution.tools import KNOWLEDGE_SEARCH
    from risk_platform.workflow.persistence.models import AttemptRow
    agent = Planner()
    agent.definitions["knowledge"] = agent.definitions["knowledge"].model_copy(update={"timeout_seconds": 1})
    retrieval(monkeypatch, agent)
    cancelled = []
    original = KNOWLEDGE_SEARCH.tool.coroutine
    async def slow(config: RunnableConfig, **arguments):
        try:
            await asyncio.sleep(2)
            return await original(config=config, **arguments)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
    monkeypatch.setattr(KNOWLEDGE_SEARCH.tool, "coroutine", slow)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            result = await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert [t.status for t in result["investigation_plan"].tasks] == ["PARTIAL", "COMPLETED"]
            assert metrics.queries == 1 and len(cancelled) == 1
            failed = next(r for r in result["task_execution_results"] if r.task_id == "knowledge")
            assert failed.status == "FAILED" and failed.error.code == "TOOL_REQUEST_TIMEOUT"
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert len(cancelled) == 1
            async with sessions() as session:
                assert not list(await session.scalars(select(AttemptRow).where(AttemptRow.status.in_(("STARTED", "UNCERTAIN")))))
    asyncio.run(scenario())


def test_bounded_parallel_models_and_plan_order(database, monkeypatch):
    agent = Planner()
    agent.definitions = {name: definition(name, ("knowledge_search",)) for name in ("one", "two", "three")}
    retrieval(monkeypatch, agent)
    async def scenario():
        active = maximum = arrived = 0
        first_pair = asyncio.Event()
        original = Model.ainvoke
        async def measured(model, messages, **options):
            nonlocal active, maximum, arrived
            active += 1
            maximum = max(maximum, active)
            try:
                if not any(m.type == "tool" for m in messages):
                    arrived += 1
                    if arrived == 2:
                        first_pair.set()
                    await asyncio.wait_for(first_pair.wait(), 5)
                return await original(model, messages, **options)
            finally:
                active -= 1
        monkeypatch.setattr(Model, "ainvoke", measured)
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            result = await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert maximum == 2
            assert [t.task_id for t in result["investigation_plan"].tasks] == ["one", "two", "three"]
            assert all(t.status == "COMPLETED" for t in result["investigation_plan"].tasks)
    asyncio.run(scenario())


def test_cancel_inflight_response_is_saved_without_starting_tool(database, monkeypatch):
    agent = Planner()
    agent.definitions = {"knowledge": agent.definitions["knowledge"]}
    retrieval(monkeypatch, agent)
    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        original = Model.ainvoke
        async def blocked(model, messages, **options):
            started.set()
            await release.wait()
            return await original(model, messages, **options)
        monkeypatch.setattr(Model, "ainvoke", blocked)
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            work = asyncio.create_task(runner.ainvoke(context=InvestigationInvocation(runtime=runtime)))
            await asyncio.wait_for(started.wait(), 10)
            async with sessions() as session:
                plan_id = await session.scalar(select(AcceptedPlanRow.plan_id))
            with pytest.raises(PermissionError):
                await decide(sessions, replace(runtime, actor_id="B"), plan_id, "knowledge", kind="CANCEL", reason="伪造停止")
            first, duplicate = await asyncio.gather(
                decide(sessions, runtime, plan_id, "knowledge", kind="CANCEL", reason="停止调查"),
                decide(sessions, runtime, plan_id, "knowledge", kind="CANCEL", reason="重复请求"))
            assert first == duplicate
            release.set()
            result = await work
            assert result["investigation_plan"].tasks[0].status == "CANCELLED"
            async with sessions() as session:
                kinds = list(await session.scalars(select(OperationRow.operation_type)))
                assert kinds.count("AGENT_MODEL") == 1
                from risk_platform.workflow.persistence.models import AttemptRow
                assert await session.scalar(select(func.count()).select_from(AttemptRow).join(OperationRow,
                    OperationRow.operation_key == AttemptRow.operation_key).where(
                        OperationRow.operation_type == "TOOL_EXECUTION")) == 0
                assert await session.scalar(select(func.count()).select_from(TaskControlRow)) == 1
            with pytest.raises(DBAPIError):
                async with sessions.begin() as session:
                    await session.execute(text("UPDATE investigation_task_controls SET actor_id='forged'"))
            requests = agent.tool_model.requests
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert agent.tool_model.requests == requests
    asyncio.run(scenario())


def test_two_waiters_release_slots_and_cancel_only_one_task(database, monkeypatch):
    from test_controlled_tools import install
    events, remote = [], {}
    install(monkeypatch, events, remote, "controlled")
    agent = Planner()
    agent.definitions = {name: definition(name, ("controlled",)) for name in ("one", "two")}
    agent.definitions["three"] = definition("three", ("knowledge_search",))
    retrieval(monkeypatch, agent)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            runtime = replace(runtime, tools=runtime.tools + (SimpleNamespace(name="controlled", validate_binding=lambda *_: None),))
            call = InvestigationInvocation(runtime=runtime)
            first = await runner.ainvoke(context=call)
            assert len(first["pending_actions"]) == 2 and not events
            async with sessions() as session:
                completed = list(await session.scalars(select(ResultRow).join(OperationRow,
                    OperationRow.operation_key == ResultRow.operation_key).where(OperationRow.task_id == "three",
                        OperationRow.operation_type == "AGENT_RESULT")))
                assert len(completed) == 1
                plan_id = await session.scalar(select(AcceptedPlanRow.plan_id))
            await decide(sessions, runtime, plan_id, "one", kind="CANCEL", reason="只停止第一项")
            pending = next(a for a in first["pending_actions"] if a["task_id"] == "two")
            await actions.decide(sessions, pending["action_id"], actor="A", authorize=runtime.authorize_resource,
                digest=pending["digest"], approved=True)
            second = await runner.ainvoke(context=call)
            assert len(second["pending_actions"]) == 1
            pending = second["pending_actions"][0]
            await actions.decide(sessions, pending["action_id"], actor="A", authorize=runtime.authorize_resource,
                digest=pending["digest"], approved=False)
            final = await runner.ainvoke(context=call)
            assert [t.status for t in final["investigation_plan"].tasks] == ["CANCELLED", "COMPLETED", "COMPLETED"]
            assert events.count("execute") == 1
    asyncio.run(scenario())


def test_explicit_continue_preserves_cancelled_result_and_agent_identity(database, monkeypatch):
    agent = Planner()
    agent.definitions = {"knowledge": agent.definitions["knowledge"]}
    retrieval(monkeypatch, agent)
    original_plan = agent.initial_plan
    def plan(source, **options):
        candidates = options["resumable_agents"]
        if not candidates:
            return original_plan(source, **options)
        item = next(i for i in candidates if "user_authorized_continuation" in i)
        assert item["user_authorized_continuation"] == "继续剩余调查"
        return InvestigationPlan(goal="继续", tasks=[InvestigationTask(objective="继续剩余调查", expected_result="完成",
            agent_name=item["agent_name"], agent_id=item["agent_id"], resume_from=item["result_id"],
            agent_definition=item["agent_definition"], agent_materials=tuple(item["agent_materials"]))])
    agent.initial_plan = plan
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            # 在第一个模型请求进行中登记取消，保留真实模型响应。
            original = Model.ainvoke
            async def stop(model, messages, **options):
                async with sessions() as session:
                    plan_id = await session.scalar(select(AcceptedPlanRow.plan_id))
                await decide(sessions, runtime, plan_id, "knowledge", kind="CANCEL", reason="暂时停止")
                return await original(model, messages, **options)
            monkeypatch.setattr(Model, "ainvoke", stop)
            old = await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            monkeypatch.setattr(Model, "ainvoke", original)
            task = old["investigation_plan"].tasks[0]
            grant = await decide(sessions, runtime, old["plan_id"], task.task_id, kind="CONTINUE", reason="继续剩余调查")
            from risk_platform.workflow.persistence.contracts import RoundRecord
            from risk_platform.workflow.persistence.models import RoundRow
            async with sessions() as session:
                new_runtime = replace(runtime, round=ledger._read(await session.get(RoundRow, grant.next_round_id), RoundRecord))
            new = await runner.ainvoke(context=InvestigationInvocation(runtime=new_runtime))
            assert new["investigation_plan"].tasks[0].agent_id == task.agent_id
            assert new["investigation_plan"].tasks[0].status == "COMPLETED"
            async with sessions() as session:
                original_result = await session.get(ResultRow, grant.result_id)
                assert ledger.read_artifact(original_result).task_result.status == "CANCELLED"
    asyncio.run(scenario())


def test_reauthorized_round_budget_excludes_previous_root_tasks(database, monkeypatch):
    from contextlib import asynccontextmanager
    from risk_platform.workflow import runner as runner_module
    from risk_platform.workflow.observation import ObservationDraft
    from risk_platform.workflow.persistence.models import RoundRow
    from risk_platform.workflow.persistence.contracts import RoundRecord
    original_claim = runner_module._claim
    @asynccontextmanager
    async def limited(*args, **kwargs):
        async with original_claim(*args, **kwargs) as invocation:
            yield replace(invocation, max_tasks=2)
    monkeypatch.setattr(runner_module, "_claim", limited)
    agent = Planner()
    retrieval(monkeypatch, agent)
    original_model, original_plan = Model.ainvoke, agent.initial_plan
    observations = []
    def plan(source, **options):
        pending = [item for item in options["resumable_agents"] if "user_authorized_continuation" in item]
        if not pending:
            candidate = original_plan(source, **options)
            return candidate.model_copy(update={"tasks": candidate.tasks[:1]}) if len(observations) >= 2 else candidate
        item = pending[0]
        return InvestigationPlan(goal="继续", tasks=[InvestigationTask(objective="继续调查", expected_result="结果",
            agent_name=item["agent_name"], agent_id=item["agent_id"], resume_from=item["result_id"],
            agent_definition=item["agent_definition"], agent_materials=tuple(item["agent_materials"]))])
    def observe(*args, **options):
        observations.append(True)
        more = len(observations) == 2
        return ObservationDraft(findings=(), unresolved_questions=("继续查询",) if more else (),
            action="CONTINUE" if more else "STOP", stop_reason=None if more else "结束")
    agent.initial_plan, agent.observe_round = plan, observe
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            async def stop(model, messages, **options):
                import json
                if json.loads(messages[-1].content)["task"] == "调查 knowledge":
                    async with sessions() as session:
                        plan_id = await session.scalar(select(AcceptedPlanRow.plan_id))
                    await decide(sessions, runtime, plan_id, "knowledge", kind="CANCEL", reason="停止")
                return await original_model(model, messages, **options)
            monkeypatch.setattr(Model, "ainvoke", stop)
            old = await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            monkeypatch.setattr(Model, "ainvoke", original_model)
            grant = await decide(sessions, runtime, old["plan_id"], "knowledge", kind="CONTINUE", reason="继续")
            async with sessions() as session:
                runtime = replace(runtime, round=ledger._read(await session.get(RoundRow, grant.next_round_id), RoundRecord))
            result = await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert len(observations) == 3
            assert result["root_run_id"] != result["run_id"]
            async with sessions() as session:
                assert await session.scalar(select(func.count()).select_from(RoundRow)) == 3
    asyncio.run(scenario())


def test_approved_writes_are_serial_within_case(database, monkeypatch):
    from test_controlled_tools import install
    events, remote = [], {}
    registered = install(monkeypatch, events, remote, "controlled")
    agent = Planner()
    agent.definitions = {name: definition(name, ("controlled",)) for name in ("one", "two")}
    async def scenario():
        active = maximum = 0
        original = registered.tool.coroutine
        async def measured(config: RunnableConfig, **arguments):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            try:
                await asyncio.sleep(.05)
                return await original(config=config, **arguments)
            finally:
                active -= 1
        registered.tool.coroutine = measured
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            runtime = replace(runtime, tools=(SimpleNamespace(name="controlled", validate_binding=lambda *_: None),))
            call = InvestigationInvocation(runtime=runtime)
            first = await runner.ainvoke(context=call)
            for pending in first["pending_actions"]:
                await actions.decide(sessions, pending["action_id"], actor="A", authorize=runtime.authorize_resource,
                    digest=pending["digest"], approved=True)
            second = await runner.ainvoke(context=call)
            assert maximum == 1 and events.count("execute") == 2
            for pending in second["pending_actions"]:
                await actions.decide(sessions, pending["action_id"], actor="A", authorize=runtime.authorize_resource,
                    digest=pending["digest"], approved=False)
            await runner.ainvoke(context=call)
            assert events.count("execute") == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("verification", ["APPLIED", "NOT_APPLIED", "UNKNOWN"])
def test_cancel_after_external_effect_verifies_instead_of_repeating(database, monkeypatch, verification):
    from test_controlled_tools import install
    from workflow_runner_support import ProcessLost
    events, remote = [], {"crash": True}
    install(monkeypatch, events, remote, "controlled")
    agent = Planner()
    agent.definitions = {"one": definition("one", ("controlled",))}
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            runtime = replace(runtime, tools=(SimpleNamespace(name="controlled", validate_binding=lambda *_: None),))
            call = InvestigationInvocation(runtime=runtime)
            first = await runner.ainvoke(context=call)
            pending = first["pending_actions"][0]
            await actions.decide(sessions, pending["action_id"], actor="A", authorize=runtime.authorize_resource,
                digest=pending["digest"], approved=True)
            with pytest.raises(ProcessLost):
                await runner.ainvoke(context=call)
            if verification == "NOT_APPLIED":
                remote.pop(pending["action_id"])
            elif verification == "UNKNOWN":
                remote["unknown"] = True
            await decide(sessions, runtime, pending["plan_id"], "one", kind="CANCEL", reason="停止后续操作")
            final = await runner.ainvoke(context=call)
            if verification == "UNKNOWN":
                assert final["status"] == "WAITING_VERIFICATION"
                checks = events.count("verify")
                await runner.ainvoke(context=call)
                assert events.count("verify") == checks
                await actions.resolve(sessions, pending["action_id"], actor="A", authorize=runtime.authorize_resource,
                    resolution=actions.ManualResolution(digest=pending["digest"], outcome="NOT_APPLIED",
                        reason="已核实未生效", evidence="外部系统核查记录"))
                final = await runner.ainvoke(context=call)
            assert final["investigation_plan"].tasks[0].status == "CANCELLED"
            assert events.count("execute") == 1 and events.count("verify") == (2 if verification == "UNKNOWN" else 1)
            assert len(final["task_execution_results"]) == 1
    asyncio.run(scenario())


def test_chat_continuation_has_own_job_and_report(database, monkeypatch):
    from test_delegation_postgres import Parent, accept
    from test_entry_actions_postgres import proposal
    from test_entrypoints_postgres import service
    from delegation_helpers import process
    from risk_platform.conversations.delegation import DelegationRow, DelegationReportRow
    agent = Planner()
    agent.definitions = {"knowledge": agent.definitions["knowledge"]}
    retrieval(monkeypatch, agent)
    original_plan = agent.initial_plan
    def plan(source, **options):
        candidates = options["resumable_agents"]
        if not candidates:
            return original_plan(source, **options)
        item = next(i for i in candidates if "user_authorized_continuation" in i)
        return InvestigationPlan(goal=item["user_authorized_continuation"], tasks=[InvestigationTask(
            objective=item["user_authorized_continuation"], expected_result="完成", agent_name=item["agent_name"],
            agent_id=item["agent_id"], resume_from=item["result_id"], agent_definition=item["agent_definition"],
            agent_materials=tuple(item["agent_materials"]))])
    agent.initial_plan = plan
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            app = service(sessions, runner, Parent(proposal()))
            accepted, identity = await accept(app)
            original = Model.ainvoke
            async def stop(model, messages, **options):
                runtime = await app._runtime("A", accepted.investigation_id, execute=True)
                async with sessions() as session:
                    plan_id = await session.scalar(select(AcceptedPlanRow.plan_id))
                await decide(sessions, runtime, plan_id, "knowledge", kind="CANCEL", reason="暂时停止")
                return await original(model, messages, **options)
            monkeypatch.setattr(Model, "ainvoke", stop)
            await process(app, identity)
            monkeypatch.setattr(Model, "ainvoke", original)
            await process(app, identity)
            before = await app.investigation_report("A", accepted.conversation_id, accepted.investigation_id)
            tasks = await app.investigation_tasks(accepted.investigation_id, actor="A")
            assert tasks[0]["status"] == "CANCELLED"
            view = await app.control_task(accepted.investigation_id, tasks[0]["plan_id"], "knowledge",
                actor="A", kind="CONTINUE", reason="继续调查剩余问题")
            next_id = view["execution"]["delegation_id"]
            assert next_id != identity
            await process(app, next_id)
            await process(app, next_id)
            after = await app.investigation_report("A", accepted.conversation_id, accepted.investigation_id)
            assert after["report_id"] != before["report_id"] and after["question"] == "继续调查剩余问题"
            async with sessions() as session:
                assert (await session.get(DelegationRow, identity)).phase == "DONE"
                assert (await session.get(DelegationRow, next_id)).phase == "DONE"
                assert await session.scalar(select(func.count()).select_from(DelegationReportRow)) == 2
            app.authorize_resource = lambda actor, action, resource: action == "investigation:read"
            assert [item["status"] for item in await app.investigation_tasks(accepted.investigation_id, actor="A")] == [
                "CANCELLED", "COMPLETED"]
    asyncio.run(scenario())

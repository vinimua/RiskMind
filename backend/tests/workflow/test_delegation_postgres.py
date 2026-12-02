"""真实 PostgreSQL 与原 Runner：委派、回报、隔离、领取和取消。"""
from agent_test_support import knowledge_definition
import asyncio
from datetime import timedelta
import pytest
from sqlalchemy import select, text, func
from postgres_support import database, pytestmark
from workflow_runner_support import resources, retrieval
from test_entrypoints_postgres import Planner, service
from test_entry_actions_postgres import Decider, proposal, confirmation
from risk_platform.conversations.contracts import ChatRequest, ChatDraft
from risk_platform.conversations.delegation import (
    DelegationRow, DelegationReportRow, claim, owned, due,
)
from delegation_helpers import process
from risk_platform.conversations.repository import history_turns
from risk_platform.workflow.run_guard import RecoveryFencedError
from risk_platform.workflow.persistence.models import ResultRow


class Parent(Decider):
    reports = 0
    failures = 0
    async def explain_delegation(self, material):
        self.reports += 1
        assert material.investigation_id and material.question
        if self.failures:
            self.failures -= 1
            raise RuntimeError("临时模型错误")
        return "已完成原请求的解释，案件仍为 OPEN。"


async def accept(app, request_id="request", conversation_id=None):
    view = await app.prepare_entry(ChatRequest(request_id=request_id, message="调查 M",
        conversation_id=conversation_id), actor="A")
    result = await app.confirm_chat(view.turn_id, confirmation(view), actor="A")
    async with app.sessions() as session:
        identity = await session.scalar(select(DelegationRow.delegation_id).where(DelegationRow.turn_id == view.turn_id))
    return result, identity


def test_accept_background_report_followup_and_current_authorization(database, monkeypatch):
    agent = Planner()
    retrieval(monkeypatch, agent)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            parent = Parent(proposal())
            app = service(sessions, runner, parent)
            accepted, identity = await accept(app)
            assert accepted.status == "SUCCEEDED" and not agent.events
            assert "后台" in accepted.result.answer
            # 原轮次已经结束，可以在调查尚未开始时继续聊天。
            parent.result = ChatDraft(answer="继续聊天")
            next_turn = await app.chat(ChatRequest(request_id="next", message="你好",
                conversation_id=accepted.conversation_id), actor="A")
            assert next_turn.status == "ANSWERED"
            assert await app.execute_entry(accepted.turn_id, actor="A") == accepted
            await asyncio.gather(process(app, identity), process(app, identity))
            assert agent.events.count("initial-plan") == 1
            events = list(agent.events)
            await process(app, identity)
            await process(app, identity)
            assert parent.reports == 1 and agent.events == events
            reports = await app.delegations(accepted.conversation_id, actor="A")
            assert reports[0]["message"]["role"] == "assistant" and reports[0]["status"] == "DONE"
            assert reports[0]["message"]["sources"]
            # 显式案件追问可使用回报，但其回答不能流入普通摘要。
            followup = await app.chat(ChatRequest(request_id="followup", message="具体说明",
                investigation_id=accepted.investigation_id, conversation_id=accepted.conversation_id), actor="A")
            assert parent.calls[-1][1]["investigation_report"]["answer"] == reports[0]["message"]["answer"]
            async with sessions() as session:
                history = await history_turns(session, accepted.conversation_id, "A")
                assert all(t["turn_id"] != followup.turn_id for t in history["turns"])
                assert len(list(await session.scalars(select(DelegationReportRow)))) == 1
            app.authorize_resource = lambda *_:False
            with pytest.raises(PermissionError):
                await app.delegations(accepted.conversation_id, actor="A")
    asyncio.run(scenario())


def test_lease_expiry_fences_old_worker_and_limits_global_concurrency(database):
    async def scenario():
        async with resources(database, Planner(), setup=True) as (sessions, _, runner):
            app = service(sessions, runner, Parent(proposal()))
            accepted, first = await accept(app)
            _, second = await accept(app, "second", accepted.conversation_id)
            old, _ = await claim(sessions, first, concurrency=1, lease_seconds=60)
            assert await claim(sessions, second, concurrency=1, lease_seconds=60) is None
            async with sessions.begin() as session:
                await session.execute(text("UPDATE chat_delegations SET lease_until=now()-interval '1 second' WHERE delegation_id=:id"), {"id":first})
            assert first in await due(sessions)
            new, _ = await claim(sessions, first, concurrency=1, lease_seconds=60)
            assert new == old + 1
            with pytest.raises(RecoveryFencedError):
                async with sessions.begin() as session:
                    await owned(session, first, old)
    asyncio.run(scenario())


def test_cancel_preserves_committed_tool_and_stops_next_task(database, monkeypatch):
    agent = Planner()
    retrieval(monkeypatch, agent)
    async def scenario():
        async with resources(database, agent, setup=True, task_concurrency=1) as (sessions, _, runner):
            app = service(sessions, runner, Parent(proposal()))
            accepted, identity = await accept(app)
            # 在首个真实工具提交后提出取消，后续阶段不得执行。
            import risk_platform.workflow.phase_execution as phase
            commit = phase.ledger.commit_result
            async def cancel_after_commit(session, *args, **kwargs):
                result = await commit(session, *args, **kwargs)
                artifact = phase.ledger.read_artifact(result)
                if artifact.execution is not None:
                    async with sessions.begin() as other:
                        row = await other.get(DelegationRow, identity, with_for_update=True)
                        row.cancel_requested = True
                return result
            monkeypatch.setattr(phase.ledger, "commit_result", cancel_after_commit)
            await process(app, identity)
            async with sessions() as session:
                row = await session.get(DelegationRow, identity)
                assert row.phase == "REPORT" and '"CANCELLED"' in row.material
                results = list(await session.scalars(select(ResultRow)))
                assert sum(phase.ledger.read_artifact(r).execution is not None for r in results) == 1
            assert agent.events.count("search:task") == 1
            await process(app, identity)
    asyncio.run(scenario())


def test_process_loss_after_runner_commit_reuses_original_checkpoint(database, monkeypatch):
    class ProcessLost(BaseException):
        pass
    agent = Planner()
    retrieval(monkeypatch, agent)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            app = service(sessions, runner, Parent(proposal()))
            accepted, identity = await accept(app)
            material = app.delegation_material
            async def lost(*args):
                raise ProcessLost()
            monkeypatch.setattr(app, "delegation_material", lost)
            with pytest.raises(ProcessLost):
                await process(app, identity)
            before = list(agent.events)
            monkeypatch.setattr(app, "delegation_material", material)
            async with sessions.begin() as session:
                await session.execute(text("UPDATE chat_delegations SET lease_until=now()-interval '1 second' WHERE delegation_id=:id"), {"id":identity})
            # 调查已经正式完成，此时取消也不能把完成结果改成 CANCELLED。
            await app.update_delegation(identity, actor="A", operation="cancel")
            await process(app, identity)
            assert agent.events == before
            async with sessions() as session:
                row = await session.get(DelegationRow, identity)
                assert row.phase == "REPORT" and '"COMPLETED"' in row.material
            await process(app, identity)
    asyncio.run(scenario())


@pytest.mark.parametrize("approve_before_pause", [False, True])
def test_approval_confirmation_wakes_delegation_without_executing_in_http(database, monkeypatch, approve_before_pause):
    from types import SimpleNamespace
    from test_controlled_tools import install, Agent
    from risk_platform.workflow.contracts import InvestigationPlan, InvestigationTask
    from risk_platform.execution.actions import ActionDecision
    from risk_platform.workflow.persistence.models import ControlledActionRow
    events, remote = [], {}
    install(monkeypatch, events, remote, "test_send")
    class PlannerWithApproval(Agent):
        skill_directory = Planner.skill_directory
        def __init__(self, name, events):
            super().__init__(name, events)
            from agent_test_support import SingleToolModel
            from risk_platform.agents.subagents import AgentDefinition
            from test_controlled_tools import Args
            self.definitions = {"writer": AgentDefinition(name="writer", description="受控测试操作",
                tools=(name,), model="inherit", max_model_calls=4, max_tool_calls=3,
                max_tokens=20000, timeout_seconds=60, system_prompt="仅执行已授权测试操作")}
            self.tool_model = SingleToolModel(name, Args(target="test"), events)
        def initial_plan(self, source, **kwargs):
            return InvestigationPlan(goal="测试受控动作", tasks=[InvestigationTask(task_id="T",
                objective="测试",expected_result="测试回执",agent_name="writer", agent_definition=self.definitions["writer"])])
    async def scenario():
        async with resources(database, PlannerWithApproval("test_send",events), setup=True) as (sessions, _, runner):
            app = service(sessions, runner, Parent(proposal()))
            app.tools_for = lambda *_:(SimpleNamespace(name="test_send",validate_binding=lambda *_:None),)
            accepted, identity = await accept(app)
            if approve_before_pause:
                original = app._run_case
                async def approve_in_gap(*args, **kwargs):
                    result = await original(*args, **kwargs)
                    if result.get("status") == "WAITING_APPROVAL":
                        action = result["pending_actions"][0]
                        await app.confirm_action(action["action_id"], ActionDecision(digest=action["digest"],approved=True),actor="A")
                    return result
                app._run_case = approve_in_gap
            await process(app, identity)
            async with sessions() as session:
                row = await session.get(DelegationRow, identity)
                assert row.phase == ("RUN" if approve_before_pause else "WAITING_APPROVAL") and not row.lease_until
                action = await session.scalar(select(ControlledActionRow))
                action_id, digest = action.action_id, action.input_digest
            response = await app.confirm_action(action_id, ActionDecision(digest=digest,approved=True), actor="A")
            assert response["status"] == "RUN" and "execute" not in events
            await process(app, identity)
            await process(app, identity)
            assert events.count("execute") == 1
            assert (await app.delegations(accepted.conversation_id,actor="A"))[0]["status"] == "DONE"
    asyncio.run(scenario())


@pytest.mark.parametrize("error,expected", [(ConnectionError,"RUN"),(ValueError,"FAILED"),(PermissionError,"FAILED")])
def test_startup_failure_is_bounded_and_duplicate_delivery_opens_no_resources(database, error, expected):
    from contextlib import asynccontextmanager
    from risk_platform.conversations.delegation import process as process_work
    async def scenario():
        async with resources(database, Planner(), setup=True) as (sessions, _, runner):
            app = service(sessions,runner,Parent(proposal()))
            accepted, identity = await accept(app)
            calls = []
            @asynccontextmanager
            async def broken(phase):
                calls.append(phase)
                raise error("测试初始化失败")
                yield
            await process_work(sessions, identity, services_for=broken)
            async with sessions() as session:
                row = await session.get(DelegationRow,identity)
                assert row.phase == expected and row.run_attempts == 1
                if expected == "RUN":
                    now = await session.scalar(select(func.clock_timestamp()))
                    assert 25 < (row.available_at-now).total_seconds() <= 30
            # 未到重试时间或已失败时，重复投递不能再次初始化资源。
            await process_work(sessions,identity,services_for=broken)
            assert len(calls) == 1
            if expected == "RUN":
                for _ in range(2):
                    async with sessions.begin() as session:
                        row = await session.get(DelegationRow,identity,with_for_update=True)
                        row.available_at = func.now()
                    await process_work(sessions,identity,services_for=broken)
                async with sessions() as session:
                    row = await session.get(DelegationRow,identity)
                    assert row.phase == "FAILED" and row.run_attempts == 3
                await app.resume_investigation(accepted.investigation_id,actor="A")
                async with sessions() as session:
                    row = await session.get(DelegationRow,identity)
                    assert row.phase == "RUN" and row.run_attempts == 0
    asyncio.run(scenario())


def test_remote_authorization_does_not_block_heartbeat_or_claim_transaction(database, monkeypatch):
    agent = Planner()
    retrieval(monkeypatch,agent)
    async def scenario():
        async with resources(database,agent,setup=True) as (sessions,_,runner):
            app = service(sessions,runner,Parent(proposal()))
            _, identity = await accept(app)
            await process(app,identity)
            entered, release = asyncio.Event(), asyncio.Event()
            count = 0
            async def remote(*args):
                nonlocal count
                count += 1
                if count == 2:
                    entered.set()
                    await release.wait()
            app.authorize_delegation_remote = remote
            task = asyncio.create_task(process(app,identity,lease_seconds=6))
            await asyncio.wait_for(entered.wait(),10)
            try:
                await asyncio.sleep(6.2)
                assert await asyncio.wait_for(claim(sessions,identity,concurrency=4,lease_seconds=6),1) is None
            finally:
                release.set()
                await task
    asyncio.run(scenario())


def test_uncommitted_planning_is_not_retried_as_an_ordinary_connection_failure(database, monkeypatch):
    class ProcessLost(BaseException):
        pass
    agent = Planner()
    original = agent.initial_plan
    def lost(*args, **kwargs):
        raise ProcessLost()
    agent.initial_plan = lost
    async def scenario():
        async with resources(database,agent,setup=True) as (sessions,_,runner):
            app = service(sessions,runner,Parent(proposal()))
            _, identity = await accept(app)
            with pytest.raises(ProcessLost):
                await process(app,identity)
            agent.initial_plan = original
            async with sessions.begin() as session:
                await session.execute(text("UPDATE chat_delegations SET lease_until=now()-interval '1 second' WHERE delegation_id=:id"),{"id":identity})
            await process(app,identity)
            async with sessions() as session:
                row = await session.get(DelegationRow,identity)
                assert row.phase == "WAITING_VERIFICATION" and row.error == "RecoveryBlockedError"
                assert not agent.events  # 没有因为队列重新投递而再次调用规划模型。
    asyncio.run(scenario())


def test_heartbeat_keeps_lease_during_slow_explanation(database, monkeypatch):
    agent = Planner()
    retrieval(monkeypatch, agent)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            parent = Parent(proposal())
            app = service(sessions, runner, parent)
            _, identity = await accept(app)
            await process(app, identity)
            started, release = asyncio.Event(), asyncio.Event()
            async def slow(material):
                started.set()
                await release.wait()
                return "慢速解释已完成"
            parent.explain_delegation = slow
            task = asyncio.create_task(process(app,identity,lease_seconds=3))
            await started.wait()
            try:
                await asyncio.sleep(3.2)
                assert await claim(sessions,identity,concurrency=4,lease_seconds=3) is None
            finally:
                release.set()
                await task
    asyncio.run(scenario())


def test_report_retry_does_not_repeat_investigation_and_exhausts(database, monkeypatch):
    agent = Planner()
    retrieval(monkeypatch, agent)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            parent = Parent(proposal())
            parent.failures = 3
            app = service(sessions, runner, parent)
            accepted, identity = await accept(app)
            await process(app, identity)
            before = list(agent.events)
            for _ in range(3):
                async with sessions.begin() as session:
                    row = await session.get(DelegationRow, identity, with_for_update=True)
                    row.available_at = func.now()
                await process(app, identity)
            async with sessions() as session:
                row = await session.get(DelegationRow, identity)
                assert row.phase == "REPORT_FAILED" and parent.reports == 3
            assert agent.events == before
            await app.update_delegation(identity, actor="A", operation="retry-report")
            await process(app, identity)
            assert (await app.delegations(accepted.conversation_id, actor="A"))[0]["status"] == "DONE"
            assert agent.events == before
    asyncio.run(scenario())

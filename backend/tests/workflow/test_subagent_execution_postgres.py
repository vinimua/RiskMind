"""两个执行者共用真实阶段账本与检查点；模型和外部数据源使用替身。"""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
import pytest
from pathlib import Path
from langchain_core.messages import AIMessage
from sqlalchemy import select
from postgres_support import database, pytestmark
from workflow_runner_support import resources, retrieval
from risk_platform.agents.subagents import AgentDefinition
from risk_platform.agents.skills import SkillDirectory
from risk_platform.workflow.contracts import InvestigationTask, InvestigationPlan, InitialPlanningInput
from risk_platform.workflow.persistence import repository as ledger
from risk_platform.workflow.persistence.contracts import InvestigationRecord, RoundRecord
from risk_platform.workflow.persistence.models import OperationRow, ResultRow
from risk_platform.workflow.access import load_runtime_context
from risk_platform.workflow.runtime import InvestigationAction
from risk_platform.workflow.invocation import InvestigationInvocation
from risk_platform.workflow.knowledge_tool import KnowledgeSearchTool
from risk_platform.execution.contracts import KnowledgeExecutionContext
from risk_platform.execution.metrics import MetricsTool, MetricDefinitionsTool, DefinitionPage, MetricPage
from risk_platform.workflow.observation import ObservationDraft


def definition(name, tools, max_model_calls=5):
    return AgentDefinition(name=name, description="调查任务", tools=tools, model="inherit",
        max_model_calls=max_model_calls, max_tool_calls=5, max_tokens=20000,
        timeout_seconds=60, system_prompt="只调查指定问题，返回有来源的结果")


class Model:
    def __init__(self):
        self.requests = 0

    def bind(self, **options):
        return self

    def bind_tools(self, tools, **options):
        return self

    async def ainvoke(self, messages, **options):
        self.requests += 1
        # 按本任务的实际输入选择测试响应，不在共享替身上保存某个任务的工具名单。
        names = next(set(json.loads(m.content)["tool_limits"]) for m in reversed(messages)
            if m.type == "human" and "tool_limits" in json.loads(m.content))
        count = sum(m.type == "tool" for m in messages)
        usage = {"input_tokens":100,"output_tokens":50,"total_tokens":150}
        if count >= 2:
            return AIMessage(content="", tool_calls=[dict(id="submit", name="submit_task_result", args=dict(status="COMPLETED", findings=[], unresolved_questions=[], stop_reason="已完成"))], response_metadata={"finish_reason":"tool_calls"}, usage_metadata=usage)
        if "knowledge_search" in names:
            name, args = "knowledge_search", {"query":"query-"+str(count),"top_k":1}
        elif len(names) == 1:
            name, args = next(iter(names)), {"target": "test-"+str(count)}
        elif count == 0:
            name, args = "list_metric_definitions", {"model_id":"M"}
        else:
            name, args = "query_model_metrics", dict(model_id="M", metric="PSI", definition_version="v1",
                start_date="2026-11-01", end_date="2026-11-02", group_by="all")
        return AIMessage(content="", tool_calls=[dict(id=f"call-{count}",name=name,args=args)],
            response_metadata={"finish_reason":"tool_calls"},usage_metadata=usage)


class Planner:
    model = "test-model"
    skill_directory = SkillDirectory(Path(__file__).parents[2] / "src/risk_platform/agents/skill_library")

    def __init__(self, max_model_calls=5):
        self.events = []
        self.tool_model = Model()
        self.definitions = {d.name:d for d in (definition("knowledge", ("knowledge_search",), max_model_calls),
            definition("metrics", ("list_metric_definitions","query_model_metrics"), max_model_calls))}

    def initial_plan(self, source, **options):
        self.events.append("plan")
        return InvestigationPlan(goal="调查",tasks=[InvestigationTask(task_id=name,objective="调查 "+name,
            expected_result="明确缺口",agent_name=name,agent_definition=d) for name,d in self.definitions.items()])

    async def observe_round(self, *args, **options):
        assert options["agent_results"]
        return ObservationDraft(findings=(),unresolved_questions=(),action="STOP",stop_reason="本轮结束")


class Metrics:
    def __init__(self):
        self.queries = 0
        self.definition_reads = 0

    async def call(self, name, request):
        if name == "list_metric_definitions":
            self.definition_reads += 1
            return DefinitionPage(model_id="M",data_kind="TEST",items=[dict(model_id="M",metric="PSI",version="v1",
                description="测试口径",groups=["all"],windows=[["2026-11-01","2026-11-02"]])])
        self.queries += 1
        return MetricPage(request=request,data_kind="TEST",status="AVAILABLE",result_set_version="s1",
            items=[dict(reference_id="psi",model_version="v1",group="all",value=0.2,sample_count=100,
                computed_at="2026-11-03T00:00:00Z")])


async def seed(sessions):
    source = InitialPlanningInput(user_query={"query":"调查","model_id":"M"},
        available_capabilities=["KNOWLEDGE_RETRIEVAL","FACT_RETRIEVAL"])
    async with sessions.begin() as session:
        await ledger.register_investigation(session,InvestigationRecord(investigation_id="I",created_by="A",planning_input=source))
        await ledger.register_round(session,RoundRecord(investigation_id="I",round_id="R",round_number=1))
    client = Metrics()
    async with sessions() as session:
        runtime = await load_runtime_context(session,investigation_id="I",round_id="R",actor_id="A",
            tools=(KnowledgeSearchTool(KnowledgeExecutionContext(actor_id="A",index_profile="parent-child-v1",scope={"model_id":"M"}),
                lambda *_:True,session_factory=sessions),MetricsTool("A","M",client),MetricDefinitionsTool("A","M",client)),
            authorize_resource=lambda *_:True,action=InvestigationAction.CONTINUE,timeout_seconds=30)
    return runtime,client


def test_two_agents_multiple_tools_and_replay(database, monkeypatch):
    agent = Planner()
    retrieval(monkeypatch,agent)
    async def scenario():
        async with resources(database,agent,setup=True) as (sessions,_,runner):
            runtime,metrics = await seed(sessions)
            first = await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            requests = agent.tool_model.requests
            assert metrics.queries == 1 and requests == 6
            # 一次显式读取口径，一次 Runner 返回前重验；模型循环不额外读目录。
            assert metrics.definition_reads == 2
            second = await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert agent.tool_model.requests == requests and metrics.queries == 1
            async with sessions() as session:
                operations = list(await session.scalars(select(OperationRow)))
                assert sum(o.operation_type == "TOOL_EXECUTION" for o in operations) == 4
                assert sum(o.operation_type == "AGENT_RESULT" for o in operations) == 2
            assert first["run_id"] == second["run_id"]
    asyncio.run(scenario())


def test_task_result_commit_interruption_rolls_back_without_uncertain_attempt(database, monkeypatch):
    from workflow_runner_support import ProcessLost
    from risk_platform.workflow.persistence.models import AttemptRow
    original = ledger.commit_result
    interrupted = False
    failed_task = None
    agent = Planner()
    retrieval(monkeypatch, agent)

    async def commit(session, attempt_id, result_id, artifact):
        nonlocal interrupted, failed_task
        if artifact.task_result is not None and not interrupted:
            interrupted = True
            failed_task = artifact.task_result.task_id
            raise ProcessLost()
        return await original(session, attempt_id, result_id, artifact)

    monkeypatch.setattr(ledger, "commit_result", commit)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            with pytest.raises(ProcessLost):
                await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            async with sessions() as session:
                assert all(a.status == "COMMITTED" for a in await session.scalars(select(AttemptRow)))
                assert not list(await session.scalars(select(OperationRow).where(
                    OperationRow.operation_type == "AGENT_RESULT", OperationRow.task_id == failed_task)))
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert agent.tool_model.requests == 6 and metrics.queries == 1
    asyncio.run(scenario())


def test_interruption_after_committed_tool_does_not_repeat_it(database, monkeypatch):
    from risk_platform.workflow import phase_execution
    from workflow_runner_support import ProcessLost
    agent = Planner()
    retrieval(monkeypatch, agent)
    original = phase_execution.tool_phase
    interrupted = False

    async def stop_after_commit(*args, **kwargs):
        nonlocal interrupted
        result = await original(*args, **kwargs)
        if not interrupted:
            interrupted = True
            raise ProcessLost()
        return result

    monkeypatch.setattr(phase_execution, "tool_phase", stop_after_commit)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            with pytest.raises(ProcessLost):
                await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert 1 <= agent.tool_model.requests <= 2
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert agent.tool_model.requests == 6 and metrics.queries == 1
            async with sessions() as session:
                executed = list(await session.scalars(select(OperationRow).where(OperationRow.operation_type == "TOOL_EXECUTION")))
                assert len(executed) == 4
    asyncio.run(scenario())


@pytest.mark.parametrize("approved", [True, False])
def test_two_approvals_in_one_task_replay_same_steps(database, monkeypatch, approved):
    from test_controlled_tools import install
    from risk_platform.execution import actions
    events, remote = [], {}
    install(monkeypatch, events, remote, "controlled")
    agent = Planner()
    agent.definitions = {"controlled": definition("controlled", ("controlled",))}

    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            runtime = replace(runtime, tools=(SimpleNamespace(name="controlled", validate_binding=lambda *_: None),))
            call = InvestigationInvocation(runtime=runtime)
            first = await runner.ainvoke(context=call)
            assert first["status"] == "WAITING_APPROVAL"
            pending = first["pending_actions"][0]
            await actions.decide(sessions, pending["action_id"], actor="A", authorize=runtime.authorize_resource,
                digest=pending["digest"], approved=approved)
            second = await runner.ainvoke(context=call)
            if approved:
                assert second["status"] == "WAITING_APPROVAL"
                assert second["pending_actions"][0]["action_id"] != pending["action_id"]
                pending = second["pending_actions"][0]
                await actions.decide(sessions, pending["action_id"], actor="A", authorize=runtime.authorize_resource,
                    digest=pending["digest"], approved=True)
                await runner.ainvoke(context=call)
            assert events.count("execute") == (2 if approved else 0)
            before = list(events)
            await runner.ainvoke(context=call)
            assert events == before
    asyncio.run(scenario())


def test_model_budget_preserves_partial_tool_facts(database, monkeypatch):
    agent = Planner(max_model_calls=1)
    retrieval(monkeypatch,agent)
    async def scenario():
        async with resources(database,agent,setup=True) as (sessions,_,runner):
            runtime,metrics = await seed(sessions)
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            async with sessions() as session:
                outcomes = [ledger.read_artifact(r).task_result for r in await session.scalars(select(ResultRow))]
                outcomes = [r for r in outcomes if r is not None]
                assert len(outcomes) == 2 and all(r.status == "PARTIAL" and len(r.execution_refs) == 1 for r in outcomes)
            assert metrics.queries == 0
    asyncio.run(scenario())


def test_next_round_counts_tasks_instead_of_tool_calls(database, monkeypatch):
    agent = Planner()
    retrieval(monkeypatch, agent)
    history = []
    initial = agent.initial_plan

    def plan(source, **options):
        history.append(options.get("previous_tasks", ()))
        return initial(source, **options)

    def observe(*args, **options):
        more = len(history) == 1
        return ObservationDraft(findings=(), unresolved_questions=("继续调查",) if more else (),
            action="CONTINUE" if more else "STOP", stop_reason=None if more else "完成")

    agent.initial_plan, agent.observe_round = plan, observe
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert len(history) == 2 and len(history[1]) == 2
            assert all(len(t["execution_refs"]) == 2 for t in history[1])
            assert metrics.queries == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("name,args", [
    ("query_model_metrics", {"model_id":"M"}),
    ("not_registered", {}),
    ("read_skill", {"name": "performance-investigation"}),
    ("knowledge_search", {"query":"查询", "top_k":1, "actor_id":"other"}),
    ("parallel", {"query":"查询", "top_k":1}),
    ("invalid_json", {}),
    ("truncated", {"query":"查询", "top_k":1}),
])
def test_executor_cannot_escape_tools_or_parameter_contract(database, monkeypatch, name, args):
    agent = Planner()
    agent.definitions = {"knowledge": agent.definitions["knowledge"]}
    retrieval(monkeypatch, agent)

    requests = []
    async def invalid(*_args, **_options):
        requests.append(1)
        if name == "invalid_json":
            return AIMessage(content="",invalid_tool_calls=[dict(id="bad",name="knowledge_search",args="{",error="bad JSON")],
                response_metadata={"finish_reason":"tool_calls"})
        calls = [dict(id="bad", name="knowledge_search" if name in {"parallel", "truncated"} else name, args=args)]
        if name == "parallel":
            # 允许并行只读，重复调用 ID 仍须在执行前拒绝。
            calls.append(dict(id="bad", name="knowledge_search", args=args))
        return AIMessage(content="", tool_calls=calls,
            response_metadata={"finish_reason":"length" if name == "truncated" else "tool_calls"})

    agent.tool_model.ainvoke = invalid
    async def scenario():
        from risk_platform.workflow.persistence.models import AttemptRow
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, metrics = await seed(sessions)
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            async with sessions() as session:
                assert not list(await session.scalars(select(OperationRow).where(OperationRow.operation_type == "TOOL_EXECUTION")))
                assert not list(await session.scalars(select(AttemptRow).where(AttemptRow.status.in_(("STARTED", "UNCERTAIN")))))
                row = await session.scalar(select(ResultRow).join(OperationRow, ResultRow.operation_key == OperationRow.operation_key).where(
                    OperationRow.operation_type == "AGENT_RESULT"))
                outcome = ledger.read_artifact(row).task_result
                assert outcome.status == "FAILED"
                assert outcome.stop_reason == ("INVALID_TOOL_ARGUMENTS" if name == "knowledge_search" else "INVALID_MODEL_TOOL_CALL")
            assert metrics.queries == 0 and len(requests) == 1
    asyncio.run(scenario())


def test_current_ledger_is_immutable_and_read_permissions_are_rechecked(database, monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    agent = Planner()
    retrieval(monkeypatch, agent)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            requests = agent.tool_model.requests
            async with sessions() as session:
                row = await session.scalar(select(OperationRow).where(OperationRow.operation_type == "TOOL_EXECUTION"))
                key = row.operation_key
            for update in ("step_id='forged'", "payload='{}'"):
                with pytest.raises(DBAPIError):
                    async with sessions.begin() as session:
                        await session.execute(text("UPDATE investigation_operations SET "+update+" WHERE operation_key=:key"), {"key":key})
            denied = replace(runtime, authorize_resource=lambda *_: False)
            with pytest.raises(PermissionError):
                await runner.ainvoke(context=InvestigationInvocation(runtime=denied))
            assert agent.tool_model.requests == requests
    asyncio.run(scenario())


@pytest.mark.parametrize("content,finish,reason", [
    ("invalid JSON", "stop", "INVALID_MODEL_RESULT"),
    ("mixed", "tool_calls", "INVALID_MODEL_TOOL_CALL"),
    ("{}", "length", "INVALID_MODEL_RESULT"),
    ('{"status":"COMPLETED","findings":[{"statement":"不可信结论","sources":'
     '["S999"]}],'
     '"unresolved_questions":[],"stop_reason":"完成"}', "stop", "UNSEEN_RESULT_REFERENCE"),
])
def test_invalid_final_answer_becomes_stable_failed_task(database, monkeypatch, content, finish, reason):
    agent = Planner()
    agent.definitions = {"knowledge": agent.definitions["knowledge"]}
    retrieval(monkeypatch, agent)
    requests = []
    async def invalid(*args, **kwargs):
        requests.append(1)
        if content == "mixed":
            return AIMessage(content="", tool_calls=[
                dict(id="search", name="knowledge_search", args=dict(query="never", top_k=1)),
                dict(id="submit", name="submit_task_result", args={})],
                response_metadata={"finish_reason":finish})
        if reason == "UNSEEN_RESULT_REFERENCE":
            return AIMessage(content="", tool_calls=[dict(id="submit", name="submit_task_result", args=json.loads(content))],
                             response_metadata={"finish_reason":"tool_calls"})
        return AIMessage(content=content, response_metadata={"finish_reason":finish})
    agent.tool_model.ainvoke = invalid
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            async with sessions() as session:
                row = await session.scalar(select(ResultRow).join(OperationRow,
                    ResultRow.operation_key == OperationRow.operation_key).where(OperationRow.operation_type == "AGENT_RESULT"))
                outcome = ledger.read_artifact(row).task_result
                assert outcome.status == "FAILED" and outcome.stop_reason == reason
            assert len(requests) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("repair", ["valid", "extra-field", "tool-call"])
def test_invalid_final_schema_gets_one_submission_only_repair(database, monkeypatch, repair):
    agent = Planner()
    agent.definitions = {"knowledge": agent.definitions["knowledge"]}
    retrieval(monkeypatch, agent)
    requests, tool_choices = [], []
    original_bind = agent.tool_model.bind_tools
    original_invoke = agent.tool_model.ainvoke

    def bind(tools, **options):
        submit = tools[-1]["function"]
        assert submit["name"] == "submit_task_result"
        assert set(submit["parameters"]["required"]) == {"status","findings","unresolved_questions","stop_reason"}
        assert "task_progress" not in submit["parameters"]["properties"]
        if options["tool_choice"] == "submit_task_result":
            assert len(tools) == 1
        tool_choices.append(options["tool_choice"])
        return original_bind(tools, **options)

    async def choose(messages, **options):
        requests.append(messages)
        if len(requests) == 1:
            return await original_invoke(messages, **options)
        if len(requests) == 3 and repair == "tool-call":
            return AIMessage(content="", tool_calls=[dict(id="forbidden", name="knowledge_search",
                args=dict(query="must-not-run", top_k=1))], response_metadata={"finish_reason": "tool_calls"})
        data = dict(status="COMPLETED", findings=[], unresolved_questions=[], stop_reason="完成")
        if len(requests) == 2 or repair == "extra-field":
            data["unexpected_field"] = "model supplied value"
        return AIMessage(content="", tool_calls=[dict(id="submit", name="submit_task_result", args=data)], response_metadata={"finish_reason":"tool_calls"})

    agent.tool_model.bind_tools = bind
    agent.tool_model.ainvoke = choose

    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            invocation = InvestigationInvocation(runtime=runtime)
            await runner.ainvoke(context=invocation)
            await runner.ainvoke(context=invocation)
            async with sessions() as session:
                row = await session.scalar(select(ResultRow).join(OperationRow,
                    ResultRow.operation_key == OperationRow.operation_key).where(OperationRow.operation_type == "AGENT_RESULT"))
                outcome = ledger.read_artifact(row).task_result
                assert outcome.status == ("COMPLETED" if repair == "valid" else "FAILED")
                assert outcome.stop_reason == {"valid": "完成", "extra-field": "INVALID_MODEL_RESULT",
                    "tool-call": "INVALID_MODEL_TOOL_CALL"}[repair]
                assert outcome.tool_calls == 1
            assert tool_choices == ["auto", "auto", "submit_task_result"]
            assert len(requests) == 3
            assert any("extra_forbidden" in message.content and "model supplied value" not in message.content
                for message in requests[-1])

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["AGENT_RESULT", "AGENT_MODEL", "OBSERVATION"])
def test_summary_reads_recheck_underlying_tool_permissions(database, monkeypatch, kind):
    from risk_platform.entrypoints import EntryServices
    from risk_platform.conversations.delegation import DelegationMaterial
    agent = Planner()
    retrieval(monkeypatch, agent)
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            services = EntryServices(sessions=sessions, runner=runner, chat_agent=None,
                tools_for=lambda *_: runtime.tools, authorize_resource=lambda *_:True,
                authorize_conversation=lambda *_:True)
            async with sessions() as session:
                query = select(ResultRow).join(OperationRow, ResultRow.operation_key == OperationRow.operation_key).where(
                    OperationRow.operation_type == kind)
                if kind == "AGENT_MODEL":
                    query = query.where(OperationRow.step_id == "model-2")
                row = await session.scalar(query)
                material = DelegationMaterial(investigation_id="I",question="调查",outcome="COMPLETED",
                    observations=[],execution_statuses=[],result_ids=[row.result_id])
                await services.authorize_delegation_sources(session,"A","I",material)
                assert material.execution_statuses
                services.tools_for = lambda *_: ()
                with pytest.raises(PermissionError):
                    await services.authorize_delegation_sources(session,"A","I",material)
    asyncio.run(scenario())


def test_interrupted_model_call_still_requires_explicit_recovery(database, monkeypatch):
    from workflow_runner_support import ProcessLost
    from risk_platform.workflow.run_guard import RecoveryBlockedError
    from risk_platform.workflow.persistence.models import AttemptRow
    agent = Planner()
    agent.definitions = {"knowledge":agent.definitions["knowledge"]}
    retrieval(monkeypatch, agent)
    requests = []
    async def interrupted(*args, **kwargs):
        requests.append(1)
        raise ProcessLost()
    agent.tool_model.ainvoke = interrupted
    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            with pytest.raises(ProcessLost):
                await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            async with sessions() as session:
                assert list(await session.scalars(select(AttemptRow).where(AttemptRow.status == "STARTED")))
            with pytest.raises(RecoveryBlockedError):
                await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            async with sessions() as session:
                assert list(await session.scalars(select(AttemptRow).where(AttemptRow.status == "UNCERTAIN")))
            assert len(requests) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("missing_directory", [True, False])
def test_metric_precondition_rejection_is_committed_and_model_can_correct_it(database, monkeypatch, missing_directory):
    from risk_platform.workflow.persistence.models import AttemptRow
    agent = Planner()
    agent.definitions = {"metrics":agent.definitions["metrics"]}
    retrieval(monkeypatch, agent)
    requests = []
    async def choose(messages, **options):
        count = sum(message.type == "tool" for message in messages)
        requests.append(count)
        valid = dict(model_id="M",metric="PSI",definition_version="v1",start_date="2026-11-01",end_date="2026-11-02",group_by="all")
        steps = [("query_model_metrics",valid),("list_metric_definitions",{"model_id":"M"}),("query_model_metrics",valid)] if missing_directory else [
            ("list_metric_definitions",{"model_id":"M"}),("query_model_metrics",valid | {"start_date":"2026-10-01"}),("query_model_metrics",valid)]
        if count == len(steps):
            return AIMessage(content="", tool_calls=[dict(id="submit", name="submit_task_result", args=dict(status="COMPLETED",findings=[],unresolved_questions=[],stop_reason="已纠正查询"))], response_metadata={"finish_reason":"tool_calls"})
        name,args = steps[count]
        return AIMessage(content="",tool_calls=[dict(id=f"call-{count}",name=name,args=args)],response_metadata={"finish_reason":"tool_calls"})
    agent.tool_model.ainvoke = choose
    async def scenario():
        async with resources(database,agent,setup=True) as (sessions,_,runner):
            runtime,metrics = await seed(sessions)
            result = await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            facts = result["task_execution_results"]
            rejected = [fact for fact in facts if fact.status == "REJECTED"]
            assert len(rejected) == 1 and rejected[0].error.code == "METRICS_DEFINITION_MISMATCH"
            assert metrics.queries == 1 and len(requests) == 4
            assert facts[-1].status == "SUCCEEDED"
            async with sessions() as session:
                assert not list(await session.scalars(select(AttemptRow).where(AttemptRow.status.in_(("STARTED","UNCERTAIN")))))
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert metrics.queries == 1 and len(requests) == 4
    asyncio.run(scenario())


def test_task_skill_references_are_frozen_deduplicated_and_sent_only_to_matching_task(database, monkeypatch):
    from risk_platform.agents.skills import SkillReadRequest
    from risk_platform.workflow.contracts import SkillMaterialRef
    from risk_platform.workflow.persistence.contracts import AcceptedPlan
    from risk_platform.workflow.persistence.models import AcceptedPlanRow
    from risk_platform.workflow import phase_execution
    from workflow_runner_support import ProcessLost
    agent = Planner()
    agent.definitions = {"knowledge":agent.definitions["knowledge"]}
    catalogue = agent.skill_directory.snapshot()
    fixed = agent.skill_directory.read(catalogue,SkillReadRequest(name="data-quality-investigation"),max_tokens=12000)
    def plan(source, *, skill_messages, **options):
        if not skill_messages:
            return dict(role="assistant",tool_calls=[dict(id=f"skill-{index}",type="function",function=dict(name="read_skill",
                arguments=json.dumps({"name":name}))) for index,name in enumerate(("feature-drift-investigation","data-quality-investigation"))])
        tasks = [InvestigationTask(task_id=name,objective=name,expected_result="方法指引",agent_name="knowledge",
            agent_definition=agent.definitions["knowledge"],agent_materials=(fixed,),skill_refs=tuple(SkillMaterialRef(skill_name=skill,resource="SKILL.md") for skill in skills))
            for name,skills in (("first",("feature-drift-investigation","data-quality-investigation")),("second",("data-quality-investigation",)))]
        return InvestigationPlan(goal="调查",tasks=tasks)
    agent.initial_plan = plan
    retrieval(monkeypatch,agent)
    original_model = agent.tool_model.ainvoke
    seen = []
    async def model(messages, **options):
        # 首次执行的任务在工具交互之前。
        payload = json.loads(messages[1].content)
        assert "available_skills" not in payload
        methods = payload["methods_not_evidence"]
        names = [item["name"] for item in methods]
        assert len(names) == len(set(names))
        assert set(names) == ({"feature-drift-investigation","data-quality-investigation"} if payload["task"] == "first" else {"data-quality-investigation"})
        assert all(item["content"] and item["kind"] == "METHOD_NOT_CASE_EVIDENCE" for item in methods)
        seen.append(payload["task"])
        return await original_model(messages,**options)
    agent.tool_model.ainvoke = model
    original_phase = phase_execution.model_phase
    interrupted = False
    async def after_commit(*args, **options):
        nonlocal interrupted
        result = await original_phase(*args,**options)
        if not interrupted:
            interrupted = True
            raise ProcessLost()
        return result
    monkeypatch.setattr(phase_execution,"model_phase",after_commit)
    async def scenario():
        async with resources(database,agent,setup=True) as (sessions,_,runner):
            runtime,_ = await seed(sessions)
            with pytest.raises(ProcessLost):
                await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            async with sessions() as session:
                row = await session.scalar(select(AcceptedPlanRow))
                plan = ledger._read(row,AcceptedPlan).plan
                assert {m["name"] for m in plan.tasks[0].agent_materials} == {"feature-drift-investigation","data-quality-investigation"}
                assert [m["name"] for m in plan.tasks[1].agent_materials] == ["data-quality-investigation"]
                frozen = row.payload
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            from collections import Counter
            assert Counter(seen) == {"first": 3, "second": 3}
            async with sessions() as session:
                assert (await session.scalar(select(AcceptedPlanRow))).payload == frozen
    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["REJECTED", "FAILED", "SUCCEEDED"])
def test_replay_without_remote_data_survives_mcp_outage_but_data_still_requires_remote_auth(database, monkeypatch, outcome):
    from risk_platform.workflow import phase_execution
    from risk_platform.execution.tools import MODEL_METRICS
    from langchain_core.runnables import RunnableConfig
    from risk_platform.execution.contracts import TaskExecutionResult, ExecutionError
    from risk_platform.entrypoints import EntryServices
    from workflow_runner_support import ProcessLost
    from datetime import datetime, timezone
    agent = Planner()
    agent.definitions = {"metrics":agent.definitions["metrics"]}
    retrieval(monkeypatch,agent)
    requests = []
    async def model(messages, **options):
        requests.append(1)
        if any(message.type == "tool" for message in messages):
            return AIMessage(content="", tool_calls=[dict(id="submit", name="submit_task_result", args=dict(status="PARTIAL",findings=[],unresolved_questions=["未取得案件指标事实"],stop_reason="结束本次查询"))], response_metadata={"finish_reason":"tool_calls"})
        name,args = ("list_metric_definitions",{"model_id":"M"}) if outcome == "SUCCEEDED" else (
            "query_model_metrics",dict(model_id="M",metric="PSI",definition_version="v1",start_date="2026-11-01",end_date="2026-11-02",group_by="all"))
        return AIMessage(content="",tool_calls=[dict(id="call-0",name=name,args=args)],response_metadata={"finish_reason":"tool_calls"})
    agent.tool_model.ainvoke = model
    if outcome == "FAILED":
        async def failure(config: RunnableConfig, **arguments):
            now = datetime.now(timezone.utc)
            return TaskExecutionResult(execution_id="failed-query",task_id=config["configurable"]["task"].task_id,
                capability="FACT_RETRIEVAL",tool_name="query_model_metrics",result_version="1",status="FAILED",
                started_at=now,completed_at=now,error=ExecutionError(category="DEPENDENCY",code="METRICS_QUERY_FAILED",message="测试失败结果",retryable=False))
        monkeypatch.setattr(MODEL_METRICS.tool,"coroutine",failure)
    original_phase = phase_execution.tool_phase
    interrupted = False
    async def stop_after_commit(*args, **options):
        nonlocal interrupted
        result = await original_phase(*args,**options)
        if not interrupted:
            interrupted = True
            raise ProcessLost()
        return result
    monkeypatch.setattr(phase_execution,"tool_phase",stop_after_commit)
    async def scenario():
        async with resources(database,agent,setup=True) as (sessions,_,runner):
            runtime,metrics = await seed(sessions)
            with pytest.raises(ProcessLost):
                await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            remote_calls = []
            async def offline(*args,**options):
                remote_calls.append(args[0])
                raise RuntimeError("测试 MCP 离线")
            metrics.call = offline
            if outcome == "SUCCEEDED":
                with pytest.raises(RuntimeError,match="MCP"):
                    await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
                assert remote_calls == ["list_metric_definitions"] and len(requests) == 1
            else:
                # 跳过远端检查不能绕过当前案件权限和工具范围。
                with pytest.raises(PermissionError):
                    await runner.ainvoke(context=InvestigationInvocation(runtime=replace(runtime,authorize_resource=lambda *_:False)))
                with pytest.raises((PermissionError,ValueError)):
                    await runner.ainvoke(context=InvestigationInvocation(runtime=replace(runtime,tools=())))
                result = await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
                assert result["task_execution_results"][0].status == outcome
                assert len(requests) == 2 and remote_calls == []
                assert await runner.ainvoke(context=InvestigationInvocation(runtime=runtime)) == result
                assert len(requests) == 2 and remote_calls == []
                services = EntryServices(sessions=sessions,runner=runner,chat_agent=None,tools_for=lambda *_:runtime.tools,
                    authorize_resource=lambda *_:True,authorize_conversation=lambda *_:True)
                material = await services.delegation_material("A","I","调查","COMPLETED")
                await services.authorize_delegation_remote("A","I",material)
                assert remote_calls == []
            async with sessions() as session:
                rows = list(await session.scalars(select(ResultRow).join(OperationRow,ResultRow.operation_key == OperationRow.operation_key).where(
                    OperationRow.operation_type == "TOOL_EXECUTION")))
                assert len(rows) == 1 and ledger.read_artifact(rows[0]).execution.status == outcome
    asyncio.run(scenario())


@pytest.mark.parametrize("directory_only", [True, False])
def test_completed_checkpoint_rechecks_registered_remote_auth_without_reexecuting(database, monkeypatch, directory_only):
    agent = Planner()
    agent.definitions = {"metrics":agent.definitions["metrics"]}
    retrieval(monkeypatch,agent)
    original_model = agent.tool_model.ainvoke
    async def model(messages, **options):
        if directory_only and any(message.type == "tool" for message in messages):
            agent.tool_model.requests += 1
            return AIMessage(content="", tool_calls=[dict(id="submit", name="submit_task_result", args=dict(status="PARTIAL",findings=[],unresolved_questions=["只有口径元数据"],stop_reason="结束本次调查"))], response_metadata={"finish_reason":"tool_calls"})
        return await original_model(messages,**options)
    agent.tool_model.ainvoke = model
    async def scenario():
        async with resources(database,agent,setup=True) as (sessions,_,runner):
            runtime,metrics = await seed(sessions)
            first = await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert first["round_complete"]
            expected_names = ["list_metric_definitions"] if directory_only else ["list_metric_definitions","query_model_metrics"]
            assert [result.tool_name for result in first["task_execution_results"]] == expected_names
            requests,queries = agent.tool_model.requests,metrics.queries
            calls = []
            original_remote = metrics.call
            async def allowed(name,request):
                calls.append(name)
                return await original_remote(name,request)
            metrics.call = allowed
            assert await runner.ainvoke(context=InvestigationInvocation(runtime=runtime)) == first
            # 两个工具共享同一远端授权声明，只执行一次检查，不重跑模型或业务查询。
            assert calls == ["list_metric_definitions"]
            async def denied(name,request):
                calls.append(name)
                raise PermissionError("远端已撤权")
            metrics.call = denied
            with pytest.raises(PermissionError,match="远端已撤权"):
                await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            assert calls == ["list_metric_definitions"]*2
            assert agent.tool_model.requests == requests and metrics.queries == queries
    asyncio.run(scenario())


@pytest.mark.parametrize("failure,expected_status,expected_code", [
    ("denied","REJECTED","METRICS_ACCESS_DENIED"),
    ("unavailable","FAILED","METRICS_UNAVAILABLE"),
    ("invalid","FAILED","METRICS_RESULT_INVALID"),
    ("wrong_scope","FAILED","METRICS_RESULT_INVALID"),
])
def test_definition_known_failure_is_committed_without_uncertain_attempt(database, monkeypatch, failure, expected_status, expected_code):
    from risk_platform.execution.metrics import MetricsServiceError
    from risk_platform.workflow.persistence.models import AttemptRow
    agent = Planner()
    agent.definitions = {"metrics":agent.definitions["metrics"]}
    retrieval(monkeypatch,agent)
    requests = []
    async def model(messages,**options):
        requests.append(1)
        if any(message.type == "tool" for message in messages):
            return AIMessage(content="", tool_calls=[dict(id="submit", name="submit_task_result", args=dict(status="PARTIAL",findings=[],unresolved_questions=["口径读取失败"],stop_reason="结束调查"))], response_metadata={"finish_reason":"tool_calls"})
        return AIMessage(content="",tool_calls=[dict(id="definitions",name="list_metric_definitions",args={"model_id":"M"})],
            response_metadata={"finish_reason":"tool_calls"})
    agent.tool_model.ainvoke = model
    async def scenario():
        async with resources(database,agent,setup=True) as (sessions,_,runner):
            runtime,metrics = await seed(sessions)
            calls = []
            async def remote(name,request):
                calls.append(name)
                if failure == "invalid": raise ValueError("返回结构不合法")
                if failure == "wrong_scope": return DefinitionPage(model_id="OTHER",data_kind="TEST",items=[])
                raise MetricsServiceError("METRICS_ACCESS_DENIED" if failure == "denied" else "METRICS_UNAVAILABLE")
            metrics.call = remote
            first = await runner.ainvoke(context=InvestigationInvocation(runtime=runtime))
            result = first["task_execution_results"][0]
            assert result.status == expected_status and result.error.code == expected_code and result.payload is None
            assert await runner.ainvoke(context=InvestigationInvocation(runtime=runtime)) == first
            assert len(requests) == 2 and calls == ["list_metric_definitions"]
            async with sessions() as session:
                assert not list(await session.scalars(select(AttemptRow).where(AttemptRow.status.in_(("STARTED","UNCERTAIN")))))
    asyncio.run(scenario())

@pytest.mark.parametrize("mode", ["success", "interrupt", "partial_failure", "invalid"])
def test_parallel_knowledge_batch_preserves_order_and_reuses_commits(database, monkeypatch, mode):
    from risk_platform.execution import knowledge
    from risk_platform.workflow import phase_execution
    from workflow_runner_support import ProcessLost

    agent = Planner()
    agent.definitions = {name: d for name, d in agent.definitions.items() if "knowledge_search" in d.tools}
    retrieval(monkeypatch, agent)
    original_search = knowledge.retrieve_dense_children
    original_phase = phase_execution.tool_phase
    entered = []
    release_a = asyncio.Event()

    class BatchModel(Model):
        async def ainvoke(self, messages, **kwargs):
            replies = [message for message in messages if message.type == "tool"]
            self.requests += 1
            if not replies:
                return AIMessage(content="", tool_calls=[
                    dict(id=key, name="knowledge_search", args={"query": key, "top_k": 0 if mode == "invalid" and key == "B" else 1})
                    for key in ("A", "B")], response_metadata={"finish_reason": "tool_calls"})
            assert [message.tool_call_id for message in replies] == ["A", "B"]
            bodies = [json.loads(reply.content) for reply in replies]
            if mode == "partial_failure":
                assert [body["status"] for body in bodies] == ["SUCCEEDED", "FAILED"]
            if mode == "invalid":
                assert all(body["executed"] is False for body in bodies)
            return AIMessage(content="", tool_calls=[dict(id="submit", name="submit_task_result", args=dict(status="COMPLETED", findings=[],
                unresolved_questions=[], stop_reason="done"))], response_metadata={"finish_reason":"tool_calls"})

    async def search(request, **kwargs):
        entered.append(request.query)
        if request.query == "A":
            await asyncio.wait_for(release_a.wait(), timeout=5)
        if mode == "partial_failure" and request.query == "B":
            raise ConnectionError("test dependency failure")
        return await original_search(request, **kwargs)

    async def phase(*args, **kwargs):
        if kwargs["step_id"] == "tool-0-1":
            result = await original_phase(*args, **kwargs)
            release_a.set()
            if mode == "interrupt" and entered.count("B") == 1 and not getattr(phase, "interrupted", False):
                phase.interrupted = True
                raise ProcessLost()
            return result
        return await original_phase(*args, **kwargs)

    agent.tool_model = BatchModel()
    monkeypatch.setattr(knowledge, "retrieve_dense_children", search)
    monkeypatch.setattr(phase_execution, "tool_phase", phase)

    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            invocation = InvestigationInvocation(runtime=runtime)
            if mode == "interrupt":
                with pytest.raises(ProcessLost):
                    await runner.ainvoke(context=invocation)
            result = await runner.ainvoke(context=invocation)
            assert result["round_complete"]
            assert sorted(entered) == ([] if mode == "invalid" else ["A", "B"])
            assert agent.tool_model.requests == 2
            if mode == "success":
                from risk_platform.entrypoints import EntryServices
                services = EntryServices(sessions=sessions, runner=runner, chat_agent=None,
                    tools_for=lambda *_: runtime.tools, authorize_resource=lambda *_: True,
                    authorize_conversation=lambda *_: True)
                material = await services.delegation_material("A", "I", "investigate", "COMPLETED")
                async with sessions() as session:
                    batch_result_ids = set(await session.scalars(select(ResultRow.result_id)
                        .join(OperationRow, ResultRow.operation_key == OperationRow.operation_key)
                        .where(OperationRow.step_id.in_(("tool-0-0", "tool-0-1")))))
                assert len(batch_result_ids) == 2
                assert batch_result_ids <= set(material.result_ids)
            async with sessions() as session:
                steps = set(await session.scalars(select(OperationRow.step_id)
                    .where(OperationRow.operation_type == "TOOL_EXECUTION")))
                assert steps == (set() if mode == "invalid" else {"tool-0-0", "tool-0-1"})

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["success", "partial_failure", "cancel_waiting"])
def test_two_agents_share_investigation_tool_slots(database, monkeypatch, mode):
    from contextlib import asynccontextmanager
    from risk_platform.execution import knowledge
    from risk_platform.workflow.tool_slots import ToolSlots

    class GapPlanner(Planner):
        async def observe_round(self, *args, **options):
            from risk_platform.execution.agent_contracts import AgentResult
            results = [AgentResult.model_validate(row) for row in options["agent_results"]]
            gaps = [f"{r.task_id}: {r.status}" for r in results if r.status in ("PARTIAL", "CANCELLED")]
            return ObservationDraft(findings=(), unresolved_questions=gaps, action="STOP", stop_reason="done")

    agent = GapPlanner()
    agent.definitions = {name: definition(name, ("knowledge_search",)) for name in ("first", "second")}
    retrieval(monkeypatch, agent)
    monkeypatch.setenv("RISK_INVESTIGATION_TOOL_CONCURRENCY", "2")
    original_search = knowledge.retrieve_dense_children
    original_acquire = ToolSlots.acquire
    submitted = []
    admissions = []
    all_submitted = asyncio.Event()
    first_in_flight = asyncio.Event()
    cancellation_committed = asyncio.Event()
    search_queries = []
    peak = 0
    active = 0

    @asynccontextmanager
    async def acquire(slots, agent_id, **options):
        submitted.append(agent_id)
        if len(submitted) == 4:
            all_submitted.set()
        async with original_acquire(slots, agent_id, **options):
            admissions.append(agent_id)
            yield

    class BatchModel(Model):
        async def ainvoke(self, messages, **options):
            replies = [m for m in messages if m.type == "tool"]
            if not replies:
                task = json.loads(messages[1].content)["task"]
                if task.endswith("second"):
                    await asyncio.wait_for(first_in_flight.wait(), 5)
                return AIMessage(content="", tool_calls=[
                    dict(id=f"call-{i}", name="knowledge_search", args=dict(query=f"{i} {task}", top_k=1))
                    for i in range(2)], response_metadata={"finish_reason": "tool_calls"})
            assert [reply.tool_call_id for reply in replies] == ["call-0", "call-1"]
            failed = any(json.loads(reply.content)["status"] == "FAILED" for reply in replies)
            return AIMessage(content="", tool_calls=[dict(id="submit", name="submit_task_result", args=dict(status="PARTIAL" if failed else "COMPLETED", findings=[],
                unresolved_questions=["Missing search result"] if failed else [], stop_reason="done"))], response_metadata={"finish_reason":"tool_calls"})

    async def search(request, **options):
        nonlocal active, peak
        search_queries.append(request.query)
        active += 1
        peak = max(peak, active)
        try:
            if active == 2:
                first_in_flight.set()
            if mode == "cancel_waiting":
                await asyncio.wait_for(cancellation_committed.wait(), 5)
            await asyncio.wait_for(all_submitted.wait(), 5)
            if mode == "partial_failure" and request.query.startswith("1 ") and request.query.endswith("second"):
                raise ConnectionError("Test search failure")
            return await original_search(request, **options)
        finally:
            active -= 1

    agent.tool_model = BatchModel()
    monkeypatch.setattr(ToolSlots, "acquire", acquire)
    monkeypatch.setattr(knowledge, "retrieve_dense_children", search)

    if mode == "partial_failure":
        from risk_platform.workflow import graph
        from workflow_runner_support import ProcessLost

        original_execution = graph.task_execution
        interrupted = False

        async def stop_before_checkpoint(*args, **kwargs):
            nonlocal interrupted
            result = await original_execution(*args, **kwargs)
            if not interrupted:
                interrupted = True
                raise ProcessLost("Tasks committed; graph checkpoint not stored")
            return result

        monkeypatch.setattr(graph, "task_execution", stop_before_checkpoint)

    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            invocation = InvestigationInvocation(runtime=runtime)
            if mode == "cancel_waiting":
                from risk_platform.workflow.persistence.models import AcceptedPlanRow
                from risk_platform.workflow.task_control import decide
                run = asyncio.create_task(runner.ainvoke(context=invocation))
                try:
                    await asyncio.wait_for(all_submitted.wait(), 5)
                    async with sessions() as session:
                        plan_id = await session.scalar(select(AcceptedPlanRow.plan_id))
                    await decide(sessions, runtime, plan_id, "second", kind="CANCEL", reason="Test queued cancellation")
                finally:
                    cancellation_committed.set()
                    output = await run
            else:
                if mode == "partial_failure":
                    with pytest.raises(ProcessLost):
                        await runner.ainvoke(context=invocation)
                    committed_queries = list(search_queries)
                output = await runner.ainvoke(context=invocation)
                if mode == "partial_failure":
                    assert len(committed_queries) == 4 and search_queries == committed_queries
            assert output["round_complete"] and peak == 2
            states = {task.task_id: task.status for task in output["investigation_plan"].tasks}
            expected = {"success": "COMPLETED", "partial_failure": "PARTIAL", "cancel_waiting": "CANCELLED"}
            assert states == {"first": "COMPLETED", "second": expected[mode]}
            if mode != "cancel_waiting":
                assert len(admissions) == 4 and admissions[2] != admissions[1]
            results = output["task_execution_results"]
            assert len(results) == (2 if mode == "cancel_waiting" else 4)
            assert all(r.status == "SUCCEEDED" for r in results if r.task_id == "first")
            if mode == "partial_failure":
                assert sorted(r.status for r in results if r.task_id == "second") == ["FAILED", "SUCCEEDED"]
            if mode == "cancel_waiting":
                assert all(q.endswith("first") for q in search_queries)
            from risk_platform.entrypoints import EntryServices
            services = EntryServices(sessions=sessions, runner=runner, chat_agent=None,
                tools_for=lambda *_: runtime.tools, authorize_resource=lambda *_: True,
                authorize_conversation=lambda *_: True)
            report = await services.delegation_material("A", "I", "investigate", "COMPLETED")
            gaps = [gap for item in report.observations for gap in item["observation"]["unresolved_questions"]]
            assert gaps == ([] if mode == "success" else [f"second: {expected[mode]}"])
            original_queries = list(search_queries)
            assert await runner.ainvoke(context=invocation) == output
            assert search_queries == original_queries

    asyncio.run(scenario())

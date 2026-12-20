"""测试注册工具的资源冲突与 PostgreSQL 版本更新。"""

import asyncio
from dataclasses import replace
from types import MappingProxyType

import pytest
from sqlalchemy import select, text

from postgres_support import database, pytestmark, run
from test_controlled_tools import Args, install
from test_subagent_execution_postgres import definition
from risk_platform.execution import tools
from risk_platform.workflow.contracts import InitialPlanningInput, InvestigationPlan, InvestigationTask
from risk_platform.workflow.persistence import repository as ledger
from risk_platform.workflow.persistence.contracts import AcceptedPlan, InvestigationRecord, RoundRecord
from risk_platform.workflow.persistence.models import AcceptedPlanRow


def scoped_tools(monkeypatch):
    read = install(monkeypatch, [], {}, "test_read_config")
    write = install(monkeypatch, [], {}, "test_write_config")
    definitions = dict(tools.TOOL_DEFINITIONS)
    for tool, mode in ((read, "READ"), (write, "WRITE")):
        definitions[tool.tool.name] = replace(tool,
            approval=tool.approval if mode == "WRITE" else None,
            task_accesses=lambda _, mode=mode: ((("test-config", "R"), mode),),
            request_accesses=lambda _, request, mode=mode: ((("test-config", request.target), mode),))
    monkeypatch.setattr(tools, "TOOL_DEFINITIONS", MappingProxyType(definitions))
    return definitions["test_read_config"], definitions["test_write_config"]


def task(identity, *definitions):
    return InvestigationTask(task_id=identity, agent_name="tester", objective="检查配置",
        expected_result="配置版本", agent_definition=definition("tester", tuple(d.tool.name for d in definitions)))


def test_formal_plan_rejects_conflicts_between_tasks(database, monkeypatch):
    read, write = scoped_tools(monkeypatch)

    async def scenario(sessions):
        async with sessions.begin() as session:
            await ledger.register_investigation(session, InvestigationRecord(investigation_id="I", created_by="A",
                planning_input=InitialPlanningInput(user_query={"query": "核对配置"},
                    available_capabilities=["KNOWLEDGE_RETRIEVAL"])))
            await ledger.register_round(session, RoundRecord(investigation_id="I", round_id="R", round_number=1))
        async with sessions.begin() as session:
            for identity, members in (
                ("conflicting", [task("A", read, write), task("B", read)]),
                ("two-writers", [task("A", write), task("B", write)]),
            ):
                plan = AcceptedPlan(schema_version=5, investigation_id="I", round_id="R", plan_id=identity,
                    plan_version=1, plan=InvestigationPlan(goal="核对配置", tasks=members))
                with pytest.raises(ValueError, match="同轮任务 A 与 B 存在资源读写冲突"):
                    await ledger.accept_plan(session, plan)
            assert await session.scalar(select(AcceptedPlanRow)) is None
            for version, members in enumerate(([task("A", read), task("B", read)], [task("C", read, write)]), 1):
                await ledger.accept_plan(session, AcceptedPlan(schema_version=5, investigation_id="I",
                    round_id="R", plan_id=f"P{version}", plan_version=version,
                    plan=InvestigationPlan(goal="核对配置", tasks=members)))

    run(database, scenario)


@pytest.mark.parametrize(("same_task", "uncertain"), [
    pytest.param(True, False, id="same-task"),
    pytest.param(False, False, id="next-round"),
    pytest.param(True, True, id="uncertain-write"),
])
def test_verify_committed_configuration_version(database, monkeypatch, same_task, uncertain):
    import json
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage
    from risk_platform.execution import actions
    from risk_platform.execution.contracts import TaskExecutionResult
    from risk_platform.workflow.invocation import InvestigationInvocation
    from risk_platform.workflow.observation import ObservationDraft
    from risk_platform.workflow.persistence.models import ResultRow
    from test_subagent_execution_postgres import Model
    from workflow_runner_support import ProcessLost, resources

    read, write = scoped_tools(monkeypatch)
    if uncertain:
        async def unknown(*_):
            return "UNKNOWN"
        write = replace(write, approval=replace(write.approval, verify=unknown))
        monkeypatch.setattr(tools, "TOOL_DEFINITIONS",
            MappingProxyType(dict(tools.TOOL_DEFINITIONS) | {write.tool.name: write}))
    read_name, write_name = read.tool.name, write.tool.name
    committed = []
    verified = []
    draft = dict(status="COMPLETED", findings=[], unresolved_questions=[], stop_reason="完成")

    class ScriptedModel(Model):
        async def ainvoke(self, messages, **options):
            data = json.loads(messages[1].content)["investigation_context"]["task_parameters"]
            count = sum(m.type == "tool" for m in messages)
            steps = ([write_name, read_name] if same_task else [write_name]) if not data["execution_refs"] else [read_name]
            if count < len(steps):
                return AIMessage(content="", tool_calls=[dict(id=f"step-{count}", name=steps[count],
                    args={"target":"R"})], response_metadata={"finish_reason":"tool_calls"})
            return AIMessage(content="", tool_calls=[dict(id="submit", name="submit_task_result", args=draft)], response_metadata={"finish_reason":"tool_calls"})

    agent = SimpleNamespace(model="test-model", tool_model=ScriptedModel(),
        observe_round=lambda *a, **k: ObservationDraft(findings=[], unresolved_questions=[], action="STOP", stop_reason="完成"))
    agent_def = definition("knowledge-investigator", (write_name, read_name))

    def accepted(round_id, plan_id, refs=()):
        args = dict(objective="更新和验证配置" if not refs else "验证已提交配置",
            expected_result="配置版本", research_question="版本是否正确", execution_refs=refs)
        member = InvestigationTask(task_id=plan_id+"-task", agent_name=agent_def.name,
            agent_definition=agent_def, objective=args["objective"], expected_result=args["expected_result"], agent_arguments=args)
        return AcceptedPlan(investigation_id="I", round_id=round_id, plan_id=plan_id,
            plan_version=1, plan=InvestigationPlan(goal="核对配置", tasks=[member]))

    async def scenario():
        from test_subagent_execution_postgres import seed
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            bindings = tuple(SimpleNamespace(name=name, validate_binding=lambda *_: None) for name in (read_name, write_name))
            runtime = replace(runtime, tools=bindings)

            def receipt(cfg, name, version):
                now = datetime.now(timezone.utc)
                return TaskExecutionResult(execution_id=f"exec-{cfg['task'].task_id}-{name}",
                    task_id=cfg["task"].task_id, capability="KNOWLEDGE_RETRIEVAL", tool_name=name,
                    result_version="1", status="SUCCEEDED", started_at=now, completed_at=now,
                    payload={"target":"R", "value":str(version)})

            from langchain_core.runnables import RunnableConfig

            async def update(config: RunnableConfig, **arguments):
                async with sessions.begin() as session:
                    version = await session.scalar(text("UPDATE sample_config SET version=4 WHERE id='R' AND version=3 RETURNING version"))
                    assert version == 4
                committed.append(version)
                if uncertain:
                    raise ProcessLost()
                return receipt(config["configurable"], write_name, version)

            async def verify(config: RunnableConfig, **arguments):
                cfg = config["configurable"]
                source = next(r for r in cfg["execution_results"] if r.tool_name == write_name)
                assert source.status == "SUCCEEDED" and source.payload["value"] == "4"
                async with sessions() as session:
                    assert await session.scalar(select(ResultRow.result_id).where(ResultRow.execution_id == source.execution_id))
                    version = await session.scalar(text("SELECT version FROM sample_config WHERE id='R'"))
                assert version == 4
                verified.append((cfg["task"].task_id, version))
                return receipt(cfg, read_name, version)

            monkeypatch.setattr(write.tool, "coroutine", update)
            monkeypatch.setattr(read.tool, "coroutine", verify)
            async with sessions.begin() as session:
                await session.execute(text("CREATE TABLE sample_config (id text PRIMARY KEY, version int NOT NULL)"))
                await session.execute(text("INSERT INTO sample_config VALUES ('R', 3)"))
                await ledger.accept_plan(session, accepted("R", "P"))
            call = InvestigationInvocation(runtime=runtime)
            pending = (await runner.ainvoke(context=call))["pending_actions"][0]
            assert not committed and not verified
            await actions.decide(sessions, pending["action_id"], actor="A", authorize=runtime.authorize_resource,
                digest=pending["digest"], approved=True)
            if uncertain:
                with pytest.raises(ProcessLost):
                    await runner.ainvoke(context=call)
                result = await runner.ainvoke(context=call)
                assert committed == [4] and not verified
                saved = await actions.inspect(sessions, pending["action_id"], runtime=runtime)
                assert saved["status"] == "UNCERTAIN", (result["status"], saved["status"])
                assert result["status"] == "WAITING_VERIFICATION", result["pending_actions"]
                assert (await runner.ainvoke(context=call))["status"] == "WAITING_VERIFICATION"
                assert committed == [4] and not verified
                return
            assert (await runner.ainvoke(context=call))["round_complete"]
            assert committed == [4]
            if not same_task:
                assert not verified
                async with sessions.begin() as session:
                    ref = await session.scalar(select(ResultRow.execution_id).where(ResultRow.execution_id == f"exec-P-task-{write_name}"))
                    round2 = RoundRecord(investigation_id="I", round_id="R2", round_number=2)
                    await ledger.register_round(session, round2)
                    await ledger.accept_plan(session, accepted("R2", "P2", [ref]))
                call = InvestigationInvocation(runtime=replace(runtime, round=round2))
                assert (await runner.ainvoke(context=call))["round_complete"]
            await runner.ainvoke(context=call)
            assert committed == [4] and verified == [("P-task" if same_task else "P2-task", 4)]

    asyncio.run(scenario())


def test_scoped_write_rejects_outside_target_and_stale_version(database, monkeypatch):
    read, write = scoped_tools(monkeypatch)
    plan_task = task("A", read, write)
    with pytest.raises(ValueError, match="超出正式任务"):
        tools.validate_task_tool_access(write, plan_task, None, Args(target="S"))

    async def scenario(sessions):
        async with sessions.begin() as session:
            await session.execute(text("CREATE TABLE sample_config (id text PRIMARY KEY, version int NOT NULL)"))
            await session.execute(text("INSERT INTO sample_config VALUES ('R', 3)"))

        async def update():
            request = Args(target="R")
            tools.validate_task_tool_access(write, plan_task, None, request)
            async with sessions.begin() as session:
                return await session.scalar(text(
                    "UPDATE sample_config SET version = version + 1 "
                    "WHERE id = :id AND version = :expected RETURNING version"),
                    {"id": request.target, "expected": 3})

        versions = await asyncio.gather(update(), update())
        assert versions.count(4) == versions.count(None) == 1
        async with sessions() as session:
            assert await session.scalar(text("SELECT version FROM sample_config WHERE id = 'R'")) == 4

    run(database, scenario)

"""显式开启的真实模型验收：测试 MCP 数据，不访问生产指标，不执行生产写操作。"""
import asyncio
import json
import os
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from mcp import Client
from sqlalchemy import select

from postgres_support import database, pytestmark
from workflow_runner_support import Agent, resources, retrieval
from delegation_helpers import process
from risk_platform.agents.subagents import AgentDefinition
from risk_platform.core.llm import create_llm_agents
from risk_platform.core.observability import capture_model_usage, summarize_model_usage
from risk_platform.conversations.contracts import ChatRequest, EntryConfirmation
from risk_platform.conversations.delegation import DelegationRow
from risk_platform.entrypoints import EntryServices
from risk_platform.execution.metrics import build_metrics_server, MetricsClient, MetricsTool, MetricDefinitionsTool
from risk_platform.execution.contracts import KnowledgeExecutionContext
from risk_platform.workflow.knowledge_tool import KnowledgeSearchTool
from risk_platform.workflow.observation import result_page
from test_metrics_mcp import Source


@pytest.mark.skipif(os.environ.get("RUN_LIVE_MODEL") != "1", reason="真实模型调用必须显式开启")
@pytest.mark.parametrize(("round_limit", "natural", "case_text"), [
    pytest.param(1, False, None, id="single-round"),
    pytest.param(2, "unknown", None, id="natural-metric"),
    pytest.param(2, "complete", None, id="natural-metric-complete"),
    pytest.param(2, "paged", None, id="natural-metric-paged"),
    pytest.param(2, False, None, id="two-rounds"),
    pytest.param(2, False, "测试历史案例 CASE-CHANNEL-01。2026 年 8 月，模型 M 的 sample_count 按 channel 汇总只显示 mobile。"
        "调查对照了当期分组登记表和入库清单，发现 web 已登记，但一批 web 文件延迟入库。"
        "补齐该批数据后，重新查询返回 mobile 和 web 两行。此案例只适用于该历史批次，本案需另核对入库记录。",
        id="two-rounds-with-case"),
])
def test_live_delegation_mcp_report_followup(database, monkeypatch, tmp_path, caplog, round_limit, natural, case_text):
    _run_delegation_mcp_scenario(database, monkeypatch, tmp_path, caplog,
        round_limit=round_limit, natural=natural, case_text=case_text)


def _run_delegation_mcp_scenario(database, monkeypatch, tmp_path, caplog, *, round_limit, natural, case_text):
    from risk_platform.workflow import runner as runner_module
    original_claim = runner_module._claim
    @asynccontextmanager
    async def bounded(*args, **kwargs):
        async with original_claim(*args, **kwargs) as call:
            yield replace(call, max_rounds=round_limit, max_tasks=2 * round_limit)
    monkeypatch.setattr(runner_module, "_claim", bounded)
    chat, agent = create_llm_agents()
    metric = AgentDefinition(name="metric-investigator",
        description="先读取指标口径，再查询用户指定窗口的测试指标", tools=("list_metric_definitions", "query_model_metrics"),
        model="inherit", max_model_calls=5, max_tool_calls=4, max_tokens=20000, timeout_seconds=120,
        system_prompt="调查指定测试指标。先读取口径，按精确版本、窗口及分组查询。引用真实结果；不要把测试数据解释为生产事实。")
    agent.definitions = {"metric-investigator": metric, **(
        {"knowledge-investigator": agent.definitions["knowledge-investigator"]} if round_limit == 2 else {})}
    if round_limit == 2:
        retrieval(monkeypatch, Agent(), case_text=case_text)
    report_path = tmp_path / "live-business-token-report.json"
    if configured_report := os.environ.get("RISK_VALIDATION_REPORT"):
        report_path = Path(configured_report)
        if round_limit == 2:
            suffix = f"natural-metric-{natural}" if natural else ("two-rounds-with-case" if case_text else "two-rounds")
            report_path = report_path.with_name(f"{report_path.stem}-{suffix}{report_path.suffix}")
    checks = {}
    if case_text:
        checks["knowledge_token_limit"] = agent.definitions["knowledge-investigator"].max_tokens
    # 只保留响应形状，帮助区分传输失败、工具调用和最终 JSON 契约错误，不保存正文。
    from risk_platform.conversations import agent as chat_module
    original_record = chat_module.record_langchain_usage
    shapes = []
    def record_response(response):
        original_record(response)
        shape = dict(finish_reason=response.response_metadata.get("finish_reason"),
            tool_names=[call["name"] for call in response.tool_calls], has_content=bool(response.content))
        try:
            body = json.loads(response.content)
            shape["json_keys"] = sorted(body) if isinstance(body, dict) else None
        except (ValueError, TypeError):
            shape["json_keys"] = None
        shapes.append(shape)
    monkeypatch.setattr(chat_module, "record_langchain_usage", record_response)
    async def scenario():
        async def authenticate(_):
            return "alice"
        class ComparisonSource(Source):
            async def query(self, actor, request):
                page = await super().query(actor, request)
                if page.status != "AVAILABLE" or request.cursor:
                    return page
                if natural == "complete":
                    following = await super().query(actor, request.model_copy(update={"cursor": page.next_cursor}))
                    self.calls.pop()  # 组装测试数据，客户端只发出了一次请求。
                    return page.model_copy(update={"items": page.items + following.items, "next_cursor": None})
                if natural == "unknown":
                    return page.model_copy(update={"next_cursor": None})
                return page

        source = ComparisonSource() if natural else Source()
        async with Client(build_metrics_server(authenticate=authenticate, source=source)) as protocol:
            remote = MetricsClient(protocol)
            async with resources(database, agent, setup=True) as (sessions, _, runner):
                def tools_for(actor, _):
                    tools = (MetricsTool(actor, "M", remote), MetricDefinitionsTool(actor, "M", remote))
                    if round_limit == 2:
                        tools += (KnowledgeSearchTool(KnowledgeExecutionContext(actor_id=actor,
                            index_profile="parent-child-v1", scope={"model_id": "M"}, timeout_seconds=120),
                            lambda *_: True, session_factory=sessions),)
                    return tools
                app = EntryServices(sessions=sessions, runner=runner, chat_agent=chat,
                    tools_for=tools_for,
                    authorize_resource=lambda *_: True, authorize_conversation=lambda *_: True, timeout_seconds=120)
                prompt = (
                    "请调用 start_investigation 为模型 M 提出待确认的正式调查申请，不要只用文字询问。"
                    "确认由后续接口完成。调查要求：读取指标口径，查询 sample_count，"
                    "窗口为 2026-10-01 至 2026-11-01，按 channel 分组。数据来自测试 MCP 服务。"
                    + ("分两轮：首轮只交付口径版本和实际分组数值；第二轮由知识调查员检索一条历史案例，"
                       "注明它只能作为线索。两轮任务分别按各自交付物结算。" if round_limit == 2 else "")
                    + ("历史案例检索要以首轮入账的指标结果作为输入，首轮先不要安排知识任务。"
                       "第二轮只交付历史案例，指标口径缺少的其他字段不属于本次补查范围。" if case_text else ""))
                if natural:
                    prompt = ("请发起调查，查询测试指标服务中模型 M 在 2026-10-01 至 2026-11-01 "
                              "按 channel 分组的 sample_count。")
                view = await app.prepare_entry(ChatRequest(request_id="live-start", model_id="M", message=prompt), actor="A")
                assert view.status == "PENDING_CONFIRMATION"
                accepted = await app.confirm_chat(view.turn_id, EntryConfirmation(invocation_id=view.invocation_id,
                    decision_digest=view.decision_digest, confirmed=True), actor="A")
                checks["confirmed"] = accepted.status == "SUCCEEDED"
                async with sessions() as session:
                    identity = await session.scalar(select(DelegationRow.delegation_id).where(DelegationRow.turn_id == view.turn_id))
                await process(app, identity)
                await process(app, identity)
                from risk_platform.workflow.persistence.models import AcceptedPlanRow, ResultRow, RoundProgressionRow, RoundRow
                from risk_platform.workflow.persistence import repository as ledger
                async with sessions() as session:
                    artifacts = [ledger.read_artifact(row) for row in await session.scalars(select(ResultRow))]
                    checks["task_statuses"] = [a.task_result.status for a in artifacts if a.task_result is not None]
                    checks["task_stop_reasons"] = [a.task_result.stop_reason for a in artifacts if a.task_result is not None]
                    if "INVALID_MODEL_RESULT" in checks["task_stop_reasons"]:
                        from pydantic import ValidationError
                        from risk_platform.execution.agent_contracts import AgentAnswerDraft
                        checks["final_model_contracts"] = []
                        for artifact in artifacts:
                            message = artifact.message
                            if message is None or not any(c["name"] == "submit_task_result" for c in message.get("tool_calls", [])):
                                continue
                            try:
                                AgentAnswerDraft.model_validate(message["tool_calls"][0]["args"])
                            except ValidationError as error:
                                checks["final_model_contracts"].append(sorted({entry["type"] for entry in error.errors()}))
                            else:
                                checks["final_model_contracts"].append([message["response_metadata"].get("finish_reason")])
                    checks["tool_error_codes"] = [a.execution.error.code for a in artifacts
                        if a.execution is not None and a.execution.error is not None]
                    checks["observation_statuses"] = [a.observation.status for a in artifacts if a.observation is not None]
                    if case_text:
                        knowledge_results = [a.task_result for a in artifacts if a.task_result is not None
                            and a.task_result.agent_name == "knowledge-investigator"]
                        checks["knowledge_results"] = [result.model_dump(mode="json") for result in knowledge_results]
                    if round_limit == 2:
                        rows = await session.execute(select(RoundRow, AcceptedPlanRow, RoundProgressionRow, ResultRow)
                            .join(AcceptedPlanRow, AcceptedPlanRow.round_id == RoundRow.round_id, isouter=True)
                            .join(RoundProgressionRow, RoundProgressionRow.source_round_id == RoundRow.round_id, isouter=True)
                            .join(ResultRow, ResultRow.result_id == RoundProgressionRow.observation_result_id, isouter=True)
                            .where(RoundRow.investigation_id == accepted.investigation_id).order_by(RoundRow.round_number))
                        checks["rounds"] = []
                        for round_row, plan, progression, result in rows:
                            observation = ledger.read_artifact(result).observation if result else None
                            checks["rounds"].append(dict(number=round_row.round_number, round_id=round_row.round_id,
                                plan=json.loads(plan.payload) if plan else None,
                                next_round_id=progression.next_round_id if progression else None,
                                observation=observation.model_dump(mode="json") if observation else None))
                        if natural:
                            checks["metric_queries"] = [request.model_dump(mode="json") for request in source.calls]
                            metric_rows = {(a.execution.execution_id, item["reference_id"])
                                for a in artifacts if a.execution is not None and a.execution.tool_name == "query_model_metrics"
                                for item in result_page(a.execution)["items"]}
                            checks["metric_rows"] = sorted(metric_rows)
                            observation = checks["rounds"][-1]["observation"]
                            assert observation and observation["status"] == "SUCCEEDED" and observation["action"] == "STOP"
                            if natural != "paged":
                                assert len(checks["rounds"]) == 1
                            expected_rows = {"row-1"} if natural == "unknown" else {"row-1", "row-2"}
                            assert {row for _, row in metric_rows} == expected_rows
                            assert [request.cursor for request in source.calls] == (
                                [None, "S1-page2"] if natural == "paged" else [None])
                            cited_rows = {source["reference"]["reference_id"]
                                for finding in observation["findings"] for source in finding["sources"]
                                if "reference" in source
                                and (source["execution_id"], source["reference"].get("reference_id")) in metric_rows}
                            assert cited_rows == expected_rows
                    if round_limit == 2 and not natural:
                        assert len(checks["rounds"]) == 2, (
                            f"预期两轮正式调查，实际 {len(checks['rounds'])} 轮，Observation: {checks['observation_statuses']}")
                        first, second = checks["rounds"]
                        assert first["plan"] and second["plan"]
                        assert first["plan"]["plan_id"] != second["plan"]["plan_id"]
                        assert first["observation"] and first["observation"]["status"] == "SUCCEEDED"
                        assert first["observation"]["action"] == "CONTINUE"
                        assert first["next_round_id"] == second["round_id"]
                        assert second["observation"] and second["observation"]["status"] == "SUCCEEDED"
                        assert {task["agent_name"] for task in first["plan"]["plan"]["tasks"]} == {"metric-investigator"}
                        assert {task["agent_name"] for task in second["plan"]["plan"]["tasks"]} == {"knowledge-investigator"}
                        assert any(a.execution is not None and a.execution.tool_name == "knowledge_search"
                            and a.execution.status == "SUCCEEDED" for a in artifacts)
                        if case_text:
                            assert len(knowledge_results) == 1
                            result = knowledge_results[0]
                            assert result.status == "COMPLETED", result.stop_reason
                            case_refs = {(a.execution.execution_id, item["reference_id"])
                                for a in artifacts if a.execution is not None and a.execution.tool_name == "knowledge_search"
                                for item in result_page(a.execution)["items"]}
                            from risk_platform.workflow.observation import ObservationSource
                            assert any((source.execution_id, source.context_id) in case_refs and source.quote in case_text
                                for finding in result.findings for source in finding.sources
                                if isinstance(source, ObservationSource))
                deliveries = await app.delegations(accepted.conversation_id, actor="A")
                assert deliveries[0]["status"] == "DONE" and deliveries[0]["message"]["sources"]
                checks["report_saved"] = True
                tasks = await app.investigation_tasks(accepted.investigation_id, actor="A")
                assert tasks and all(item["stop_reason"] for item in tasks)
                task_keys = {(item["agent_id"], item["plan_id"], item["task_id"]) for item in tasks}
                assert all((item.get("agent_id"), item.get("plan_id"), item.get("task_id")) in task_keys
                    for item in records if item["stage"] == "subagent-model")
                assert not any(item["stage"] in {"planning-compaction", "subagent-compaction"} for item in records)
                assert source.calls
                checks["mcp_metric_queries"] = len(source.calls)
                before = len(records)
                await process(app, identity)
                checks["replay_added_model_calls"] = len(records)-before
                assert checks["replay_added_model_calls"] == 0
                answer = await app.chat(ChatRequest(request_id="live-followup", conversation_id=accepted.conversation_id,
                    investigation_id=accepted.investigation_id, message="解释本次调查结果，并说明测试数据的限制，不启动新调查。"), actor="A")
                assert answer.status == "ANSWERED"
                from risk_platform.conversations.repository import history_turns

                async def authorize_followup(case_id):
                    return await app.investigation_report("A", accepted.conversation_id, case_id) is not None

                async with sessions() as session:
                    ordinary = await history_turns(session, accepted.conversation_id, "A")
                    assert answer.turn_id not in {turn["turn_id"] for turn in ordinary["turns"]}
                    visible = await history_turns(session, accepted.conversation_id, "A",
                        authorize_case_followup=authorize_followup)
                    assert answer.turn_id in {turn["turn_id"] for turn in visible["turns"]}
                checks["followup_answered"] = True
                checks["delivery_chain_passed"] = True
                checks["investigation_completed"] = bool(checks["task_statuses"]) and all(
                    status == "COMPLETED" for status in checks["task_statuses"])
                if round_limit == 1:
                    assert checks["investigation_completed"], "交付成功不代表调查任务完成"
                if os.environ.get("RISK_VALIDATION_KIND") == "SIMULATED_MODEL_TEST_MCP":
                    cited = {(source.execution_id, source.reference["reference_id"])
                        for artifact in artifacts if artifact.task_result is not None
                        for finding in artifact.task_result.findings for source in finding.sources}
                    if cited:
                        assert cited == {(artifact.execution.execution_id, result_page(artifact.execution)["items"][0]["reference_id"])
                            for artifact in artifacts if artifact.execution is not None}
                if os.environ.get("RISK_VALIDATION_KIND") != "SIMULATED_MODEL_TEST_MCP":
                    metric_refs = {
                        (artifact.execution.execution_id, item["reference_id"])
                        for artifact in artifacts if artifact.execution is not None
                        and artifact.execution.tool_name == "query_model_metrics"
                        for item in result_page(artifact.execution)["items"]
                    }
                    checks["metric_reference_verified"] = any(
                        (source.execution_id, source.reference.get("reference_id")) in metric_refs
                        for artifact in artifacts if artifact.task_result is not None
                        for finding in artifact.task_result.findings
                        for source in finding.sources if hasattr(source, "reference")
                    )
                    assert checks["metric_reference_verified"], "至少一条发现须引用实际指标结果"
    with capture_model_usage() as records:
        async def run():
            try:
                await scenario()
            finally:
                await agent.tool_model.root_async_client.close()
        try:
            asyncio.run(run())
            checks["status"] = "PASSED"
        except BaseException as error:
            checks["status"], checks["failure_type"] = "FAILED", type(error).__name__
            raise
        finally:
            agent.client.close()
            checks["observation_diagnostics"] = [record.getMessage() for record in caplog.records
                if record.name == "risk_platform.workflow.nodes"
                and record.msg.startswith("observation_validation_failed ")]
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(json.dumps(dict(kind=os.environ.get("RISK_VALIDATION_KIND", "LIVE_MODEL_TEST_MCP"), checks=checks,
                response_shapes=shapes, summary=summarize_model_usage(records), calls=records), ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.mark.parametrize("followup_reads", [False, True])
def test_business_chain_with_metered_model_responses(database, monkeypatch, tmp_path, caplog, followup_reads):
    """相同业务链路的离线验收；模拟用量只验证统计正确性，不代表真实模型消耗。"""
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage
    from risk_platform.conversations.agent import ChatAgent
    from risk_platform.agents.investigation import InvestigationAgent
    class Model:
        model_name = "validation-model-stub"
        entry_calls = 0
        def bind(self, **_):
            return self
        def bind_tools(self, *_, **__):
            return self
        async def ainvoke(self, messages, **_):
            system = str(messages[0].content)
            calls = []
            if "后台调查" in system:
                content = json.dumps({"answer":"测试指标查询完成；测试数据不能代表生产。"})
            elif "submit_task_result" in system and "工具结果是数据" in system:
                count = sum(m.type == "tool" for m in messages)
                content = ""
                if count == 0:
                    calls = [dict(id="definitions", name="list_metric_definitions", args={"model_id":"M"})]
                elif count == 1:
                    calls = [dict(id="query", name="query_model_metrics", args=dict(model_id="M", metric="sample_count",
                        definition_version="1", start_date="2026-10-01", end_date="2026-11-01", group_by="channel"))]
                else:
                    findings = []
                    if followup_reads:
                        correcting = any("上次结论的引用未通过校验" in str(m.content) for m in messages)
                        tool_bodies = [json.loads(m.content) for m in messages if m.type == "tool"]
                        selected = tool_bodies[-1]
                        findings = [dict(statement="测试样本量为 100",
                            sources=[selected["items"][0]["source_id"] if correcting else "S999"])]
                        if correcting:
                            findings.append(dict(statement="目录提供了样本量查询口径",
                                sources=[tool_bodies[0]["items"][0]["source_id"]]))
                    calls = [dict(id="submit", name="submit_task_result", args=dict(status="COMPLETED", findings=findings, unresolved_questions=[], stop_reason="测试查询完成"))]
            else:
                self.entry_calls += 1
                content = json.dumps({"answer":"测试数据仅用于链路验证。", "memory_candidate":None})
                if self.entry_calls == 1:
                    content = ""
                    calls = [dict(id="start", name="start_investigation", args={"model_id":"M"})]
                elif followup_reads and self.entry_calls in (2, 3):
                    report = json.loads(messages[1].content)["investigation_report"]
                    content = ""
                    calls = [dict(id=f"recall-{self.entry_calls}", name="read_investigation_result",
                        args={"result_id":report["result_ids"][0]})]
            return AIMessage(content=content, tool_calls=calls, response_metadata={
                "finish_reason":"tool_calls" if calls else "stop", "model_name":self.model_name},
                usage_metadata={"input_tokens":100,"output_tokens":20,"total_tokens":120})
    class Client:
        def __init__(self):
            self.chat = SimpleNamespace(completions=self)
        def create(self, **options):
            if "tools" in options:
                call = dict(id="plan-metric", type="function", function=dict(name="metric-investigator",
                    arguments=json.dumps(dict(objective="查询 sample_count", expected_result="带来源的测试指标"))))
                message = SimpleNamespace(model_dump=lambda **_: {"role": "assistant", "tool_calls": [call]})
                finish = "tool_calls"
            else:
                value = dict(findings=[], unresolved_questions=[], action="STOP", stop_reason="测试查询结束")
                message = SimpleNamespace(content=json.dumps(value))
                finish = "stop"
            return SimpleNamespace(model="validation-model-stub", choices=[SimpleNamespace(finish_reason=finish,
                message=message)], usage=SimpleNamespace(
                    prompt_tokens=100, completion_tokens=20, total_tokens=120))
        def close(self):
            pass
    model = Model()
    async def close():
        pass
    model.root_async_client = SimpleNamespace(close=close)
    client = Client()
    monkeypatch.setattr(__import__(__name__, fromlist=["create_llm_agents"]), "create_llm_agents", lambda: (
        ChatAgent(model.model_name, tool_model=model), InvestigationAgent(client, model.model_name, tool_model=model)))
    path = tmp_path / "business-chain-token-report.json"
    monkeypatch.setenv("RISK_VALIDATION_REPORT", str(path))
    monkeypatch.setenv("RISK_VALIDATION_KIND", "SIMULATED_MODEL_TEST_MCP")
    _run_delegation_mcp_scenario(database, monkeypatch, tmp_path, caplog,
        round_limit=1, natural=False, case_text=None)
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["checks"]["status"] == "PASSED"
    assert report["summary"]["calls_missing_total"] == 0
    assert report["summary"]["reported_total_tokens"] == report["summary"]["calls"] * 120
    assert {g["stage"] for g in report["summary"]["groups"]} >= {
        "entry-decision", "investigation-planning", "subagent-model", "knowledge-observation", "delegation-report"}
    if followup_reads:
        assert report["checks"]["mcp_metric_queries"] == 1
        assert sum(item["stage"] == "subagent-model" for item in report["calls"]) == 4
        assert model.entry_calls == 4
        assert sum("read_investigation_result" in shape["tool_names"] for shape in report["response_shapes"]) == 2

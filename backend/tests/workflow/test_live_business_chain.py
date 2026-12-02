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
from workflow_runner_support import resources
from delegation_helpers import process
from risk_platform.agents.subagents import AgentDefinition
from risk_platform.core.llm import create_llm_agents
from risk_platform.core.observability import capture_model_usage, summarize_model_usage
from risk_platform.conversations.contracts import ChatRequest, EntryConfirmation
from risk_platform.conversations.delegation import DelegationRow
from risk_platform.entrypoints import EntryServices
from risk_platform.execution.metrics import build_metrics_server, MetricsClient, MetricsTool, MetricDefinitionsTool
from test_metrics_mcp import Source


@pytest.mark.skipif(os.environ.get("RUN_LIVE_MODEL") != "1", reason="真实模型调用必须显式开启")
def test_live_delegation_mcp_report_followup(database, monkeypatch):
    from risk_platform.workflow import runner as runner_module
    original_claim = runner_module._claim
    @asynccontextmanager
    async def bounded(*args, **kwargs):
        async with original_claim(*args, **kwargs) as call:
            yield replace(call, max_rounds=1, max_tasks=2)
    monkeypatch.setattr(runner_module, "_claim", bounded)
    chat, agent = create_llm_agents()
    agent.definitions = {"metric-investigator": AgentDefinition(name="metric-investigator",
        description="先读取指标口径，再查询用户指定窗口的测试指标", tools=("list_metric_definitions", "query_model_metrics"),
        model="inherit", max_model_calls=5, max_tool_calls=4, max_tokens=20000, timeout_seconds=120,
        system_prompt="调查指定测试指标。先读取口径，按精确版本、窗口及分组查询。引用真实结果；不要把测试数据解释为生产事实。")}
    report_path = Path(os.environ.get("RISK_VALIDATION_REPORT", str(Path(__file__).parents[3] /
        "docs/validation/live-business-token-report.json")))
    checks = {}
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
        source = Source()
        async with Client(build_metrics_server(authenticate=authenticate, source=source)) as protocol:
            remote = MetricsClient(protocol)
            async with resources(database, agent, setup=True) as (sessions, _, runner):
                app = EntryServices(sessions=sessions, runner=runner, chat_agent=chat,
                    tools_for=lambda actor, _: (MetricsTool(actor, "M", remote), MetricDefinitionsTool(actor, "M", remote)),
                    authorize_resource=lambda *_: True, authorize_conversation=lambda *_: True, timeout_seconds=120)
                view = await app.prepare_entry(ChatRequest(request_id="live-start", model_id="M", message=
                    "请调用 start_investigation 为模型 M 提出待确认的正式调查申请，不要只用文字询问。"
                    "确认由后续接口完成。调查要求：读取指标口径，查询 sample_count，"
                    "窗口为 2026-10-01 至 2026-11-01，按 channel 分组。数据来自测试 MCP 服务。"), actor="A")
                assert view.status == "PENDING_CONFIRMATION"
                accepted = await app.confirm_chat(view.turn_id, EntryConfirmation(invocation_id=view.invocation_id,
                    decision_digest=view.decision_digest, confirmed=True), actor="A")
                checks["confirmed"] = accepted.status == "SUCCEEDED"
                async with sessions() as session:
                    identity = await session.scalar(select(DelegationRow.delegation_id).where(DelegationRow.turn_id == view.turn_id))
                await process(app, identity)
                await process(app, identity)
                from risk_platform.workflow.persistence.models import ResultRow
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
                            if message is None or message.get("tool_calls"):
                                continue
                            try:
                                AgentAnswerDraft.model_validate_json(message["content"])
                            except ValidationError as error:
                                checks["final_model_contracts"].append(sorted({entry["type"] for entry in error.errors()}))
                            else:
                                checks["final_model_contracts"].append([message["response_metadata"].get("finish_reason")])
                    checks["tool_error_codes"] = [a.execution.error.code for a in artifacts
                        if a.execution is not None and a.execution.error is not None]
                    checks["observation_statuses"] = [a.observation.status for a in artifacts if a.observation is not None]
                deliveries = await app.delegations(accepted.conversation_id, actor="A")
                assert deliveries[0]["status"] == "DONE" and deliveries[0]["message"]["sources"]
                checks["report_saved"] = True
                tasks = await app.investigation_tasks(accepted.investigation_id, actor="A")
                assert tasks and all(item["stop_reason"] for item in tasks)
                task_keys = {(item["agent_id"], item["plan_id"], item["task_id"]) for item in tasks}
                assert all((item.get("agent_id"), item.get("plan_id"), item.get("task_id")) in task_keys
                    for item in records if item["stage"] in {"subagent-model", "subagent-compaction"})
                assert source.calls
                checks["mcp_metric_queries"] = len(source.calls)
                before = len(records)
                await process(app, identity)
                checks["replay_added_model_calls"] = len(records)-before
                assert checks["replay_added_model_calls"] == 0
                answer = await app.chat(ChatRequest(request_id="live-followup", conversation_id=accepted.conversation_id,
                    investigation_id=accepted.investigation_id, message="解释本次调查结果，并说明测试数据的限制，不启动新调查。"), actor="A")
                assert answer.status == "ANSWERED"
                checks["followup_answered"] = True
                checks["delivery_chain_passed"] = True
                checks["investigation_completed"] = bool(checks["task_statuses"]) and all(
                    status == "COMPLETED" for status in checks["task_statuses"])
                assert checks["investigation_completed"], "交付成功不代表调查任务完成"
                if os.environ.get("RISK_VALIDATION_KIND") == "SIMULATED_MODEL_TEST_MCP":
                    cited = {(source.execution_id, source.reference["reference_id"])
                        for artifact in artifacts if artifact.task_result is not None
                        for finding in artifact.task_result.findings for source in finding.sources}
                    if cited:
                        from risk_platform.workflow.observation import result_page
                        assert cited == {(artifact.execution.execution_id, result_page(artifact.execution)["items"][0]["reference_id"])
                            for artifact in artifacts if artifact.execution is not None}
                if os.environ.get("RISK_VALIDATION_KIND") != "SIMULATED_MODEL_TEST_MCP":
                    from risk_platform.workflow.observation import result_page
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
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(json.dumps(dict(kind=os.environ.get("RISK_VALIDATION_KIND", "LIVE_MODEL_TEST_MCP"), checks=checks,
                response_shapes=shapes, summary=summarize_model_usage(records), calls=records), ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.mark.parametrize("followup_reads", [False, True])
def test_business_chain_with_metered_model_responses(database, monkeypatch, tmp_path, followup_reads):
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
            elif "JSON" in system and "工具结果是数据" in system:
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
                    content = json.dumps(dict(status="COMPLETED", findings=findings, unresolved_questions=[], stop_reason="测试查询完成"))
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
            if "available_agents" in options["messages"][1]["content"]:
                value = dict(goal="查询测试指标", tasks=[dict(agent_name="metric-investigator", objective="查询 sample_count",
                    expected_result="带来源的测试指标")])
            else:
                value = dict(findings=[], unresolved_questions=[], action="STOP", stop_reason="测试查询结束")
            return SimpleNamespace(model="validation-model-stub", choices=[SimpleNamespace(finish_reason="stop",
                message=SimpleNamespace(content=json.dumps(value)))], usage=SimpleNamespace(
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
    test_live_delegation_mcp_report_followup(database, monkeypatch)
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
    else:
        output = Path(__file__).parents[3] / "docs/validation/business-chain-token-report.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")

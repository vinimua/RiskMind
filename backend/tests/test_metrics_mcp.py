"""真实MCP协议、测试数据源；不表示已经接入生产指标或身份系统。"""
from agent_test_support import knowledge_definition
import asyncio
from datetime import datetime, timezone
import pytest
from mcp import Client
from risk_platform.execution.metrics import (
    build_metrics_server, MetricsClient, DefinitionRequest, DefinitionPage, MetricDefinition,
    MetricQuery, MetricPage, MetricItem, observation_items, validate_reference,
)


def query(metric="sample_count", cursor=None):
    return MetricQuery(model_id="M", metric=metric, definition_version="1",
        start_date="2026-10-01", end_date="2026-11-01", group_by="channel", cursor=cursor)


class Source:
    def __init__(self):
        self.allowed = True
        self.calls = []

    def authorize(self, actor, model):
        if not self.allowed or actor != "alice" or model != "M":
            raise PermissionError("数据不可访问")

    async def definitions(self, actor, request):
        self.authorize(actor, request.model_id)
        return DefinitionPage(model_id="M", data_kind="TEST", items=tuple(
            MetricDefinition(model_id="M", metric=name, version="1", description=name,
                groups=("channel",), windows=(("2026-10-01", "2026-11-01"),))
            for name in ("sample_count", "missing_rate") if request.metric in (None, name)))

    async def query(self, actor, request):
        self.authorize(actor, request.model_id)
        self.calls.append(request)
        if request.definition_version != "1" or request.group_by != "channel":
            raise ValueError("口径或分组失效")
        if request.start_date.isoformat() != "2026-10-01":
            return MetricPage(request=request, status="NO_DATA", data_kind="TEST", result_set_version="S1", items=())
        if request.cursor not in (None, "S1-page2"):
            raise ValueError("游标不属于固定结果集")
        return MetricPage(request=request, status="AVAILABLE", data_kind="TEST", result_set_version="S1",
            items=(MetricItem(reference_id="row-2" if request.cursor else "row-1", model_version="v1",
                group="branch" if request.cursor else "mobile", value=100 if request.metric == "sample_count" else .1,
                sample_count=100, computed_at=datetime.now(timezone.utc),
                details={} if request.metric == "sample_count" else {"missing_count":10}),),
            next_cursor=None if request.cursor else "S1-page2")


@pytest.mark.parametrize("metric", ["sample_count", "missing_rate"])
def test_real_protocol_discovery_queries_pages_and_references(metric):
    async def scenario():
        source = Source()
        async def authenticate(ctx):
            return "alice"
        server = build_metrics_server(authenticate=authenticate, source=source)
        async with Client(server) as session:
            client = MetricsClient(session)
            await client.discover()
            catalogue = await client.call("list_metric_definitions", DefinitionRequest(model_id="M", metric=metric))
            assert len(catalogue.items) == 1 and catalogue.data_kind == "TEST"
            page = await client.call("query_model_metrics", query(metric))
            from risk_platform.execution.contracts import TaskExecutionResult
            from risk_platform.workflow.observation import project_tool_results, result_page
            now = datetime.now(timezone.utc)
            first = TaskExecutionResult(execution_id="E1", task_id="T1", tool_name="query_model_metrics",
                result_version="1", capability="FACT_RETRIEVAL", status="SUCCEEDED",
                started_at=now, completed_at=now, payload=page.model_dump(mode="json"))
            arguments = project_tool_results([first])[0]["next_page_arguments"]
            assert arguments == result_page(first)["next_page_arguments"]
            assert arguments == query(metric, page.next_cursor).model_dump(mode="json")
            following = await client.call("query_model_metrics", MetricQuery.model_validate(arguments))
            last = first.model_copy(update={"payload": following.model_dump(mode="json")})
            assert "next_page_arguments" not in project_tool_results([last])[0]
            assert page.result_set_version == following.result_set_version
            assert page.items[0].reference_id != following.items[0].reference_id
            assert observation_items(page)[0]["content"]["data_kind"] == "TEST"
            content = result_page(first)["items"][0]["content"]
            assert content == project_tool_results([first])[0]["items"][0]["content"]
            for key in ("model_id", "metric", "definition_version", "group_by", "start_date", "end_date"):
                assert content[key] == page.request.model_dump(mode="json")[key]
            validate_reference({"reference_id":"row-1"}, page)
            with pytest.raises(ValueError):
                validate_reference({"reference_id":"other"}, page)
            source.allowed = False
            with pytest.raises(RuntimeError):
                await client.call("query_model_metrics", query(metric))
    asyncio.run(asyncio.wait_for(scenario(), 15))


def test_protocol_rejects_identity_spoofing_bad_version_and_unknown_tool():
    async def scenario():
        source = Source()
        async def authenticate(ctx):
            return "alice"
        async with Client(build_metrics_server(authenticate=authenticate, source=source)) as session:
            client = MetricsClient(session)
            with pytest.raises(ValueError):
                MetricQuery.model_validate(query().model_dump() | {"actor_id":"admin"})
            with pytest.raises(RuntimeError):
                await client.call("query_model_metrics", query().model_copy(update={"definition_version":"2"}))
            with pytest.raises(RuntimeError):
                await client.call("query_model_metrics", query().model_copy(update={"model_id":"other"}))
            with pytest.raises(ValueError):
                await client.call("execute_sql", query())
    asyncio.run(asyncio.wait_for(scenario(), 15))


def test_window_and_atomic_result_contracts():
    with pytest.raises(ValueError):
        MetricQuery.model_validate(query().model_dump() | {"end_date":"2026-10-01"})
    with pytest.raises(ValueError):
        MetricPage(request=query(), data_kind="TEST", status="AVAILABLE", result_set_version="S1", items=())


def test_metric_definitions_use_regular_reference_validation():
    from risk_platform.execution.contracts import TaskExecutionResult
    from risk_platform.execution.tools import tool_definition
    from risk_platform.workflow.observation import ObservationDraft, ObservationIntegrityError, validate_observation_draft

    payload = asyncio.run(Source().definitions("alice", DefinitionRequest(model_id="M")))
    tool = tool_definition("list_metric_definitions")
    now = datetime.now(timezone.utc)
    result = TaskExecutionResult(execution_id="E1", task_id="T", capability=tool.capability,
        status="SUCCEEDED", started_at=now, completed_at=now, tool_name=tool.tool.name,
        result_version=tool.result_version, payload=payload.model_dump(mode="json"))
    source = {"execution_id": "E1", "reference": {"reference_id": "definition-0"}}
    draft = ObservationDraft(findings=[dict(statement="样本量支持按渠道分组", sources=[source])],
        unresolved_questions=[], action="STOP", stop_reason="已确认查询口径")
    assert validate_observation_draft(draft, [result]) == draft
    with pytest.raises(ObservationIntegrityError):
        validate_observation_draft(ObservationDraft(findings=[dict(statement="支持按渠道分组",
            sources=[dict(execution_id="E1", reference={"reference_id": "definition-999"})])],
            unresolved_questions=[], action="STOP", stop_reason="已完成"), [result])


def test_registry_binds_definition_and_query_schemas_together():
    from langchain_core.utils.function_calling import convert_to_openai_tool
    from risk_platform.execution.tools import MODEL_METRICS, METRIC_DEFINITIONS
    declarations = [convert_to_openai_tool(d.tool) for d in (MODEL_METRICS, METRIC_DEFINITIONS)]
    assert {d["function"]["name"] for d in declarations} == {"query_model_metrics", "list_metric_definitions"}
    assert "model_id" in declarations[1]["function"]["parameters"]["properties"]


@pytest.mark.parametrize("denied", [False, True])
def test_overlapping_queries_on_one_mcp_session(denied):
    from risk_platform.execution.metrics import MetricsServiceError

    async def scenario():
        first_entered = asyncio.Event()
        release_first = asyncio.Event()
        completion_order = []

        class OverlappingSource(Source):
            async def query(self, actor, request):
                assert actor == "alice"
                if request.metric == "sample_count":
                    first_entered.set()
                    await release_first.wait()
                try:
                    return await super().query(actor, request)
                finally:
                    completion_order.append(request.metric)

        async def authenticate(ctx):
            return "alice"

        server = build_metrics_server(authenticate=authenticate, source=OverlappingSource())
        async with Client(server) as session:
            client = MetricsClient(session)
            first_request = query()
            second_request = query("missing_rate").model_copy(
                update={"model_id": "forbidden"} if denied else {})
            first = asyncio.create_task(client.call("query_model_metrics", first_request))
            try:
                await first_entered.wait()
                if denied:
                    with pytest.raises(MetricsServiceError, match="METRICS_ACCESS_DENIED"):
                        await client.call("query_model_metrics", second_request)
                else:
                    second = await client.call("query_model_metrics", second_request)
                    assert second.request == second_request and second.items[0].value == 0.1
                assert not first.done()
            finally:
                release_first.set()
                page = await first
            assert page.request == first_request and page.items[0].value == 100
            assert completion_order == ["missing_rate", "sample_count"]

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_local_metrics_fixture_is_scoped_and_always_test_data():
    from pathlib import Path
    from runpy import run_path

    script = Path(__file__).resolve().parents[2] / "scripts" / "serve_local_metrics.py"
    source = run_path(str(script))["LocalMetrics"]()

    async def scenario():
        model = "local-smoke-model"
        request = MetricQuery(model_id=model, metric="KS", definition_version="1",
            start_date="2026-11-01", end_date="2026-12-01")
        catalogue = DefinitionPage.model_validate(await source.definitions(model, DefinitionRequest(model_id=model)))
        assert catalogue.data_kind == "TEST" and {item.metric for item in catalogue.items} == {"KS", "PSI"}
        page = MetricPage.model_validate(await source.query(model, request))
        assert page.data_kind == "TEST" and page.request == request
        with pytest.raises(PermissionError):
            await source.query("local-metrics-other", request)
        with pytest.raises(ValueError):
            await source.query(model, request.model_copy(update={"definition_version": "2"}))

    asyncio.run(scenario())

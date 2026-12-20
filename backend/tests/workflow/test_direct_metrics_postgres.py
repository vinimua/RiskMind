"""Exercise direct SQL reads through the investigation workflow with TEST metrics."""
import asyncio
from datetime import datetime, timezone

import pytest

from postgres_support import database, pytestmark
from test_subagent_execution_postgres import Planner, seed
from workflow_runner_support import resources
from risk_platform.entrypoints import EntryServices
from risk_platform.execution.metrics import MetricPage, MetricsServiceError
from risk_platform.workflow.invocation import InvestigationInvocation


def test_direct_postgres_metrics_reaches_report_material(database):
    agent = Planner()
    agent.definitions = {name: definition for name, definition in agent.definitions.items()
                         if "query_model_metrics" in definition.tools}

    async def scenario():
        async with resources(database, agent, setup=True) as (sessions, _, runner):
            runtime, _ = await seed(sessions)
            from dataclasses import replace
            from risk_platform.execution.metrics import MetricsTool, MetricDefinitionsTool, MetricQuery
            from risk_platform.execution.metrics_postgres import PostgresMetricsClient, MetricImport, import_metrics
            batch = MetricImport(batch_id="sql-test-v1", source="synthetic experiment", pages=[
                MetricPage(request=MetricQuery(model_id=model, metric="PSI", definition_version="v1",
                    start_date="2026-11-01", end_date="2026-11-02"), data_kind="TEST",
                    result_set_version="sql-test-v1", status="AVAILABLE", items=[
                        dict(reference_id=f"{model}-psi", model_version="v1", group="all", value=value,
                            sample_count=100, computed_at=datetime(2026, 11, 3, tzinfo=timezone.utc))])
                for model, value in (("M", 0.2), ("OTHER", 0.9))])
            await import_metrics(sessions, batch)
            await import_metrics(sessions, batch)
            with pytest.raises(ValueError, match="different data"):
                await import_metrics(sessions, batch.model_copy(update={"source": "different"}))

            class CountingClient(PostgresMetricsClient):
                queries = 0

                async def call(self, name, request):
                    if name == "query_model_metrics":
                        self.queries += 1
                    return await super().call(name, request)

            client = CountingClient(sessions, "M", data_kind="TEST")
            runtime = replace(runtime, tools=(MetricsTool("A", "M", client), MetricDefinitionsTool("A", "M", client)))
            invocation = InvestigationInvocation(runtime=runtime)
            result = await runner.ainvoke(context=invocation)
            definition, metric = result["task_execution_results"]
            assert definition.status == metric.status == "SUCCEEDED"
            payload = MetricPage.model_validate(metric.payload)
            assert payload.request.model_id == "M" and payload.data_kind == "TEST"
            assert payload.items[0].value == 0.2
            assert await runner.ainvoke(context=invocation) == result and client.queries == 1
            services = EntryServices(sessions=sessions, runner=runner, chat_agent=None,
                tools_for=lambda *_: runtime.tools, authorize_resource=lambda *_: True,
                authorize_conversation=lambda *_: True)
            material = await services.delegation_material("A", "I", "Read PSI", "COMPLETED")
            assert {"list_metric_definitions", "query_model_metrics"} <= {
                item["tool_name"] for item in material.execution_statuses}
            with pytest.raises(MetricsServiceError, match="METRICS_ACCESS_DENIED"):
                await client.call("query_model_metrics", payload.request.model_copy(update={"model_id": "OTHER"}))
            missing = await client.call("query_model_metrics", payload.request.model_copy(update={"definition_version": "missing"}))
            assert missing.status == "NO_DATA" and not missing.items
    asyncio.run(scenario())


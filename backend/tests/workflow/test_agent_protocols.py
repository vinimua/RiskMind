"""当前步骤协议拒绝旧请求产物及跨阶段字段混用。"""
import pytest
import asyncio
from types import SimpleNamespace
from pydantic import ValidationError
from risk_platform.workflow.persistence.business_inputs import AgentOperationInput
from risk_platform.workflow.persistence.recovery_contracts import AgentArtifact
from risk_platform.workflow.persistence import repository as ledger


def test_current_artifact_does_not_accept_retired_query_request():
    with pytest.raises(ValidationError):
        AgentArtifact(query_request={"tool_name":"knowledge_search", "arguments":{}})


@pytest.mark.parametrize("extra", [
    {"tool_name":"knowledge_search"},
    {"candidate_request":{"query":"q"}},
    {"tool_limits":{"knowledge_search":{}}},
    {"execution_refs":["e", "e"]},
])
def test_task_result_input_rejects_tool_configuration_and_duplicate_sources(extra):
    with pytest.raises(ValidationError):
        AgentOperationInput(investigation_id="I", round_id="R", plan_id="P", task_id="T",
            step_id="result", operation_type="AGENT_RESULT", model_name="m", prompt_version="v", **extra)


def test_tool_step_does_not_accept_model_configuration():
    with pytest.raises(ValidationError):
        AgentOperationInput(investigation_id="I", round_id="R", plan_id="P", task_id="T",
            step_id="tool-0", operation_type="TOOL_EXECUTION", tool_name="knowledge_search",
            candidate_request={"query":"q"}, capability="KNOWLEDGE_RETRIEVAL", model_name="m")


@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.parametrize("reader", [ledger.read_operation, ledger.read_artifact])
def test_readers_reject_retired_versions_without_projection(version, reader):
    row = SimpleNamespace(schema_version=version, payload='{"schema_version":'+str(version)+'}', input_digest="0"*64)
    with pytest.raises(ValueError):
        reader(row)


def test_tool_result_requires_explicit_tool_and_contract_version():
    with pytest.raises(ValidationError):
        AgentArtifact(execution={"execution_id":"E", "task_id":"T", "capability":"KNOWLEDGE_RETRIEVAL",
            "status":"FAILED", "started_at":"2026-11-28T00:00:00Z", "completed_at":"2026-11-28T00:00:00Z",
            "error":{"category":"DEPENDENCY", "code":"FAILED", "message":"未执行", "retryable":False}})


def test_legacy_alert_window_is_not_converted_into_current_input():
    from risk_platform.workflow.contracts import InitialPlanningInput
    with pytest.raises(ValidationError):
        InitialPlanningInput(monitoring_alert={"alert_id":"A", "model_id":"M", "metric":"PSI",
            "symptom":"变化", "time_window":"last month", "current_value":0.3,
            "reference_value":0.1, "triggered_at":"2026-11-28T00:00:00Z"}, available_capabilities=[])


@pytest.mark.parametrize("version", [1, 2, "3", True])
def test_checkpoint_does_not_accept_retired_or_coerced_version(version):
    from risk_platform.workflow.checkpoints import validate_checkpoint
    with pytest.raises(ledger.LedgerIntegrityError, match="当前检查点协议"):
        asyncio.run(validate_checkpoint({"checkpoint_schema_version":version}, SimpleNamespace(identity="run"),
            sessions=None, runtime=object()))

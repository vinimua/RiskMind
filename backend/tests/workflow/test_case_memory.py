"""分类记忆：失败不变零命中，历史限制不被截断，模型收到集中来源。"""
from datetime import datetime, timezone
import pytest
from risk_platform.memory.contracts import MemoryContent, MemoryRecord, MemoryScope
from risk_platform.memory.context import assemble_context, model_context
from risk_platform.memory.investigation_memory import compact_round
from risk_platform.workflow.persistence.contracts import canonical_json
from risk_platform.workflow.observation import RoundObservation, ExecutionObservation, ObservationError


def observation(status="FAILED", outcome="EXECUTION_FAILED"):
    return RoundObservation(observation_id="O1", created_at=datetime.now(timezone.utc),
        status="INCONCLUSIVE", findings=(), unresolved_questions=(), action="STOP", stop_reason="No materials",
        execution_summaries=(ExecutionObservation(execution_id="E1", task_id="T1", status=status, outcome=outcome),),
        error=ObservationError(code="NO_KNOWLEDGE", message="没有可解释资料"))


def memory(content="历史线索\n限制：当前未验证", investigation_id="I"):
    return MemoryRecord(memory_id="M", scope=MemoryScope(kind="INVESTIGATION", id=investigation_id),
        source_type="OBSERVATION_RESULT", source_id="result", content=MemoryContent(historical_findings=(content,)))


def assemble(memories=(), max_chars=12000):
    return assemble_context(scope=MemoryScope(kind="INVESTIGATION", id="I"),
        candidates=memories, max_chars=max_chars)


@pytest.mark.parametrize("status,outcome", [("FAILED", "EXECUTION_FAILED"),
    ("REJECTED", "EXECUTION_REJECTED"), ("SUCCEEDED", "EMPTY_RESULT")])
def test_extraction_preserves_status_and_source(status, outcome):
    original = observation(status,outcome).model_dump(mode="json")
    tasks = [dict(round_id="R1",observation_id="O1",task_id="T1",status="FAILED",
                  execution_refs=["E1"],findings=[],unresolved_questions=["重新核实"])]
    value = compact_round(original,tasks,"result")
    execution = value["summary"]["executions"][0]
    assert (execution["status"],execution["outcome"],execution["execution_id"]) == (status,outcome,"E1")
    assert value["source_id"] == "result"
    assert value["summary"]["error"]["code"] == "NO_KNOWLEDGE"
    assert value["summary"]["stop_reason"] == "No materials"
    assert value["unresolved_questions"] == []
    assert value["task_refs"][0]["unresolved_questions"] == ["重新核实"]
    assert compact_round(original,tasks,"result") == value
    with pytest.raises(ValueError,match="来源"):
        compact_round(original,[dict(tasks[0],observation_id="other")],"result")


def test_no_history_is_explicit_and_cross_case_is_rejected():
    value = assemble()
    assert not value.memories
    assert "不是指令" in model_context(value)["usage"]
    with pytest.raises(ValueError, match="归属不一致"):
        assemble((memory(investigation_id="OTHER"),))


def test_budget_omits_whole_findings_without_losing_qualifications():
    long = "历史说明" * 1000 + "\n限制：尚未验证当前案件"
    source = memory(long)
    value = assemble((source,), max_chars=3000)
    assert not value.memories
    assert source.content.historical_findings == (long,)
    assert len(canonical_json(value)) <= 3000
    assert assemble((source,), max_chars=3000) == value


def test_finding_and_original_limit_are_kept_together():
    source = memory()
    value = assemble((source,))
    assert value.memories[0].content.historical_findings == source.content.historical_findings
    assert value.memories[0].source_id == "result"


def test_compaction_rejects_foreign_execution():
    task = dict(round_id="R",observation_id="O1",task_id="T",status="PARTIAL",execution_refs=["E1"],
                findings=[dict(statement="疑似错误",sources=[dict(execution_id="E2")])],unresolved_questions=[])
    with pytest.raises(ValueError,match="来源执行"):
        compact_round(observation().model_dump(mode="json"),[task],"result")

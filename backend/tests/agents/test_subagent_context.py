"""上下文投影保留配对和近期正文，引用范围与实际输入一致。"""
import json
import pytest
from langchain_core.messages import AIMessage, ToolMessage
from risk_platform.workflow.subagent_context import (
    mark, compression_prefix, project_context, visible_sources, validate_context, summarize_context,
    summary_request, apply_context,
)


def interaction(index):
    return [mark(AIMessage(content="", tool_calls=[dict(id=str(index), name="search", args={})]), "T", index),
        mark(ToolMessage(tool_call_id=str(index), content=json.dumps(dict(execution_id=f"E{index}",
            items=[dict(reference_id=f"P{index}", content="正文" * 1000)]))), "T", index)]


def test_projection_keeps_pairing_and_recent_result_and_drops_citation_permission():
    messages = interaction(0) + interaction(1)
    projected = project_context(messages, [], 100)
    assert len(projected) == 4
    assert json.loads(projected[1].content)["body_omitted"]
    assert "不得重跑" in json.loads(projected[1].content)["recovery"]
    assert not json.loads(projected[3].content).get("body_omitted")
    assert visible_sources(projected) == {"E1": {"P1"}}
    assert "body_omitted" not in json.loads(messages[1].content)


def test_summary_boundary_never_splits_tool_call_and_result():
    messages = interaction(0) + interaction(1)
    prefix, tail, boundary = compression_prefix(messages)
    assert len(prefix) == len(tail) == 2
    assert boundary == dict(task_id="T", step=0)
    assert tail[0].tool_calls[0]["id"] == tail[1].tool_call_id


def test_invalid_boundary_cannot_be_committed():
    with pytest.raises(ValueError):
        validate_context(dict(kind="compact", summary="摘要", through={}, tokens=1, elapsed=0))


def test_invalid_summary_does_not_advance_boundary_and_keeps_actual_usage():
    class InvalidModel:
        async def ainvoke(self, *args, **kwargs):
            return AIMessage(content="invalid json", response_metadata={"finish_reason":"stop"},
                usage_metadata={"input_tokens":10,"output_tokens":3,"total_tokens":13})
    import asyncio
    context = asyncio.run(summarize_context(InvalidModel(), interaction(0), interaction(1),
        dict(task_id="T", step=0), remaining_tokens=20000, output_tokens=2048, timeout_seconds=2))
    assert context["kind"] == "failed" and context["tokens"] == 13
    assert "through" not in context
    validate_context(context)


def test_escaped_content_is_measured_as_actual_summary_request():
    from risk_platform.core.token_budget import request_tokens, ContextBudgetExceeded
    messages = interaction(0) + interaction(1)
    messages[1].content = json.dumps(dict(execution_id="E", items=[dict(content='\\"' * 5910)]))
    assert request_tokens(messages[:2]) < 24000
    assert request_tokens(summary_request(messages[:2])) > 24000
    with pytest.raises(ContextBudgetExceeded):
        compression_prefix(messages)


def test_oversized_summary_request_returns_known_failure_without_model_call():
    class NoCall:
        async def ainvoke(self, *args, **kwargs):
            raise AssertionError("超限请求不得调用模型")
    prefix = interaction(0)
    prefix[1].content = json.dumps(dict(execution_id="E", items=[dict(content='\\"' * 6000)]))
    import asyncio
    context = asyncio.run(summarize_context(NoCall(), prefix, interaction(1), dict(task_id="T", step=0),
        remaining_tokens=100000, output_tokens=2048, timeout_seconds=1))
    assert context == dict(kind="failed", tokens=0, elapsed=0, reason="COMPACTION_BUDGET_EXHAUSTED")


def test_committed_boundary_is_used_without_selecting_a_new_prefix():
    messages = interaction(0) + interaction(1) + interaction(2)
    context = dict(summary="已处理第一组", through=dict(task_id="T", step=0))
    projected = apply_context(messages, context)
    assert [m.tool_call_id for m in projected if m.type == "tool"] == ["1", "2"]
    assert "已处理第一组" in projected[0].content

"""上下文投影保留配对和近期正文，引用范围与实际输入一致。"""
import json
import pytest
from risk_platform.core.token_budget import request_tokens
from langchain_core.messages import AIMessage, ToolMessage
from risk_platform.workflow.subagent_context import (
    project_context, validate_context, number_sources, source_references,
)


def interaction(index):
    return [AIMessage(content="", tool_calls=[dict(id=str(index), name="search", args={})]),
        ToolMessage(tool_call_id=str(index), content=json.dumps(dict(execution_id=f"E{index}",
            items=[dict(reference_id=f"P{index}", content="正文" * 1000)])))]


def test_projection_keeps_pairing_and_recent_result_and_drops_citation_permission():
    messages = interaction(0) + interaction(1)
    number_sources(messages, {})
    projected = project_context(messages, [], 100)
    assert len(projected) == 4
    assert json.loads(projected[1].content)["body_omitted"]
    assert "不得重跑" in json.loads(projected[1].content)["recovery"]
    assert not json.loads(projected[3].content).get("body_omitted")
    assert set(source_references(projected)) == {"S2"}
    assert "body_omitted" not in json.loads(messages[1].content)


def test_reference_numbers_survive_projection_and_replay():
    original = interaction(0) + interaction(1)
    aliases = {}
    view = list(original)
    number_sources(view, aliases)
    projected = project_context(view, [], 100)
    assert set(source_references(projected)) == {"S2"}
    projected += interaction(0) + interaction(2)
    number_sources(projected, aliases)
    assert source_references(projected) == {
        "S1": {"execution_id": "E0", "reference": {"reference_id": "P0"}},
        "S2": {"execution_id": "E1", "reference": {"reference_id": "P1"}},
        "S3": {"execution_id": "E2", "reference": {"reference_id": "P2"}},
    }
    replay = list(original)
    number_sources(replay, {})
    assert source_references(replay) == {key: source_references(projected)[key] for key in ("S1", "S2")}


def test_source_numbers_include_definition_and_metric_items():
    messages = [
        ToolMessage(tool_call_id="definitions", content=json.dumps(dict(execution_id="D",
            items=[dict(reference_id="definition-0")]))),
        ToolMessage(tool_call_id="query", content=json.dumps(dict(execution_id="Q",
            items=[dict(reference_id="metric-0")]))),
    ]
    number_sources(messages, {})
    assert source_references(messages) == {
        "S1": {"execution_id": "D", "reference": {"reference_id": "definition-0"}},
        "S2": {"execution_id": "Q", "reference": {"reference_id": "metric-0"}},
    }


def test_invalid_boundary_cannot_be_committed():
    with pytest.raises(ValueError):
        validate_context(dict(kind="compact", summary="摘要", through={}, tokens=1, elapsed=0))


def test_old_tool_bodies_are_replaced_only_by_recoverable_references():
    messages = interaction(0) + interaction(1) + interaction(2)
    projected = project_context(messages, [], 100)
    assert [m.type for m in projected] == ["ai", "tool"] * 3
    for i in range(2):
        body = json.loads(projected[2*i+1].content)
        assert body["execution_id"] == f"E{i}" and "items" not in body
    assert projected[-1] == messages[-1]

def test_budget_includes_instructions_tools_and_preserves_largest_whole_page():
    from langchain_core.messages import HumanMessage, SystemMessage
    messages = [SystemMessage(content="调查规则"), HumanMessage(content="核查KS"), *interaction(0)]
    body = dict(execution_id="E0", start_item=3, next_item=None, total_items=7,
        items=[dict(reference_id=f"item-{i}", content=dict(value=i, sample_count=6440,
            data_kind="TEST", details="原始证据"*200)) for i in range(4)])
    messages[-1].content = json.dumps(body, ensure_ascii=False)
    messages.extend(interaction(1))
    number_sources(messages, {})
    tools = [{"description": "业务工具"*300}]
    original = json.loads(messages[3].content)
    full = request_tokens(messages, tools)
    assert project_context(messages, tools, full) == messages
    limit = full - request_tokens([original["items"][0]]) - 100
    short = project_context(messages, tools, limit)
    page = json.loads(short[3].content)
    assert page["items"] == original["items"][:2]
    assert page["next_item"] == 5 and page["omitted_items"] == 2
    assert set(source_references(short)) == {"S1","S2","S5"}
    assert request_tokens(short, tools) <= limit
    assert short[:2] == messages[:2] and short[-2:] == messages[-2:]
    assert json.loads(messages[3].content) == original


def test_latest_parallel_batch_stays_together_even_when_call_ids_repeat():
    first, second = interaction(0), interaction(1)
    batch = AIMessage(content="", tool_calls=[*first[0].tool_calls, *second[0].tool_calls])
    messages = [*interaction(0), batch, first[1], second[1]]
    number_sources(messages, {})
    result = project_context(messages, [], 1)
    assert json.loads(result[1].content)["body_omitted"]
    assert result[2:] == messages[2:]
    assert set(source_references(result)) == {"S1","S2"}


def test_historical_page_can_be_omitted_without_turning_failure_into_empty_result():
    messages = interaction(0)
    body = json.loads(messages[1].content)
    messages[1].content = json.dumps(dict(body, historical=True, start_item=4, next_item=5))
    failure = interaction(1)
    failure[1].content = json.dumps(dict(execution_id="E1", items=[], status="FAILED", error={"code":"TIMEOUT"}))
    messages.extend(failure)
    result = project_context(messages, [], 1)
    page = json.loads(result[1].content)
    assert page["body_omitted"] and page["next_item"] == 4
    assert json.loads(result[-1].content) == json.loads(failure[1].content)


def test_knowledge_keeps_exact_quote_and_origin_when_only_schema_is_removed():
    messages = interaction(0) + interaction(1)
    body = json.loads(messages[1].content)
    source = dict(document_id="D", document_version="V", chunk_id="C")
    body["items"][0]["sources"] = [source]
    body["reference_schema"] = {"description": "工具协议"*500}
    messages[1].content = json.dumps(body, ensure_ascii=False)
    number_sources(messages, {})
    result = project_context(messages, [], request_tokens(messages)-100)
    assert "reference_schema" not in json.loads(result[1].content)
    assert source_references(result)["S1"] == dict(execution_id="E0", context_id="P0",
        source=source, quote=body["items"][0]["content"])

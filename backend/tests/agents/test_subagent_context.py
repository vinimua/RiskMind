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

def test_budget_includes_instructions_tools_and_removes_whole_old_page():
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
    assert "items" not in page and page["body_omitted"]
    assert page["next_item"] == 3 and page["omitted_items"] == 4
    assert set(source_references(short)) == {"S5"}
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


def test_knowledge_keeps_exact_quote_and_origin_within_budget():
    messages = interaction(0) + interaction(1)
    body = json.loads(messages[1].content)
    source = dict(document_id="D", document_version="V", chunk_id="C")
    body["items"][0]["sources"] = [source]
    messages[1].content = json.dumps(body, ensure_ascii=False)
    number_sources(messages, {})
    result = project_context(messages, [], request_tokens(messages))
    assert "reference_schema" not in json.loads(result[1].content)
    assert source_references(result)["S1"] == dict(execution_id="E0", context_id="P0",
        source=source, quote=body["items"][0]["content"])

def test_old_parallel_batch_is_removed_together_even_if_one_would_fit():
    first, second = interaction(0), interaction(1)
    batch = AIMessage(content="", tool_calls=[*first[0].tool_calls, *second[0].tool_calls])
    messages = [batch, first[1], second[1], *interaction(2)]
    result = project_context(messages, [], request_tokens(messages)-1)
    assert all(json.loads(result[i].content)["body_omitted"] for i in (1, 2))
    assert result[3:] == messages[3:]

def test_progress_is_rebuilt_from_model_step_without_granting_citations():
    from risk_platform.workflow.subagent_context import separate_progress
    raw = AIMessage(content="", tool_calls=[dict(id="next", name="search", args={
        "query": "next", "task_progress": {"analyses": [
            {"statement": "KS=0.289", "sources": ["S1", "S2"]}],
            "unresolved_questions": ["样本是否成熟？"]}})])
    shown = {"S1": dict(execution_id="E1", reference={"reference_id": "P1"}),
             "S2": dict(execution_id="E2", context_id="C2", quote="text")}
    restored = AIMessage.model_validate(raw.model_dump(mode="json"))
    view = separate_progress(restored, shown)
    assert view == separate_progress(raw, shown)
    assert view.tool_calls[0]["args"] == {"query": "next"}
    assert json.loads(view.content)["task_progress"]["analyses"][0]["sources"] == [
        dict(execution_id="E1", reference_id="P1"), dict(execution_id="E2", reference_id="C2")]
    assert not source_references([view])
    assert "task_progress" in raw.tool_calls[0]["args"]
    assert separate_progress(raw, None).content == ""
    assert "task_progress" not in separate_progress(raw, None).tool_calls[0]["args"]


@pytest.mark.parametrize("progress", [
    {"analyses": [{"statement":"fake", "sources":["S99"]}]},
    {"analyses": [{"statement":"fake", "sources":[]}]},
    {"status":"COMPLETED"}, "fake"])
def test_invalid_progress_cannot_enter_tool_arguments_or_later_prompt(progress):
    from risk_platform.workflow.subagent_context import separate_progress
    raw = AIMessage(content="", tool_calls=[dict(id="a", name="search",
        args={"query":"x", "task_progress":progress})], additional_kwargs={"tool_calls":["fake"]})
    clean = separate_progress(raw, {})
    assert clean.tool_calls[0]["args"] == {"query":"x"}
    assert "未采纳" in clean.content and "fake" not in clean.model_dump_json()


def test_progress_accepts_later_parallel_calls_and_more_than_four_entries():
    from risk_platform.execution.agent_contracts import TaskProgress
    from risk_platform.workflow.subagent_context import separate_progress
    props = TaskProgress.model_json_schema()["properties"]
    assert all("maxItems" not in props[key] for key in ("analyses", "unresolved_questions"))
    calls = [dict(id="0", name="search", args={})]
    for i, source in enumerate(("S1", "unknown", "S2"), 1):
        calls.append(dict(id=str(i), name="search", args=dict(query=str(i), task_progress=dict(
            analyses=[dict(statement=f"{i}-{j}", sources=[source]) for j in range(6)],
            unresolved_questions=[f"Q{i}-{j}" for j in range(6)]))))
    raw = AIMessage(content="", tool_calls=calls)
    shown = {f"S{i}": dict(execution_id=f"E{i}", reference={"reference_id":"P"}) for i in (1, 2)}
    view = separate_progress(raw, shown)
    payload = json.loads(view.content)
    assert payload["invalid_progress_calls"] == ["2"]
    progress = payload["task_progress"]
    expected = [f"{i}-{j}" for i in (1, 3) for j in range(6)]
    assert [f["statement"] for f in progress["analyses"]] == expected
    assert progress["unresolved_questions"] == ["Q"+x for x in expected]
    assert [c["args"] for c in view.tool_calls] == [{}, {"query":"1"}, {"query":"2"}, {"query":"3"}]
    assert separate_progress(AIMessage.model_validate_json(raw.model_dump_json()), shown) == view

def test_memory_survives_compression_and_rereads():
    from langchain_core.messages import HumanMessage
    assignment = HumanMessage(content='{"tool_limits":{}}')
    old, latest = interaction(0), interaction(1)
    data = dict(model_id="credit", model_version="v1", metric="KS", definition_version="2",
                start_date="2026-10-01", end_date="2026-11-01", group_by="all", group="all",
                value=0.289, sample_count=123, data_kind="TEST", result_set_version="7", computed_at="2026-11-03")
    old[1].content = json.dumps(dict(tool_name="query_model_metrics",execution_id="E0",
        items=[dict(reference_id="P0", content=dict(data,details={"noise":"long " * 2000}))]))
    messages = [assignment, *old, *latest]
    number_sources(messages, {})
    no_note = project_context(messages, [], request_tokens(messages)-1)
    assert json.loads(no_note[2].content)["body_omitted"]
    assert "working_memory" not in json.loads(no_note[0].content)
    note = dict(statement="需核查窗口", sources=[dict(execution_id="E0", reference_id="P0")])
    latest[0].content = json.dumps(dict(task_progress=dict(analyses=[note],unresolved_questions=["窗口一致吗？"])))
    full = project_context(messages, [], 100000)
    short = project_context(messages, [], request_tokens(full)-1)
    restored = project_context([*messages, *old], [], 100000)
    assert full[0].content == short[0].content == restored[0].content
    assert json.loads(short[0].content)["working_memory"] == dict(
        analyses=[dict(id="A1", **note)], unresolved_questions=[dict(id="Q1",question="窗口一致吗？")])
    assert "0.289" not in str(short) and "0.289" in str(restored)
    assert set(source_references(short)) == {"S2"}
    assert request_tokens(short) < request_tokens(full)


def test_full_large_first_result_then_page_only_after_older_batches_are_removed():
    old = interaction(0)
    latest = interaction(1)
    items = [dict(reference_id=str(i), content="原始证据" * 1100) for i in range(4)]
    latest[1].content = json.dumps(dict(execution_id="E1", items=items), ensure_ascii=False)
    messages = old + latest
    number_sources(messages, {})
    full = request_tokens(messages)
    assert full > 5000
    assert project_context(messages, [], full, input_limit=full) == messages
    view = project_context(messages, [], full-1, input_limit=full-1)
    assert json.loads(view[1].content)["body_omitted"]
    assert view[-1] == messages[-1]
    limit = request_tokens(view) // 2 + 500
    short = project_context(messages, [], limit, input_limit=limit)
    page = json.loads(short[-1].content)
    assert request_tokens(short) <= limit
    assert page["total_items"] == 4 and page["next_item"] == 2 and page["omitted_items"] == 2
    assert page["items"] == json.loads(messages[-1].content)["items"][:2]
    assert set(source_references(short)) == {"S2", "S3"}
    assert project_context(messages, [], limit, input_limit=limit) == short


def test_parallel_initial_pages_preserve_both_tools_and_never_split_an_item():
    a, b = interaction(0), interaction(1)
    messages = [AIMessage(content="", tool_calls=a[0].tool_calls+b[0].tool_calls), a[1], b[1]]
    for msg in messages[1:]:
        body = json.loads(msg.content)
        body["items"].append(dict(reference_id="second", content="数据" * 1000))
        msg.content = json.dumps(body, ensure_ascii=False)
    number_sources(messages, {})
    limit = request_tokens(messages) - 100
    view = project_context(messages, [], limit, input_limit=limit)
    assert request_tokens(view) <= limit
    assert set(source_references(view)) == {"S1", "S3"}
    for msg in view[1:]:
        assert json.loads(msg.content)["next_item"] == 1
    assert request_tokens(project_context(messages, [], 1, input_limit=1)) > 1


def test_analysis_is_immediate_and_model_cannot_write_facts():
    from langchain_core.messages import HumanMessage
    from risk_platform.workflow.subagent_context import separate_progress
    history = [HumanMessage(content='{"tool_limits":{}}'), *interaction(0)]
    number_sources(history, {})
    call, result = interaction(1)
    args = call.tool_calls[0]["args"]
    args["task_progress"] = dict(analyses=[dict(statement="需核对口径", sources=["S1"])])
    step = separate_progress(call, source_references(history))
    view = project_context([*history,step,result], [], 50000)
    memory = json.loads(view[0].content)["working_memory"]
    assert "facts" not in memory and memory["analyses"][0]["statement"] == "需核对口径"
    args["task_progress"] = dict(facts=[dict(value=999)])
    assert json.loads(separate_progress(call, source_references(history)).content)["invalid_progress_calls"]

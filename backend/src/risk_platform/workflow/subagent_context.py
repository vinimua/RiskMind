"""子 Agent 输入投影与压缩边界；事实仍由阶段账本保存。"""
import json
from langchain_core.messages import HumanMessage, ToolMessage
from risk_platform.core.token_budget import request_tokens, ContextBudgetExceeded, project_read_messages


def validate_context(value):
    if not isinstance(value, dict) or value.get("kind") not in {"compact", "read", "failed"}:
        raise ValueError("子 Agent 上下文产物类型无效")
    if value["kind"] == "compact":
        if not isinstance(value.get("summary"), str) or not value["summary"].strip():
            raise ValueError("摘要不能为空")
        boundary = value.get("through", {})
        if not isinstance(boundary.get("task_id"), str) or type(boundary.get("step")) is not int or boundary["step"] < 0:
            raise ValueError("压缩边界缺少任务及完整交互序号")
    elif value["kind"] == "read" and (not isinstance(value.get("body"), dict) or not isinstance(value.get("call_id"), str)):
        raise ValueError("补读须关联调用及正文")
    if type(value.get("tokens")) is not int or value["tokens"] < 0 or value.get("elapsed", -1) < 0:
        raise ValueError("上下文消耗无效")
    return value


def mark(message, task_id, step):
    return message.model_copy(update={"additional_kwargs": message.additional_kwargs |
        {"agent_history": {"task_id": task_id, "step": step}},
        "response_metadata": {key: value for key, value in message.response_metadata.items()
            if key != "agent_context_step"}})


def summary_message(context):
    return HumanMessage(content="较早交互的有损摘要；不是证据正文，引用前需补读：\n" + context["summary"])


def number_sources(messages, aliases):
    """按首次出现顺序追加编号；重放已保存工具回复可重建相同编号。"""
    for index, message in enumerate(messages):
        if not isinstance(message, ToolMessage):
            continue
        body = json.loads(message.content)
        items = body.get("items", [])
        if "execution_id" not in body or all("source_id" in item for item in items):
            continue
        for item in items:
            key = (body["execution_id"], item["reference_id"])
            item["source_id"] = aliases.setdefault(key, f"S{len(aliases) + 1}")
        messages[index] = message.model_copy(update={"content": json.dumps(body, ensure_ascii=False)})


def source_references(messages):
    """只解析实际发送的完整结果项，已移出的编号不进入映射。"""
    references = {}
    for message in messages:
        if not isinstance(message, ToolMessage):
            continue
        body = json.loads(message.content)
        for item in body.get("items", []):
            number = item.get("source_id")
            if not number:
                continue
            if item.get("sources"):
                # 使用一个实际来源及其已展示原文，沿用知识工具的回查协议。
                references[number] = dict(execution_id=body["execution_id"], context_id=item["reference_id"],
                                          source=item["sources"][0], quote=item["content"])
            else:
                references[number] = dict(execution_id=body["execution_id"], reference={"reference_id": item["reference_id"]})
    return references


def project_context(messages, tools, limit):
    # 只有携带真实执行 ID 且可通过补读工具取得的正文才能移出。
    fields = {"read_execution_result": ("execution_id",)}
    for message in messages:
        if getattr(message, "tool_calls", None):
            fields.update({c["name"]: ("execution_id",) for c in message.tool_calls})
    projected = project_read_messages(messages, max_tokens=limit, tools=tools, source_fields=fields, keep_recent=1)
    for index, message in enumerate(projected):
        if isinstance(message, ToolMessage):
            body = json.loads(message.content)
            if body.get("body_omitted"):
                body["recovery"] = "使用 read_execution_result 和 execution_id 补读；不得重跑业务工具"
                projected[index] = message.model_copy(update={"content": json.dumps(body, ensure_ascii=False)})
    return projected


def summary_request(messages):
    """切分预算与真正调用使用同一份摘要请求，避免二次序列化后超限。"""
    from langchain_core.messages import SystemMessage
    from risk_platform.conversations.agent import SUMMARY_PROMPT
    return [SystemMessage(content=SUMMARY_PROMPT), HumanMessage(content=json.dumps(
        [m.model_dump(mode="json") for m in messages], ensure_ascii=False))]


def compression_prefix(messages, *, max_tokens=24000):
    """在完整交互之间切分，保留最近一组调用与结果。"""
    starts = [i for i, m in enumerate(messages) if m.type == "ai"]
    if len(starts) < 2:
        raise ContextBudgetExceeded("没有可以压缩的较早完整交互")
    cut = starts[-1]
    # 按实际摘要请求计量，包含消息包装与 JSON 转义的成本。
    while request_tokens(summary_request(messages[:cut])) > max_tokens:
        earlier = [i for i in starts if 0 < i < cut]
        if not earlier:
            raise ContextBudgetExceeded("单个完整交互超过摘要输入预算")
        cut = earlier[-1]
    while cut > 0 and messages[cut-1].additional_kwargs.get("agent_history", {}).get("step") == -1:
        cut -= 1
    prefix = messages[:cut]
    boundary = next((m.additional_kwargs["agent_history"] for m in reversed(prefix)
        if "agent_history" in m.additional_kwargs), None)
    if boundary is None:
        raise ContextBudgetExceeded("历史交互缺少可靠的覆盖边界")
    return prefix, messages[cut:], boundary


def apply_context(messages, context):
    """按已提交边界切换视图，正常压缩和溢出恢复共用，不重新猜测切分点。"""
    boundary = context["through"]
    end = next((i for i in range(len(messages)-1, -1, -1)
        if messages[i].additional_kwargs.get("agent_history") == boundary), None)
    if end is None:
        raise ValueError("已提交摘要的边界不在当前交互中")
    return [summary_message(context), *messages[end+1:]]


async def summarize_context(model, prefix, tail, boundary, *, model_name, remaining_tokens, output_tokens,
                            timeout_seconds, usage_scope=None, input_limit=24000):
    """复用聊天摘要协议，返回可提交的边界及实际消耗；不修改正式上下文。"""
    import asyncio
    import time
    from risk_platform.conversations.contracts import ConversationSummaryDraft
    from risk_platform.core.token_budget import estimate_tokens
    from risk_platform.core.observability import observation, record_langchain_usage
    request = summary_request(prefix)
    cost = request_tokens(request)
    if cost > min(input_limit, remaining_tokens-output_tokens) or timeout_seconds <= 0:
        return dict(kind="failed", tokens=0, elapsed=0, reason="COMPACTION_BUDGET_EXHAUSTED")
    start = time.monotonic()
    async with asyncio.timeout(timeout_seconds):
        with observation("subagent-compaction", model=model_name, request=True, metadata=usage_scope):
            response = await model.ainvoke(request, response_format={"type":"json_object"}, max_tokens=output_tokens)
            record_langchain_usage(response)
    used = response.usage_metadata["total_tokens"] if response.usage_metadata else cost+estimate_tokens(str(response.content))
    duration = time.monotonic()-start
    try:
        if response.tool_calls or response.response_metadata.get("finish_reason") != "stop":
            raise ValueError("摘要响应不完整")
        summary = ConversationSummaryDraft.model_validate_json(response.content).summary
        if estimate_tokens(summary) > 2048 or request_tokens([summary_message({"summary":summary}), *tail]) >= request_tokens([*prefix, *tail]):
            raise ValueError("摘要无效或没有压缩收益")
    except ValueError:
        return dict(kind="failed", tokens=used, elapsed=duration, reason="COMPACTION_INVALID_RESULT")
    return dict(kind="compact", summary=summary, through=boundary, tokens=used, elapsed=duration)

"""子 Agent 输入投影与压缩边界；事实仍由阶段账本保存。"""
import json
from langchain_core.messages import ToolMessage
from risk_platform.core.token_budget import request_tokens


def validate_context(value):
    if not isinstance(value, dict) or value.get("kind") not in {"compact", "read", "failed", "input", "rejected_batch"}:
        raise ValueError("子 Agent 上下文产物类型无效")
    if value["kind"] == "rejected_batch" and not isinstance(value.get("reason"), str):
        raise ValueError("Rejected batch requires an error reason")
    if value["kind"] == "input":
        if not isinstance(value.get("investigation_context"), dict) or not isinstance(value.get("parameters"), dict):
            raise ValueError("初始材料必须保存调查输入及专属参数")
    elif value["kind"] == "compact":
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
    """只调整本次请求副本。先缩减包装，再减少完整项，最后只留可回查索引。"""
    projected = list(messages)
    size = request_tokens(projected, tools)
    if size <= limit:
        return projected

    # 以消息位置区分批次，续接任务中工具调用 ID 可能重复。
    pages = []
    calls = set()
    batch = latest = -1
    for index, message in enumerate(messages):
        if message.type == "ai":
            batch = index
            calls = {call["id"] for call in message.tool_calls}
        elif isinstance(message, ToolMessage) and message.tool_call_id in calls:
            body = json.loads(message.content)
            if body.get("execution_id") and isinstance(body.get("items"), list):
                pages.append((index, batch, body))
                if not body.get("historical"):
                    latest = batch
    older = [(i, body) for i, group, body in pages if group != latest]

    def measure(index, body):
        message = messages[index].model_copy(update={
            "content": json.dumps(body, ensure_ascii=False, separators=(",", ":"))})
        trial = projected.copy()
        trial[index] = message
        return request_tokens(trial, tools), message

    # 子任务只使用 source_id，底层引用 schema 由服务端校验。
    for index, body in older:
        body.pop("reference_schema", None)
        cost, message = measure(index, body)
        if cost < size:
            size, projected[index] = cost, message
        if size <= limit:
            return projected

    # 优先保留每份结果的完整项。二分查找能装下的最长前缀，至少留一项再处理下一页。
    for index, body in older:
        items = body["items"]
        total = len(items) + body.get("omitted_items", 0)
        low, high = 1, len(items) - 1
        while low <= high:
            keep = (low + high) // 2
            page = dict(body, items=items[:keep], omitted_items=total - keep,
                        recovery="用 read_execution_result 补读其余完整项")
            if "start_item" in page:
                page["next_item"] = page["start_item"] + keep
            cost, message = measure(index, page)
            if cost <= limit or (keep == 1 and size > limit and cost < size):
                size, projected[index] = cost, message
            if cost <= limit:
                low = keep + 1
            else:
                high = keep - 1
        if size <= limit:
            return projected

    for index, body in older:
        if not body["items"]:
            continue
        body["omitted_items"] = body.get("omitted_items", 0) + len(body.pop("items"))
        if "start_item" in body:
            body["next_item"] = body["start_item"]
        body["body_omitted"] = True
        body["recovery"] = "使用 read_execution_result 和 execution_id 补读；不得重跑业务工具"
        cost, message = measure(index, body)
        if cost < size:
            size, projected[index] = cost, message
        if size <= limit:
            break
    return projected

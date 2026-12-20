"""子 Agent 输入投影与压缩边界；事实仍由阶段账本保存。"""
import json
from langchain_core.messages import ToolMessage
from risk_platform.core.token_budget import fit_tool_batches, request_tokens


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


def separate_progress(response, shown):
    """账本保留模型原始响应。仅本任务重放时按当时可见来源重建临时笔记。"""
    from risk_platform.execution.agent_contracts import TaskProgress

    calls = response.tool_calls
    if not any("task_progress" in call["args"] for call in calls):
        return response
    clean = [dict(call, args={k: v for k, v in call["args"].items() if k != "task_progress"})
             for call in calls]
    # 避免 SDK 的原始 tool_calls 副本重新携带未校验的字段。
    extra = {k: v for k, v in response.additional_kwargs.items() if k != "tool_calls"}
    content = response.content
    if shown is not None:
        notes, questions, closed, invalid = [], [], [], []
        for call in calls:
            if "task_progress" not in call["args"]:
                continue
            try:
                progress = TaskProgress.model_validate(call["args"]["task_progress"])
                entries = []
                for finding in progress.analyses:
                    refs = []
                    for number in finding.sources:
                        source = shown[number]
                        refs.append(dict(execution_id=source["execution_id"],
                                         reference_id=source.get("context_id") or source["reference"]["reference_id"]))
                    entries.append(dict(statement=finding.statement, sources=refs))
            except (KeyError, ValueError):
                invalid.append(call["id"])
                continue
            notes.extend(entries)
            questions.extend(progress.unresolved_questions)
            closed.extend(progress.resolved_question_ids)
        payload = dict(task_progress=dict(analyses=notes, unresolved_questions=questions, resolved_question_ids=closed))
        if invalid:
            payload["warning"] = "以下调用的阶段记录格式或来源无效，未采纳。请按可见来源重新核实。"
            payload["invalid_progress_calls"] = invalid
        content = json.dumps(payload, ensure_ascii=False)
    return response.model_copy(update=dict(tool_calls=clean, additional_kwargs=extra, content=content))


def project_context(messages, tools, limit, *, input_limit=None):
    """先移出旧批次正文。只有超过硬输入预算才分页最新业务结果。"""
    from risk_platform.core.working_memory import project_memory
    assignment = next((i for i,m in reversed(list(enumerate(messages))) if m.type == "human" and '"tool_limits"' in m.content), None)

    initial = list(messages) if assignment is None else project_memory(messages, assignment, "task_progress")
    if request_tokens(initial, tools) <= limit:
        return initial
    batches = {}
    calls = set()
    latest = None
    for index, message in enumerate(initial):
        if message.type == "ai":
            batch = index
            calls = {call["id"] for call in message.tool_calls}
        elif isinstance(message, ToolMessage) and message.tool_call_id in calls:
            body = json.loads(message.content)
            if not body.get("execution_id") or not isinstance(body.get("items"), list):
                continue
            if not body.get("historical"):
                latest = batch
            if not body["items"]:
                continue
            body["omitted_items"] = body.get("omitted_items", 0) + len(body.pop("items"))
            if "start_item" in body:
                body["next_item"] = body["start_item"]
            body["body_omitted"] = True
            body["recovery"] = "使用 read_execution_result 和 execution_id 补读；不得重跑业务工具"
            batches.setdefault(batch, {})[index] = message.model_copy(
                update={"content": json.dumps(body, ensure_ascii=False)})
    current = batches.pop(latest, {})
    view = fit_tool_batches(initial, batches.values(), max_tokens=limit,
                            measure=lambda trial: request_tokens(trial, tools))
    if input_limit is None or not current or request_tokens(view, tools) <= input_limit:
        return view

    # 补读页由读取阶段按实际剩余预算生成，不能在这里二次改变其游标。
    pages = {}
    for index in current:
        body = json.loads(view[index].content)
        if "start_item" not in body:
            pages[index] = body
    if not pages:
        return view

    # 并行调用按同一页深度分配，避免第一路耗尽预算。每路至少展示一条完整项。
    low, high = 1, max(len(body["items"]) for body in pages.values()) - 1
    best = view
    while low <= high:
        depth = (low + high) // 2
        trial = view.copy()
        for index, body in pages.items():
            items = body["items"]
            if depth >= len(items):
                continue
            page = dict(body, items=items[:depth], total_items=len(items),
                        next_item=depth, omitted_items=len(items)-depth)
            trial[index] = view[index].model_copy(update={"content": json.dumps(page, ensure_ascii=False)})
        if request_tokens(trial, tools) <= input_limit:
            best = trial
            low = depth + 1
        else:
            high = depth - 1
    # 最小页仍超限时交由调用方按预算耗尽停止，不截断单条证据。
    return best

"""当前会话的压缩和持久化边界；不提取长期记忆，不执行入口动作。"""
import hashlib
import json
from langchain_core.messages import HumanMessage, convert_to_messages
from sqlalchemy import select, text
from risk_platform.core.token_budget import ContextBudgetExceeded, estimate_tokens, request_tokens, project_read_messages
from . import agent as model_inputs
from . import repository, action_repository
from .contracts import ConversationSummaryDraft
from .models import ConversationSummaryRow, ChatReadContextRow


class ConversationCompactionError(RuntimeError):
    """未取得可靠的新摘要，当前批次的覆盖边界不推进。"""


async def summarize_batch(agent, previous, batch, budget):
    """历史轮次与本轮工具交互共用摘要额度和结果校验。"""
    cost = request_tokens(model_inputs.summary_request(previous, batch))
    if (budget["remaining"] <= 0 or cost > model_inputs.available_input_tokens(model_inputs.SUMMARY_OUTPUT_TOKENS)
            or cost + model_inputs.SUMMARY_OUTPUT_TOKENS > budget["tokens_remaining"]):
        raise ContextBudgetExceeded("本次请求的摘要次数或 token 额度不足")
    budget["remaining"] -= 1
    # 先预留完整输出额度，失败请求也不归还额度，避免反复失败消耗模型。
    budget["tokens_remaining"] -= cost + model_inputs.SUMMARY_OUTPUT_TOKENS
    try:
        content = ConversationSummaryDraft(summary=await agent.summarize(previous, batch)).summary
        if estimate_tokens(content) > model_inputs.SUMMARY_OUTPUT_TOKENS:
            raise ContextBudgetExceeded("摘要正文超过预算")
        return content
    except ContextBudgetExceeded:
        raise
    except Exception as error:
        raise ConversationCompactionError("会话摘要生成失败，未推进覆盖边界") from error


async def fit_reads(sessions, *, actor, turn_id, initial, tools, reserve, agent, authorize,
                    authorize_reads, fit_history, compaction_budget):
    """从原始读取和已提交边界重建本轮视图，先投影，必要时摘要完整旧配对。"""
    async with sessions() as session:
        current = await action_repository.owned_turn(session, turn_id, actor=actor, authorize=authorize)
        if current.status != "STARTED":
            raise repository.ChatConflictError("已结束请求不能继续组装模型上下文")
        turn_number = current.turn_number
        pairs = await repository.read_interactions(session, turn_id)
        row = await session.scalar(select(ChatReadContextRow).where(ChatReadContextRow.turn_id == turn_id)
            .order_by(ChatReadContextRow.version.desc()).limit(1))
    version = row.version if row else 0
    saved = dict(through=-1, summary=None, omitted_calls=[])
    if row is not None:
        if hashlib.sha256(row.payload.encode()).hexdigest() != row.digest:
            raise repository.ChatConflictError("读取压缩边界摘要不一致")
        saved = json.loads(row.payload)
    if (not isinstance(saved, dict) or set(saved) != {"through", "summary", "omitted_calls"}
            or type(saved["through"]) is not int
            or (saved["summary"] is not None and (not isinstance(saved["summary"], str) or not saved["summary"].strip()))
            or not isinstance(saved["omitted_calls"], list)
            or any(not isinstance(call, str) for call in saved["omitted_calls"])
            or (saved["through"] >= 0) != (saved["summary"] is not None)):
        raise repository.ChatConflictError("读取压缩边界结构不一致")
    if not -1 <= saved["through"] < len(pairs):
        raise repository.ChatConflictError("读取压缩边界超出原始交互范围")
    await authorize_reads(pairs)
    available = model_inputs.available_input_tokens(model_inputs.CHAT_OUTPUT_TOKENS) - reserve
    state = dict(saved)
    fixed = list(initial)
    waited = False
    complete = []
    for sequence, original in enumerate(pairs):
        # OpenAI 工具调用消息允许省略 content；LangChain 消息对象要求显式正文。
        pair = convert_to_messages([{"content": "", **message} for message in original])
        body = json.loads(pair[1].content)
        body.update(source_turn_number=turn_number, source_read_interaction=sequence)
        pair[1].content = json.dumps(body, ensure_ascii=False)
        complete.extend(pair)
    while True:
        dialogue = ([HumanMessage(content="本轮较早读取的有损摘要；不是证据正文：\n" + state["summary"])]
                    if state["summary"] else [])
        dialogue.extend(complete[2*(state["through"]+1):])
        messages = project_read_messages([*fixed, *dialogue], max_tokens=available, tools=tools,
            source_fields={"read_memory": ("note_id", "version", "start_paragraph"),
                "read_chat_history": ("from_turn", "to_turn"), "read_investigation_result": ("result_id",)},
            body_fields=("content", "items", "turns", "artifact", "note"),
            omitted_call_ids=state["omitted_calls"], keep_recent=1)
        state["omitted_calls"] = [message.tool_call_id for message in messages[2:]
            if message.type == "tool" and json.loads(message.content).get("body_omitted")]
        if request_tokens(messages, tools) <= available:
            break
        # 先尝试整理旧问答；本轮正文自身已放不下时，不为无效尝试消耗历史摘要额度。
        payload = json.loads(fixed[1].content)
        required = payload | {"recent_history": [], "conversation_summary": None}
        minimal = [fixed[0], HumanMessage(content=json.dumps(required, ensure_ascii=False))]
        if request_tokens([*minimal, *messages[2:]], tools) <= available:
            fixed = await fit_history(reserve + request_tokens(messages[2:]))
            waited = True
            if request_tokens([*fixed, *messages[2:]], tools) <= available:
                messages = [*fixed, *messages[2:]]
                break
        # 最近配对始终留在尾部；摘要输入按真正发送的包装计算，不能截断工具配对。
        batch = []
        for sequence in range(state["through"]+1, len(pairs)-1):
            candidate = [*batch, dict(read_sequence=sequence, read_messages=pairs[sequence])]
            if request_tokens(model_inputs.summary_request(state["summary"], candidate)) > model_inputs.available_input_tokens(model_inputs.SUMMARY_OUTPUT_TOKENS):
                break
            batch = candidate
        if not batch:
            raise ContextBudgetExceeded("当前必要内容与最近读取无法放入预算")
        before = request_tokens(messages, tools)
        summary = await summarize_batch(agent, state["summary"], batch, compaction_budget)
        waited = True
        through = batch[-1]["read_sequence"]
        tail = complete[2*(through+1):]
        if request_tokens([*fixed, HumanMessage(content=summary), *tail], tools) >= before:
            raise ConversationCompactionError("本轮摘要未减少输入，覆盖边界不推进")
        state = dict(through=through, summary=summary, omitted_calls=[])
    if state != saved:
        # 模型或历史摘要等待后重新检查来源权限，提交成功后才能切换正式视图。
        if waited:
            await authorize_reads(pairs)
        async with sessions.begin() as session:
            current = await action_repository.owned_turn(session, turn_id, actor=actor, authorize=authorize, write=True)
            latest = await session.scalar(select(ChatReadContextRow.version).where(ChatReadContextRow.turn_id == turn_id)
                .order_by(ChatReadContextRow.version.desc()).limit(1))
            if current.status != "STARTED" or (latest or 0) != version:
                raise repository.ChatConflictError("读取压缩边界已变化或请求已结束")
            payload = json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            session.add(ChatReadContextRow(turn_id=turn_id, version=version+1, payload=payload,
                digest=hashlib.sha256(payload.encode()).hexdigest()))
    return messages


async def latest_summary(session, conversation_id, actor):
    row = await session.scalar(select(ConversationSummaryRow).where(
        ConversationSummaryRow.conversation_id == conversation_id).order_by(
        ConversationSummaryRow.version.desc()).limit(1))
    if row is not None:
        if row.owner_id != actor:
            raise PermissionError("会话摘要不可访问")
        if hashlib.sha256(row.content.encode()).hexdigest() != row.content_digest:
            raise repository.ChatConflictError("会话摘要完整性不一致")
    return row


def history_messages(turns):
    return [message for turn in turns for message in (
        {"role":"user","content":turn["user"],"turn_number":turn["turn_number"]},
        *turn.get("read_messages", []),
        {"role":"assistant","content":turn["assistant"]})]

# 读取旧摘要与待处理历史
#     ↓
# 计算本次可用预算
#     ↓
# 输入足够小？──是──→ 直接返回，不调用摘要模型
#     ↓ 否
# 选择较早的完整轮次，组成一个批次
#     ↓
# 模型生成：旧摘要＋本批旧轮次 → 新摘要
#     ↓
# 检查格式、长度，以及是否确实缩小输入
#     ↓
# 仍然太大？──是──→ 继续压缩下一批
#     ↓ 否
# 事务保存新摘要＋覆盖边界
#     ↓
# 返回剩余历史和新摘要
async def compact_history(sessions, *, actor, turn_id, request, agent, authorize,
                          previous, turns, memory_index, compaction_budget, reserve_tokens=0, history_reader=False,
                          tool_names=model_inputs.ENTRY_TOOL_NAMES):
    """只压缩完整旧轮次；模型等待在事务外，全部批次成功后统一提交摘要边界。"""
    summary = previous.content if previous is not None else None
    version = previous.version if previous is not None else 0
    available = model_inputs.available_input_tokens(model_inputs.CHAT_OUTPUT_TOKENS) - reserve_tokens
    summary_available = model_inputs.available_input_tokens(model_inputs.SUMMARY_OUTPUT_TOKENS)

    def input_size(content, remaining):
        messages, tools = model_inputs.entry_request(request.message, history=history_messages(remaining),
            summary=content, memory_index=memory_index,
            investigation_id=request.investigation_id, model_id=request.model_id, history_reader=history_reader,
            tool_names=tool_names)
        return model_inputs.request_tokens(messages, tools)

    if input_size(None, []) > available:
        raise ContextBudgetExceeded("本次消息与必要工具声明已超过预算，不能通过压缩历史解决")
    through = None
    for _ in range(8):
        size = input_size(summary, turns)
        # 预留增长空间；不足两轮时不为软阈值强行压缩，但硬上限始终检查。
        if size <= int(available * .85) or (len(turns) <= 2 and size <= available):
            break
        if through is not None:
            async with sessions() as session:
                await action_repository.owned_turn(session, turn_id, actor=actor, authorize=authorize)
# 旧摘要＋选中的旧轮次 → 模型生成新摘要
# 未选中的近期轮次    → 继续保留原文
        keep = min(2, len(turns))
        if size > available and len(turns) <= 2:
            keep = max(0, len(turns) - 1)
        candidates = turns[:len(turns) - keep]
        batch = []
        for turn in candidates:
            messages = model_inputs.summary_request(summary, [*batch, turn])
            if model_inputs.request_tokens(messages) > summary_available:
                break
            batch.append(turn)
        if not batch:
            raise ContextBudgetExceeded("无法在摘要输入预算内保留完整轮次，请缩小输入")
        try:
            content = await summarize_batch(agent, summary, batch, compaction_budget)
            remaining = turns[len(batch):]
            if input_size(content, remaining) >= size:
                raise ConversationCompactionError("摘要未减少输入，未保存新的覆盖边界")
        except ContextBudgetExceeded:
            raise
        except Exception as error:
            raise ConversationCompactionError("会话摘要生成失败，未推进覆盖边界") from error
        through = batch[-1]
        summary, turns = content, remaining
    if input_size(summary, turns) > available:
        raise ContextBudgetExceeded("本次会话压缩达到批次上限，未调用回答模型")
    if through is not None:
        async with sessions.begin() as session:
            # 外部调用后重新鉴权，确认原请求仍在处理，避免失权或终态请求写新摘要。
            current = await action_repository.owned_turn(session, turn_id, actor=actor, authorize=authorize, write=True)
            if current.status != "STARTED" or (request.conversation_id is not None and current.conversation_id != request.conversation_id):
                raise repository.ChatConflictError("摘要所属请求已变化或结束")
            await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
                                  {"key":"riskmind:chat:" + current.conversation_id})
            latest = await latest_summary(session, current.conversation_id, actor)
            if (latest.version if latest else 0) != version:
                raise repository.ChatConflictError("会话摘要已变化，请重新读取")
            if not (latest.through_turn_number if latest else 0) < through["turn_number"] < current.turn_number:
                raise repository.ChatConflictError("摘要覆盖边界不属于此前轮次")
            session.add(ConversationSummaryRow(conversation_id=current.conversation_id, owner_id=actor,
                version=version+1, through_turn_id=through["turn_id"], through_turn_number=through["turn_number"],
                generated_by_turn_id=turn_id, content=content, content_digest=hashlib.sha256(content.encode()).hexdigest()))
    return history_messages(turns), summary

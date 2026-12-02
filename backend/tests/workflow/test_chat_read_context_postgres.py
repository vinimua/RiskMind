"""本轮读取视图的提交、恢复与权限；真实数据库，模型使用替身。"""
import asyncio
import hashlib
import json

import pytest
from sqlalchemy import select, event
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from langchain_core.messages import convert_to_messages

from postgres_support import database, pytestmark
from test_entrypoints_postgres import service
from test_personal_memory import SequenceModel, answer
from tool_model_helpers import tool_response
from risk_platform.conversations import action_repository as actions, repository, context, agent as inputs
from risk_platform.conversations.agent import ChatAgent
from risk_platform.conversations.contracts import ChatRequest, ChatDraft
from risk_platform.conversations.models import ChatReadContextRow
from risk_platform.core.token_budget import request_tokens, estimate_tokens, ContextBudgetExceeded
from risk_platform.memory import personal
from risk_platform.memory.personal_contracts import NoteContent, MemorySettings


def pair(number, name, body):
    return [dict(role="assistant", tool_calls=[dict(id=f"call-{number}", type="function",
        function=dict(name=name, arguments="{}"))]),
        dict(role="tool", tool_call_id=f"call-{number}", content=json.dumps(body))]


async def setup_reads(sessions, name, bodies):
    request = ChatRequest(request_id="read-loop", message="比较材料，不执行写操作")
    async with sessions.begin() as session:
        turn, _ = await actions.begin(session, request, actor="A", authorize=lambda *_: True)
        for index, body in enumerate(bodies):
            await repository.append_read(session, turn.turn_id, pair(index, name, body))
            await session.flush()
    return request, turn.turn_id


async def permitted(_):
    return None


async def no_history(_):
    raise AssertionError("本测试没有旧问答，不应额外压缩历史")


@pytest.mark.parametrize("kind", ["note", "artifact", "history"])
def test_projection_commits_source_positions_and_restores_without_model(database, monkeypatch, kind):
    async def scenario():
        engine = create_async_engine(database)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            if kind == "note":
                name = "read_memory"
                bodies = [dict(note_id=f"N{i}", version=1, start_paragraph=0, content="BODY "*700) for i in range(3)]
            elif kind == "artifact":
                name = "read_investigation_result"
                bodies = [dict(result_id=f"R{i}", artifact={"text": "BODY "*700}) for i in range(3)]
            else:
                name = "read_chat_history"
                bodies = [dict(from_turn=1, to_turn=1, read_interaction=7, note={"content":"BODY "*700}) for i in range(3)]
            request, identity = await setup_reads(sessions, name, bodies)
            fixed, tools = inputs.entry_request(request.message, history=[], summary=None, memory_index=[])
            latest = convert_to_messages([{"content":"", **m} for m in pair(2, name, bodies[-1])])
            monkeypatch.setattr(inputs, "CHAT_INPUT_LIMIT", request_tokens([*fixed, *latest], tools)+650)
            options = dict(actor="A", turn_id=identity, initial=fixed, tools=tools, reserve=0,
                agent=None, authorize=lambda *_: True, authorize_reads=permitted, fit_history=no_history,
                compaction_budget={"remaining":8, "tokens_remaining":48000})
            first = await context.fit_reads(sessions, **options)
            assert json.loads(first[3].content)["body_omitted"]
            assert json.loads(first[-1].content).get("body_omitted") is None
            assert json.loads(first[3].content)["source_read_interaction"] == 0
            if kind == "history":
                assert json.loads(first[3].content)["read_interaction"] == 7
            assert request_tokens(first, tools) <= inputs.CHAT_INPUT_LIMIT
            restored = await context.fit_reads(sessions, **options)
            assert [m.model_dump() for m in restored] == [m.model_dump() for m in first]
            async with sessions() as session:
                assert len(list(await session.scalars(select(ChatReadContextRow)))) == 1
                raw = await repository.read_interactions(session, identity)
                assert json.loads(raw[0][1]["content"]) == bodies[0]
        finally:
            await engine.dispose()
    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [None, "model", "commit", "permission", "no_gain"])
def test_summary_is_committed_before_use_and_failures_keep_originals(database, monkeypatch, failure):
    async def scenario():
        engine = create_async_engine(database)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            # 无可靠定位的正文不得移出，只能摘要完整交互。
            bodies = [dict(content="evidence "*600), dict(content="RECENT")]
            request, identity = await setup_reads(sessions, "unrecoverable", bodies)
            fixed, tools = inputs.entry_request(request.message, history=[], summary=None, memory_index=[])
            monkeypatch.setattr(inputs, "CHAT_INPUT_LIMIT", request_tokens(fixed, tools)+500)
            calls = []
            class Summarizer:
                async def summarize(self, previous, batch):
                    assert len(batch) == 1 and batch[0]["read_sequence"] == 0
                    assert len(batch[0]["read_messages"]) == 2
                    calls.append(batch)
                    if failure == "model":
                        raise RuntimeError("摘要失败")
                    return "无收益 "*3000 if failure == "no_gain" else "较早材料已分析；尚待核对，不能当作证据。"
            async def authorize(pairs):
                if calls and failure == "permission":
                    raise PermissionError("权限已撤销")
            def refuse_commit(*_):
                raise RuntimeError("模拟摘要提交中断")
            if failure == "commit":
                event.listen(ChatReadContextRow, "before_insert", refuse_commit)
            options = dict(actor="A", turn_id=identity, initial=fixed, tools=tools, reserve=0,
                agent=Summarizer(), authorize=lambda *_: True, authorize_reads=authorize, fit_history=no_history,
                compaction_budget={"remaining":8, "tokens_remaining":48000})
            try:
                if failure:
                    with pytest.raises((RuntimeError, PermissionError, ContextBudgetExceeded)):
                        await context.fit_reads(sessions, **options)
                else:
                    result = await context.fit_reads(sessions, **options)
                    assert len(result) == 5 and "有损摘要" in result[2].content
                    assert result[3].tool_calls[0]["id"] == result[4].tool_call_id
                    assert options["compaction_budget"]["remaining"] == 7
                    restored = await context.fit_reads(sessions, **options)
                    assert len(calls) == 1 and restored == result
            finally:
                if failure == "commit":
                    event.remove(ChatReadContextRow, "before_insert", refuse_commit)
            async with sessions() as session:
                contexts = list(await session.scalars(select(ChatReadContextRow)))
                assert len(contexts) == (0 if failure else 1)
                assert len(await repository.read_interactions(session, identity)) == 2
                if contexts:
                    assert json.loads(contexts[0].payload)["through"] == 0
                    assert hashlib.sha256(contexts[0].payload.encode()).hexdigest() == contexts[0].digest
        finally:
            await engine.dispose()
    asyncio.run(scenario())


def test_chat_loop_projects_current_notes_and_answers_without_summary(database, monkeypatch):
    async def scenario():
        engine = create_async_engine(database)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            notes = []
            async with sessions.begin() as session:
                for i in range(3):
                    notes.append(await personal.save_note(session, "A", NoteContent(title=f"主题{i}",
                        description="测试偏好", content="\n\n".join([f"note-{i} "*90]*5)), source_id=f"seed-{i}"))
            replies = []
            for i, note in enumerate(notes):
                response = tool_response("read_memory", {"note_id":note.note_id})
                response.tool_calls[0]["id"] = f"read-{i}"
                replies.append(response)
            model = SequenceModel([*replies, answer()])
            chat = ChatAgent("test", tool_model=model)
            app = service(sessions, None, chat)
            # 允许一个结果页；旧结果增长后必须投影，而不是增加摘要模型调用。
            fixed, tools = inputs.entry_request("结合三个偏好解释", history=[], summary=None,
                memory_index=[n.model_dump(exclude={"content"}) for n in notes], history_reader=True)
            monkeypatch.setattr(inputs, "CHAT_INPUT_LIMIT", request_tokens(fixed, tools)+estimate_tokens(notes[0].content)+1200)
            view = await app.prepare_entry(ChatRequest(request_id="loop", message="结合三个偏好解释"), actor="A")
            assert view.result.answer == "ok" and len(model.calls) == 4
            last = model.calls[-1]["messages"]
            assert any(m.type == "tool" and json.loads(m.content).get("body_omitted") for m in last)
            assert "note-2" in last[-1].content
            async with sessions() as session:
                assert len(await repository.read_interactions(session, view.turn_id)) == 3
                assert list(await session.scalars(select(ChatReadContextRow)))
        finally:
            await engine.dispose()
    asyncio.run(scenario())


@pytest.mark.parametrize("revoked", [False, True])
def test_current_turn_note_recall_preserves_original_version_and_checks_permission(database, revoked):
    async def scenario():
        engine = create_async_engine(database)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with sessions.begin() as session:
                note = await personal.save_note(session, "A", NoteContent(title="偏好", description="解释用",
                    content="原版本正文"), source_id="seed")
            class Reader:
                async def decide(self, message, **options):
                    saved = await options["read_memory"](note.note_id)
                    value = saved.model_dump(mode="json") | dict(start_paragraph=0, next_paragraph=None, total_paragraphs=1)
                    await options["record_read"](pair(0, "read_memory", value))
                    async with sessions.begin() as session:
                        await personal.save_note(session, "A", NoteContent(title="偏好", description="解释用",
                            content="新版本正文"), source_id="updated", note_id=note.note_id, expected_version=1)
                        if revoked:
                            await personal.set_settings(session, "A", MemorySettings(read_enabled=False))
                    if revoked:
                        with pytest.raises(PermissionError):
                            await options["read_history"](1, 1, 4000, 0, 0)
                    else:
                        recalled = await options["read_history"](1, 1, 4000, 0, 0)
                        assert recalled["historical_not_current"] and recalled["note"]["version"] == 1
                        assert recalled["note"]["content"] == "原版本正文"
                    return ChatDraft(answer="已验证版本及权限")
            view = await service(sessions, None, Reader()).prepare_entry(
                ChatRequest(request_id="recall", message="回查本轮读取"), actor="A")
            assert view.result.answer == "已验证版本及权限"
        finally:
            await engine.dispose()
    asyncio.run(scenario())

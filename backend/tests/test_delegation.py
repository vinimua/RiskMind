"""主会话回报和按需读取，不开放额外业务执行权限。"""
import asyncio
import json
import pytest
from langchain_core.messages import AIMessage, ToolMessage
from risk_platform.conversations.agent import ChatAgent
from risk_platform.conversations.delegation import DelegationMaterial
from test_personal_memory import SequenceModel, answer
from tool_model_helpers import tool_response


def test_parent_reads_formal_source_in_same_dialogue():
    model = SequenceModel([tool_response("read_investigation_result", {"result_id":"R"}), answer()])
    reads = []
    async def read(identity, start, budget):
        reads.append((identity,start,budget))
        return {"result_id":identity,"content":"正式来源正文"}
    report = {"result_ids":["R"],"answer":"已完成调查"}
    result = asyncio.run(ChatAgent("test", tool_model=model).decide("说明来源", history=[],
        memory_index=[], read_memory=None, investigation_id="I", investigation_report=report,
        read_investigation=read))
    assert result.answer == "ok" and reads[0][:2] == ("R",0)
    assert any(isinstance(item,ToolMessage) and "正式来源正文" in item.content
               for item in model.calls[-1]["messages"])
    declaration = next(t for t in model.calls[0]["tools"] if t["function"]["name"] == "read_investigation_result")
    assert set(declaration["function"]["parameters"]["properties"]) == {"result_id","start_item"}


@pytest.mark.parametrize("tool_call", [False, True])
def test_report_model_has_no_actions_and_rejects_tool_calls(tool_call):
    response = tool_response("start_investigation", {"model_id":"M"}) if tool_call else answer()
    model = SequenceModel([response])
    material = DelegationMaterial(investigation_id="I", question="调查 M", outcome="COMPLETED",
        observations=[],result_ids=[],execution_statuses=[])
    if tool_call:
        with pytest.raises(ValueError):
            asyncio.run(ChatAgent("test",tool_model=model).explain_delegation(material))
    else:
        assert asyncio.run(ChatAgent("test",tool_model=model).explain_delegation(material)) == "ok"
    assert "tools" not in model.calls[0]


def test_celery_scanner_only_delivers_stable_id(monkeypatch):
    from risk_platform.jobs import celery_app as jobs
    from risk_platform.conversations import delegation
    calls = []
    async def due(sessions):
        return ["delegation-1", "delegation-2"]
    monkeypatch.setattr(delegation, "due", due)
    monkeypatch.setenv("RISK_DATABASE_URL", "postgresql+psycopg://postgres@127.0.0.1:1/no_connection")
    monkeypatch.setattr(jobs.process_delegation,"delay",lambda identity:calls.append(identity))
    jobs.scan_delegations.run()
    assert calls == ["delegation-1", "delegation-2"]
    assert jobs.celery_app.conf.beat_schedule["recover-chat-delegations"]["schedule"] == 5


def test_summary_remote_authorization_uses_registered_callback_once(monkeypatch):
    from types import SimpleNamespace
    from risk_platform.entrypoints import EntryServices
    from risk_platform.execution import metrics
    reads = []
    async def remote(name, request):
        reads.append(name)
        raise PermissionError("远端数据权限已撤销")
    tools = (metrics.MetricsTool("A", "M", SimpleNamespace(call=remote)),)
    services = EntryServices(sessions=None, runner=None, chat_agent=None, tools_for=lambda *_:tools,
        authorize_resource=lambda *_:True, authorize_conversation=lambda *_:True)
    async def runtime(*args, **kwargs):
        # 这里只验证注册回调的选择，真实 Runtime 与权限由集成测试覆盖。
        from dataclasses import dataclass
        @dataclass
        class Runtime:
            tools: tuple = ()
            investigation: object = None
        return Runtime(investigation=SimpleNamespace(planning_input=None))
    monkeypatch.setattr(services, "_runtime", runtime)
    material = DelegationMaterial(investigation_id="I", question="调查", outcome="COMPLETED",
        observations=[], result_ids=[], execution_statuses=[{"tool_name":"list_metric_definitions","status":"REJECTED"}, {"tool_name":"list_metric_definitions","status":"SUCCEEDED"}])
    with pytest.raises(PermissionError):
        asyncio.run(services.authorize_delegation_remote("A", "I", material))
    assert reads == ["list_metric_definitions"]


@pytest.mark.parametrize("status", ["REJECTED", "FAILED"])
def test_report_without_remote_data_does_not_need_mcp(status, monkeypatch):
    from risk_platform.entrypoints import EntryServices
    services = EntryServices(sessions=None,runner=None,chat_agent=None,tools_for=lambda *_:(),
        authorize_resource=lambda *_:True,authorize_conversation=lambda *_:True)
    async def forbidden(*args,**options):
        pytest.fail("不含远端数据时不应请求远端授权")
    monkeypatch.setattr(services,"_runtime",forbidden)
    material = DelegationMaterial(investigation_id="I",question="调查",outcome="COMPLETED",observations=[],result_ids=[],
        execution_statuses=[{"tool_name":"query_model_metrics","status":status}])
    asyncio.run(services.authorize_delegation_remote("A","I",material))


@pytest.mark.parametrize("endpoint", ["single", "list"])
@pytest.mark.parametrize("revoked", ["conversation", "source", None])
def test_report_rechecks_local_permissions_after_remote_wait(endpoint, revoked, monkeypatch):
    from types import SimpleNamespace
    from risk_platform.entrypoints import EntryServices
    from risk_platform.conversations import delegation
    from risk_platform.conversations.models import ConversationRow
    events = []
    active = True
    work,report = SimpleNamespace(delegation_id="D",phase="DONE",cancel_requested=False,error=None),SimpleNamespace()
    class Session:
        async def __aenter__(self): return self
        async def __aexit__(self,*args): pass
        async def get(self,model,key):
            assert model is ConversationRow
            return SimpleNamespace(owner_id="A")
        async def execute(self,query):
            return SimpleNamespace(one_or_none=lambda:(work,report),all=lambda:[(work,report)])
    def authorize(*args):
        events.append("conversation")
        return active or revoked != "conversation"
    services = EntryServices(sessions=Session,runner=None,chat_agent=None,tools_for=lambda *_:(),
        authorize_resource=lambda *_:True,authorize_conversation=authorize)
    async def load(*args,**kwargs): return None
    async def sources(*args):
        events.append("source")
        if not active and revoked == "source": raise PermissionError("来源已撤权")
    material = DelegationMaterial(investigation_id="I",question="调查",outcome="COMPLETED",observations=[],execution_statuses=[],result_ids=[])
    async def read(session,*args):
        await sources(session)
        return {"report_id":"R","answer":"正式回报"},material
    async def remote(*args):
        nonlocal active
        events.append("remote")
        active = False
    async def association(*args): return "A","C","I","调查"
    monkeypatch.setattr(services,"_load_runtime",load)
    monkeypatch.setattr(services,"_read_delegation_report",read)
    monkeypatch.setattr(services,"authorize_delegation_sources",sources)
    monkeypatch.setattr(services,"authorize_delegation_remote",remote)
    monkeypatch.setattr(delegation,"association",association)
    async def scenario():
        if endpoint == "single": return await services.investigation_report("A","C","I")
        return await services.delegations("C",actor="A")
    if revoked:
        with pytest.raises(PermissionError): asyncio.run(scenario())
    else:
        assert asyncio.run(scenario())
    assert "conversation" in events[events.index("remote")+1:]
    if revoked != "conversation": assert events[-1] == "source"

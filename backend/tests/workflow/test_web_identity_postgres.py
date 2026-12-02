from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from postgres_support import database, pytestmark, run
from risk_platform import bootstrap, web_app
from risk_platform.conversations.contracts import ToolInvocation
from risk_platform.conversations.models import ConversationRow
from risk_platform.web_identity import Account, create_account
from risk_platform.workflow.persistence import repository as ledger
from risk_platform.workflow.persistence.contracts import InvestigationRecord, RoundRecord
from test_runtime import planning


def test_web_lists_and_direct_access_follow_identity(database, monkeypatch):
    async def seed(sessions):
        async with sessions.begin() as session:
            session.add_all([ConversationRow(conversation_id="alice-chat", owner_id="legacy-a"),
                             ConversationRow(conversation_id="bob-chat", owner_id="legacy-b")])
            await ledger.register_investigation(session, InvestigationRecord(
                investigation_id="case-1", created_by="former-actor", planning_input=planning()))
            await ledger.register_round(session, RoundRecord(investigation_id="case-1", round_id="round-1", round_number=1))
    run(database, seed)

    async def aclose():
        pass

    class Chat:
        async def decide(self, message, **options):
            from risk_platform.conversations.tools import ENTRY_TOOL_NAMES
            assert options["tool_names"] == ENTRY_TOOL_NAMES
            return ToolInvocation(call_id="proposal", name="start_investigation", arguments={"model_id": "M"})

    investigator = SimpleNamespace(client=SimpleNamespace(close=lambda: None),
                                   tool_model=SimpleNamespace(root_async_client=SimpleNamespace(close=aclose)))
    monkeypatch.setattr(bootstrap, "create_llm_agents", lambda: (Chat(), investigator))
    monkeypatch.setenv("RISK_WEB_ORIGIN", "https://risk.test")
    monkeypatch.setenv("RISK_ALLOWED_MODEL_IDS", '["M"]')
    monkeypatch.setenv("RISK_KNOWLEDGE_PROFILE", "parent-child-v1")
    monkeypatch.delenv("RISK_METRICS_MCP_URL", raising=False)
    monkeypatch.delenv("RISK_METRICS_MCP_TOKEN", raising=False)
    monkeypatch.delenv("RISK_REPORT_DIRECTORY", raising=False)
    engine = create_engine(database)
    try:
        sessions = sessionmaker(engine)
        password = "strong example password"
        for name, actor, role in (("alice", "legacy-a", "user"), ("bob", "legacy-b", "user"), ("admin", "admin-id", "admin")):
            create_account(sessions, name, password, actor_id=actor, role=role)
        with TestClient(web_app.create_web_app(), base_url="https://risk.test") as client:
            origin = {"Origin": "https://risk.test"}
            assert client.post("/auth/login", json={"username": "alice", "password": password}).status_code == 403
            assert client.post("/auth/register", headers=origin,
                               json={"username": "spoof", "password": password, "role": "admin"}).status_code == 422
            assert client.get("/investigations").status_code == 401
            for name, own, other in (("alice", "alice-chat", "bob-chat"), ("bob", "bob-chat", "alice-chat")):
                assert client.post("/auth/login", headers=origin, json={"username": name, "password": password}).status_code == 204
                assert [item["conversation_id"] for item in client.get("/chat/conversations").json()["items"]] == [own]
                assert client.get(f"/chat/conversations/{other}/history").status_code == 404
                assert client.get("/investigations").status_code == 403
                assert client.get("/investigations/case-1").status_code == 403
                assert client.get("/investigations/case-1/tasks").status_code == 403
                proposed = client.post("/chat/messages", headers=origin, json={
                    "request_id": "start-chat", "conversation_id": own, "message": "Investigate M"})
                assert proposed.status_code == 202
                assert proposed.json()["status"] == "PENDING_CONFIRMATION"
                view = proposed.json()
                decision = {"invocation_id": view["invocation_id"], "decision_digest": view["decision_digest"], "confirmed": True}
                assert client.post(f"/chat/turns/{view['turn_id']}/confirmation", headers=origin, json=decision).status_code == 403
                assert client.post(f"/chat/turns/{view['turn_id']}/confirmation", headers=origin,
                                   json={**decision, "confirmed": False}).status_code == 200
                targeted = client.post("/chat/messages", headers=origin, json={
                    "request_id": "read-case", "conversation_id": own, "message": "Read case-1",
                    "investigation_id": "case-1"})
                assert targeted.status_code == 403
            assert client.post("/auth/login", headers=origin, json={"username": "admin", "password": password}).status_code == 204
            assert client.get("/chat/conversations").json()["items"] == []
            assert client.get("/investigations").json()["items"][0]["created_by"] == "former-actor"
            assert client.get("/investigations/case-1").status_code == 200
            with sessions.begin() as session:
                session.scalar(select(Account).where(Account.username == "admin")).role = "user"
            assert client.get("/investigations/case-1").status_code == 403
            assert client.get("/investigations/case-1/tasks").status_code == 403
    finally:
        engine.dispose()

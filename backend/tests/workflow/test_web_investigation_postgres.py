"""Cookie-authenticated web confirmation and persisted worker/report chain; synthetic models and retrieval."""
import asyncio
from functools import partial
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from postgres_support import database, pytestmark
from workflow_runner_support import resources, retrieval
from test_entrypoints_postgres import Planner, service
from test_entry_actions_postgres import proposal
from test_delegation_postgres import Parent
from delegation_helpers import process
from risk_platform import bootstrap, web_app
from risk_platform.conversations.delegation import DelegationRow, DelegationReportRow
from risk_platform.web_identity import Account, create_account
from risk_platform.workflow.persistence.models import InvestigationRow


def test_web_confirmation_worker_report_and_repeated_delivery(database, monkeypatch):
    parent, agent = Parent(proposal()), Planner()
    retrieval(monkeypatch, agent)

    async def close():
        pass

    cleanup = SimpleNamespace(client=SimpleNamespace(close=lambda: None),
        tool_model=SimpleNamespace(root_async_client=SimpleNamespace(close=close)))
    monkeypatch.setattr(bootstrap, "create_llm_agents", lambda: (parent, cleanup))
    monkeypatch.setenv("RISK_WEB_ORIGIN", "https://risk.test")
    monkeypatch.setenv("RISK_ALLOWED_MODEL_IDS", '["M"]')
    monkeypatch.setenv("RISK_KNOWLEDGE_PROFILE", "parent-child-v1")
    for variable in ("RISK_METRICS_MCP_URL", "RISK_METRICS_MCP_TOKEN", "RISK_REPORT_DIRECTORY"):
        monkeypatch.delenv(variable, raising=False)
    engine = create_engine(database)
    sessions = sessionmaker(engine)
    password = "test-only-password-2026"
    create_account(sessions, "admin", password, role="admin", actor_id="web-admin")
    create_account(sessions, "other", password, actor_id="other")
    try:
        app = web_app.create_web_app()
        with TestClient(app, base_url="https://risk.test") as client:
            headers = {"Origin": "https://risk.test"}
            assert client.post("/auth/login", headers=headers, json={"username": "admin", "password": password}).status_code == 204
            body = {"request_id": "web-investigate", "model_id": "M", "message": "Investigate M"}
            proposal_response = client.post("/chat/messages", headers=headers, json=body)
            assert proposal_response.status_code == 202
            pending = proposal_response.json()
            assert pending["status"] == "PENDING_CONFIRMATION" and agent.events == []
            with sessions() as session:
                assert list(session.scalars(select(InvestigationRow))) == []
            assert client.get("/chat/requests/web-investigate").json() == pending
            choice = {"invocation_id": pending["invocation_id"], "decision_digest": pending["decision_digest"], "confirmed": True}
            path = f"/chat/turns/{pending['turn_id']}/confirmation"
            accepted = client.post(path, headers=headers, json=choice)
            assert accepted.status_code == 200 and accepted.json()["status"] == "SUCCEEDED"
            assert client.post(path, headers=headers, json=choice).json() == accepted.json()
            with sessions() as session:
                assert len(list(session.scalars(select(InvestigationRow)))) == 1
                work_id = session.scalar(select(DelegationRow.delegation_id))
            assert agent.events == []  # Confirmation only registers the work; it does not run the graph in HTTP.
            conversation_id = pending["conversation_id"]
            report_path = f"/chat/conversations/{conversation_id}/delegations"
            assert client.get(report_path).json()[0]["status"] == "RUN"

            async def execute():
                async with resources(database, agent, setup=True) as (worker_sessions, _, runner):
                    worker = service(worker_sessions, runner, parent)
                    identity = app.state.web_identity
                    worker.authorize_resource = partial(identity.authorize_delegation, allowed_models=("M",), action_permissions=())
                    worker.authorize_conversation = identity.authorize_conversation
                    await process(worker, work_id)
                    await process(worker, work_id)
                    before = list(agent.events)
                    await process(worker, work_id)
                    assert agent.events == before and parent.reports == 1
            asyncio.run(execute())
            report = client.get(report_path).json()[0]
            assert report["status"] == "DONE" and report["message"]["sources"]
            tasks = client.get(f"/investigations/{pending['investigation_id']}/tasks").json()
            assert len(tasks) == 2 and all(task["status"] == "COMPLETED" for task in tasks)
            detail_path = f"/investigations/{pending['investigation_id']}"
            assert client.get(detail_path).json()["conversation_id"] == conversation_id
            with sessions() as session:
                assert len(list(session.scalars(select(DelegationReportRow)))) == 1
            assert client.post("/auth/login", headers=headers, json={"username": "other", "password": password}).status_code == 204
            assert client.get(report_path).status_code == 404
            assert client.post(path, headers=headers, json=choice).status_code == 403
            with sessions.begin() as session:
                session.get(Account, "other").role = "admin"
            # A different administrator may read the case, but receives no link into the owner's conversation.
            assert client.get(detail_path).json()["conversation_id"] is None
            assert client.get(report_path).status_code == 404
            assert client.post("/auth/login", headers=headers, json={"username": "admin", "password": password}).status_code == 204
            with sessions.begin() as session:
                session.get(Account, "web-admin").role = "user"
            assert client.get(report_path).status_code == 403
    finally:
        engine.dispose()

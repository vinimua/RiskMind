"""Lost HTTP responses are recovered by actor-scoped request identity, without model reexecution."""
import asyncio

import httpx

from postgres_support import database, pytestmark
from workflow_runner_support import resources
from test_entrypoints_postgres import Planner, service
from risk_platform.conversations.contracts import ChatDraft
from risk_platform.main import create_app


def test_request_lookup_during_execution_after_failure_and_after_success(database):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        class Chat:
            calls = 0
            fail = True

            async def decide(self, message, **kwargs):
                self.calls += 1
                entered.set()
                await release.wait()
                if self.fail:
                    raise TimeoutError("private provider details")
                return ChatDraft(answer="Saved answer")

        async with resources(database, Planner(), setup=True) as (sessions, _, runner):
            chat = Chat()
            services = service(sessions, runner, chat)
            api = create_app(entry_services=services, authenticate=lambda r: r.headers.get("test-actor", "A"))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
                body = {"request_id": "lost-response", "message": "hello"}
                assert (await client.get("/chat/requests/lost-response")).status_code == 404
                running = asyncio.create_task(client.post("/chat/messages", json=body))
                await asyncio.wait_for(entered.wait(), 10)
                try:
                    view = await client.get("/chat/requests/lost-response")
                    assert view.status_code == 202 and view.json()["status"] == "DECIDING"
                    assert (await client.get("/chat/requests/lost-response", headers={"test-actor": "B"})).status_code == 404
                    assert (await client.post("/chat/messages", json=body)).status_code == 409
                    assert chat.calls == 1
                finally:
                    release.set()
                failed = await running
                assert failed.status_code == 503 and failed.json()["status"] == "FAILED"
                assert "private" not in failed.text
                assert (await client.get("/chat/requests/lost-response")).json() == failed.json()
                assert (await client.post("/chat/messages", json=body)).json() == failed.json()
                assert chat.calls == 1
                chat.fail = False
                retried = await client.post("/chat/messages", json={**body, "request_id": "explicit-retry",
                    "conversation_id": failed.json()["conversation_id"]})
                assert retried.status_code == 200
                assert (await client.get("/chat/requests/explicit-retry")).json() == retried.json()
                assert chat.calls == 2
                history = await client.get(f"/chat/conversations/{retried.json()['conversation_id']}/history")
                assert history.json()["turns"][0]["assistant"] == "Saved answer"
                services.authorize_conversation = lambda *_: False
                assert (await client.get("/chat/requests/explicit-retry")).status_code == 403

    asyncio.run(scenario())

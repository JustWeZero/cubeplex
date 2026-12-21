"""A supervisor and a directly addressed assignment must call the same published worker."""

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import select

from cubeplex.config import config
from cubeplex.credentials.dependencies import build_credential_service
from cubeplex.credentials.exceptions import CredentialInUseError
from cubeplex.models import ExternalOperation
from cubeplex.models.agent_role import AgentDefinition, AgentPolicy
from cubeplex.workers.step import execute_step
from tests.e2e.conftest import create_worker_conversation
from tests.e2e.external_fixtures import Clients, claim_external
from tests.e2e.test_supervisor_delivery import call, claim, tools_for


async def test_specialist_dispatch(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    (admin, ws, uid), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    conversations = base + "/conversations"
    endpoint = "https://10.2.3.5/v1"
    draft = {"name": "Ask", "protocol": "chatflow", "endpoint": endpoint, "api_key": "first-key"}
    path = base + "/external-workers"
    agent = (await admin.post(path, json=draft)).json()["id"]
    path += "/" + agent

    async def publish(url: str) -> None:
        with respx.mock as network:
            network.route(url__startswith="http://test/").pass_through()
            network.get(url + "/info").respond(json={"mode": "advanced-chat"})
            network.get(url + "/parameters").respond(json={"user_input_form": []})
            assert (await admin.post(path + "/check")).is_success
            published = await admin.post(path + "/publish")
            assert published.is_success, published.text

    await publish(endpoint)
    body = {"content": "question", "client_message_id": "direct", "agent_id": agent}
    outside = await create_worker_conversation(member, conversations)
    rejected = await member.post(
        conversations + "/" + outside.json()["id"] + "/messages", json=body
    )
    assert rejected.status_code == 404
    conv = await create_worker_conversation(member, conversations, external_id=agent)
    assert conv.is_success, conv.text
    messages = conversations + "/" + conv.json()["id"] + "/messages"
    direct = await member.post(messages, json=body)
    assert direct.is_success, direct.text
    root = await member.post(messages, json={"content": "start", "client_message_id": "root"})
    tools = await tools_for(
        session_factory, member, await claim(session_factory, root.json()["attempt_id"])
    )
    catalog = await call(tools["list_agents"])
    assert [row["agent_id"] for row in catalog["agents"]] == [agent]
    assert endpoint not in str(catalog) and "credential" not in str(catalog)
    async with session_factory() as db:
        worker = await db.get(AgentDefinition, agent)
        assert worker and worker.credential_id
        old_key = worker.credential_id

    assert (await admin.delete(path)).status_code == 409

    # Republishing must not redirect work already delegated or change the parent's candidates.
    new_url = "https://10.2.3.6/v1"
    changed = {**draft, "api_key": "second-key", "endpoint": new_url}
    assert (await admin.put(path + "/draft", json=changed)).is_success
    await publish(new_url)
    child = await call(tools["delegate_task"], agent_id=agent, content="ask", wake_on_result=True)
    child = (await member.get(base + "/tasks/" + child["task_id"])).json()
    transport = admin._transport
    assert isinstance(transport, httpx.ASGITransport)
    async with session_factory() as db:
        op = await db.scalar(
            select(ExternalOperation).where(ExternalOperation.task_id == child["task_id"])
        )
        assert op and op.target == agent
        vault = build_credential_service(
            db, transport.app.state.encryption_backend, org_id=op.org_id, actor_user_id=uid
        )
        with pytest.raises(CredentialInUseError, match="unresolved"):
            await vault.stage_delete(credential_id=old_key)

    for record in [direct.json(), child]:
        with respx.mock as network:
            network.get(endpoint + "/info").respond(json={"mode": "advanced-chat"})
            network.get(endpoint + "/parameters").respond(json={"user_input_form": []})
            network.post(endpoint + "/chat-messages").respond(
                headers={"content-type": "text/event-stream"},
                text=(
                    'data: {"event":"workflow_started","task_id":"first"}\n\n'
                    'data: {"event":"message","answer":"sent"}\n\n'
                    'data: {"event":"message_end","conversation_id":"remote"}\n\n'
                    'data: {"event":"workflow_finished","data":{"status":"succeeded"}}\n\n'
                ),
            )
            await execute_step(await claim_external(session_factory, record))
            assert all(
                c.request.headers["authorization"] == "Bearer first-key" for c in network.calls
            )
        result = (await member.get(base + "/tasks/" + record["task_id"])).json()
        assert result["status"] == "completed" and result["result_ref"]

    async with session_factory.begin() as db:
        policy = await db.scalar(select(AgentPolicy).where(AgentPolicy.agent_id == agent))
        assert policy
        policy.enabled = False
    assert (
        await member.post(messages, json={**body, "client_message_id": "disabled"})
    ).status_code == 404
    async with session_factory.begin() as db:
        policy = await db.scalar(select(AgentPolicy).where(AgentPolicy.agent_id == agent))
        assert policy
        policy.enabled = True
        policy.member_access = "selected"
        policy.allowed_user_ids = [uid]
    assert (
        await member.post(messages, json={**body, "client_message_id": "revoked"})
    ).status_code == 404

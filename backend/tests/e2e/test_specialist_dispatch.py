"""A supervisor and a directly addressed assignment must call the same published worker."""

import json

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col, select

from cubeplex.config import config
from cubeplex.credentials.dependencies import build_credential_service
from cubeplex.credentials.exceptions import CredentialInUseError
from cubeplex.models import ExternalOperation
from cubeplex.models.agent_role import AgentDefinition, AgentPolicy
from cubeplex.models.conversation_event import ConversationEvent
from cubeplex.streams import worker_fragments
from cubeplex.streams.task_history import event_fields
from cubeplex.workers.step import execute_step
from tests.e2e.conftest import create_worker_conversation
from tests.e2e.external_fixtures import Clients, claim_external
from tests.e2e.test_supervisor_delivery import call, claim, tools_for


async def published_chatflow(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
) -> str:
    (admin, ws, _), _ = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    endpoint = "https://10.2.3.5/v1"
    draft = {"name": "Ask", "protocol": "chatflow", "endpoint": endpoint, "api_key": "first-key"}
    path = base + "/external-workers"
    agent = (await admin.post(path, json=draft)).json()["id"]
    path += "/" + agent

    await publish(admin, path, endpoint)
    return agent


async def publish(admin: httpx.AsyncClient, path: str, url: str) -> None:
    with respx.mock as network:
        network.route(url__startswith="http://test/").pass_through()
        network.get(url + "/info").respond(json={"mode": "advanced-chat"})
        network.get(url + "/parameters").respond(json={"user_input_form": []})
        assert (await admin.post(path + "/check")).is_success
        published = await admin.post(path + "/publish")
        assert published.is_success, published.text


async def test_direct_agent_form(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    endpoint = "https://10.2.3.5/v1"
    draft = {"name": "Ask", "protocol": "agent", "endpoint": endpoint, "api_key": "first-key"}
    path = base + "/external-workers"
    agent = (await admin.post(path, json=draft)).json()["id"]
    path += "/" + agent
    with respx.mock as network:
        network.route(url__startswith="http://test/").pass_through()
        network.get(endpoint + "/info").respond(json={"mode": "agent"})
        params = network.get(endpoint + "/parameters").respond(json={"user_input_form": []})
        assert (await admin.post(path + "/check")).is_success
        assert (await admin.post(path + "/publish")).is_success
        fields = [
            {"text-input": {"variable": "query", "required": True}},
            {"checkbox": {"variable": "active", "required": True}},
            {"number": {"variable": "count", "required": True, "default": 0}},
        ]
        params.respond(json={"user_input_form": fields, "opening_statement": "Welcome"})
        created = await member.post(f"{base}/conversations?direct_agent_id={agent}")
        assert created.is_success, created.text
        form = created.json()["agent_form"]
        assert form["user_input_form"] == fields and form["opening_statement"] == "Welcome"
        chat = base + "/conversations/" + created.json()["id"]
        assert (await member.get(chat)).json()["agent_form"] == form
        body = {"content": "hello", "client_message_id": "first"}
        assert (await member.post(chat + "/messages", json=body)).status_code == 409
        values = {"query": "field", "active": False}
        sent = await member.post(chat + "/messages", json={**body, "inputs": values})
        assert sent.is_success, sent.text
        route = network.post(endpoint + "/chat-messages").respond(
            headers={"content-type": "text/event-stream"},
            text=(
                'data: {"event":"agent_thought","tool_activity":{"id":"private:a",'
                '"tool_name":"lookup","status":"running"}}\n\n'
                'data: {"event":"agent_thought","tool_activity":{"id":"private:b",'
                '"tool_name":"lookup","status":"running"}}\n\n'
                'data: {"event":"agent_thought","tool_activity":{"id":"private:a",'
                '"tool_name":"lookup","status":"failed","error":"private"}}\n\n'
                'data: {"event":"agent_message","task_id":"first","answer":"draft<thi"}\n\n'
                'data: {"event":"agent_message","answer":"nk>private</think>!"}\n\n'
                'data: {"event":"message","answer":"sent"}\n\n'
                'data: {"event":"message_end","conversation_id":"remote"}\n\n'
            ),
        )
        await execute_step(await claim_external(session_factory, sent.json()))
        payload = json.loads(route.calls.last.request.content)
        assert payload["inputs"] == {**values, "count": 0}
        assert payload["query"] == "hello" and payload["response_mode"] == "streaming"
        assert await worker_fragments.read(sent.json()["attempt_id"], 0) == ["sent"]
        history = (await member.get(chat + "/bootstrap")).json()
        assert history["tasks"][0]["result"] == "sent"
        async with session_factory() as db:
            events = await db.scalars(
                select(ConversationEvent)
                .where(
                    ConversationEvent.attempt_id == sent.json()["attempt_id"],
                    ConversationEvent.event_type == "tool_activity",
                )
                .order_by(col(ConversationEvent.durable_seq))
            )
            assert [event_fields(event) for event in events] == [
                {"position": 1, "name": "lookup", "status": "running"},
                {"position": 2, "name": "lookup", "status": "running"},
                {"position": 1, "name": "lookup", "status": "failed", "reason": "failed"},
            ]
        assert history["tasks"][0]["tool_calls"] == [
            {"position": 1, "name": "lookup", "status": "failed", "reason": "failed"},
            {"position": 2, "name": "lookup", "status": "unknown"},
        ]
        assert "draft" not in json.dumps(history) and "private" not in json.dumps(history)
        assert history["tasks"][0]["result_ref"]

        latest = [{"number": {"variable": "new", "required": True}}]
        params.respond(json={"user_input_form": latest})
        assert (await admin.post(path + "/check")).is_success
        assert (await admin.post(path + "/publish")).is_success
        follow = {"content": "continue", "client_message_id": "next"}
        sent = await member.post(chat + "/messages", json=follow)
        assert sent.is_success, sent.text
        await execute_step(await claim_external(session_factory, sent.json()))
        assert route.call_count == 2
        assert json.loads(route.calls.last.request.content) == {
            **payload,
            "conversation_id": "remote",
            "query": "continue",
        }
        changed = {**follow, "client_message_id": "edit", "inputs": {**values, "query": "other"}}
        assert (await member.post(chat + "/messages", json=changed)).status_code == 409
        fresh = await member.post(f"{base}/conversations?direct_agent_id={agent}")
        assert fresh.json()["agent_form"]["user_input_form"] == latest
        assert (await member.get(chat)).json()["agent_form"]["user_input_form"] == fields
        new_chat = base + "/conversations/" + fresh.json()["id"]
        start = {**body, "inputs": {"new": 23}}
        sent = await member.post(new_chat + "/messages", json=start)
        assert sent.is_success, sent.text
        await execute_step(await claim_external(session_factory, sent.json()))
        assert route.call_count == 3
        request = json.loads(route.calls.last.request.content)
        assert "conversation_id" not in request and request["user"] != payload["user"]
        assert request["inputs"] == {"new": 23}

        # A publication between opening the form and submitting it invalidates the draft.
        stale = await member.post(f"{base}/conversations?direct_agent_id={agent}")
        stale_chat = base + "/conversations/" + stale.json()["id"]
        sent = await member.post(stale_chat + "/messages", json=start)
        assert sent.is_success, sent.text
        params.respond(json={"user_input_form": fields})
        await execute_step(await claim_external(session_factory, sent.json()))
        assert route.call_count == 3

        updated = {**draft, "api_key": "second-key"}
        assert (await admin.put(path + "/draft", json=updated)).is_success
        assert (await admin.post(path + "/check")).is_success
        assert (await admin.post(path + "/publish")).is_success
        follow["client_message_id"] = "rotated"
        assert (await member.post(chat + "/messages", json=follow)).status_code == 409
        assert route.call_count == 3


async def test_direct_chatflow(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    (admin, ws, uid), (member, _, _) = four_layer_admin_and_member
    agent = await published_chatflow(four_layer_admin_and_member, monkeypatch)
    base = f"/api/v1/ws/{ws}/conversations"
    url = f"{base}?direct_agent_id={agent}"
    catalog = (await member.get(f"/api/v1/ws/{ws}/external-workers")).json()
    assert any(row["id"] == agent and row["protocol"] == "chatflow" for row in catalog)
    assert (await member.post(url + "&multi_agent=true&superagent_id=other")).status_code == 409
    created = await member.post(url)
    assert created.is_success, created.text
    chat = base + "/" + created.json()["id"]
    assert created.json()["direct_agent_id"] == agent and not created.json()["superagent_id"]
    first = {"content": "hello", "client_message_id": "first"}
    forged = await member.post(chat + "/messages", json={**first, "agent_id": "other"})
    assert forged.status_code == 409

    async def send(path: str, key: str, *, other: bool = False) -> dict[str, str]:
        client = admin if other else member
        sent = await client.post(path + "/messages", json={**first, "client_message_id": key})
        assert sent.is_success, sent.text
        with respx.mock as network:
            endpoint = "https://10.2.3.5/v1"
            network.get(endpoint + "/info").respond(json={"mode": "advanced-chat"})
            network.get(endpoint + "/parameters").respond(json={"user_input_form": []})
            route = network.post(endpoint + "/chat-messages").respond(
                headers={"content-type": "text/event-stream"},
                text=(
                    'data: {"event":"workflow_started","task_id":"first"}\n\n'
                    'data: {"event":"message","answer":"sent"}\n\n'
                    'data: {"event":"message_end","conversation_id":"remote"}\n\n'
                    'data: {"event":"workflow_finished","data":{"status":"succeeded"}}\n\n'
                ),
            )
            await execute_step(await claim_external(session_factory, sent.json()))
            payload: dict[str, str] = json.loads(route.calls.last.request.content)
            return payload

    original = await send(chat, "first")
    assert (await member.get(chat)).json()["direct_agent_id"] == agent
    assert (await member.get(chat + "/bootstrap")).json()["tasks"][0]["result_ref"]
    following = await send(chat, "second")
    assert following["conversation_id"] == "remote" and original["user"] == following["user"]
    separate = await send(base + "/" + (await admin.post(url)).json()["id"], "first", other=True)
    assert not separate.get("conversation_id") and separate["user"] != original["user"]
    async with session_factory.begin() as db:
        policy = await db.scalar(select(AgentPolicy).where(AgentPolicy.agent_id == agent))
        assert policy
        policy.member_access = "selected"
        policy.allowed_user_ids = [uid]
    assert (await member.post(url)).status_code == 404
    for key in ("first", "new"):
        denied = await member.post(chat + "/messages", json={**first, "client_message_id": key})
        assert denied.status_code == 404


async def test_specialist_dispatch(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    (admin, ws, uid), (member, _, _) = four_layer_admin_and_member
    base = f"/api/v1/ws/{ws}"
    conversations = base + "/conversations"
    endpoint = "https://10.2.3.5/v1"
    draft = {"name": "Ask", "protocol": "chatflow", "endpoint": endpoint, "api_key": "first-key"}
    agent = await published_chatflow(four_layer_admin_and_member, monkeypatch)
    path = base + "/external-workers/" + agent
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
    await publish(admin, path, new_url)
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


@pytest.mark.parametrize("protocol", ["workflow", "hermes", "a2a"])
async def test_single_run(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
    protocol: str,
) -> None:
    from tests.e2e.external_fixtures import publish_specialist
    from tests.unit.test_hermes import capabilities

    (admin, ws, uid), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    endpoint = "https://10.2.3.5"
    draft = {"name": "Run", "protocol": protocol, "endpoint": endpoint, "api_key": "first-key"}
    workers = base + "/external-workers"
    mapping = {"input_mapping": {"price": "amount"}} if protocol == "workflow" else {}
    created = await admin.post(workers, json={**draft, **mapping})
    assert created.is_success, created.text
    agent = created.json()["id"]
    await publish_specialist(admin, workers + "/" + agent)
    url = base + "/conversations?direct_agent_id=" + agent
    opened = await member.post(url)
    assert opened.is_success, opened.text
    chat = base + "/conversations/" + opened.json()["id"]
    form = opened.json()["single_run"]
    assert form["protocol"] == protocol
    inputs = {"amount": 0} if protocol == "workflow" else {}
    assert list(form["fields"]) == list(inputs)
    body = {"content": "run", "client_message_id": "first", "inputs": inputs}
    sent = await member.post(chat + "/messages", json=body)
    assert sent.is_success, sent.text
    with respx.mock as network:
        if protocol == "workflow":
            network.get(endpoint + "/info").respond(json={"mode": "workflow"})
            fields = [{"number": {"variable": "price", "required": True}}]
            network.get(endpoint + "/parameters").respond(json={"user_input_form": fields})
            done = {
                "event": "workflow_finished",
                "data": {"status": "succeeded", "outputs": {"total": 0}},
            }
            post = network.post(endpoint + "/workflows/run").respond(
                headers={"content-type": "text/event-stream"}, text=f"data: {json.dumps(done)}\n\n"
            )
        elif protocol == "a2a":
            interface = {"url": endpoint, "protocolBinding": "HTTP+JSON", "protocolVersion": "1.0"}
            network.get(endpoint + "/.well-known/agent-card.json").respond(
                json={"supportedInterfaces": [interface], "defaultInputModes": ["text/plain"]}
            )
            task = {
                "id": "job",
                "contextId": "ctx",
                "status": {"state": "TASK_STATE_COMPLETED"},
                "artifacts": [{"artifactId": "result", "parts": [{"text": "ok"}]}],
            }
            post = network.post(endpoint + "/message:send").respond(json={"task": task})
        else:
            info = capabilities()
            info["features"]["run_events_sse"] = False
            network.get(endpoint + "/v1/capabilities").respond(json=info)
            post = network.post(endpoint + "/v1/runs").respond(json={"run_id": "job"})
            network.get(endpoint + "/v1/runs/job").mock(
                side_effect=lambda request: httpx.Response(
                    200,
                    json={
                        "run_id": "job",
                        "status": "completed",
                        "output": "ok",
                        "session_id": json.loads(post.calls.last.request.content)["session_id"],
                    },
                )
            )
        await execute_step(await claim_external(session_factory, sent.json()))
        assert post.call_count == 1
        if protocol == "workflow":
            assert json.loads(post.calls.last.request.content)["inputs"] == {"price": 0}
    assert (await member.get(chat + "/bootstrap")).json()["tasks"][0]["result_ref"]
    again = await member.post(chat + "/messages", json={**body, "client_message_id": "new"})
    assert again.status_code == 409
    async with session_factory.begin() as db:
        policy = await db.scalar(select(AgentPolicy).where(AgentPolicy.agent_id == agent))
        assert policy
        policy.member_access = "selected"
        policy.allowed_user_ids = [uid]
    assert (await member.post(url)).status_code == 404


async def test_direct_agent_files(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    endpoint = "https://10.2.3.5/v1"
    draft = {"name": "Ask", "protocol": "agent", "endpoint": endpoint, "api_key": "first-key"}
    path = base + "/external-workers"
    agent = (await admin.post(path, json=draft)).json()["id"]
    path += "/" + agent
    with respx.mock as network:
        network.route(url__startswith="http://test/").pass_through()
        network.get(endpoint + "/info").respond(json={"mode": "agent"})
        params = network.get(endpoint + "/parameters").respond(json={"user_input_form": []})
        assert (await admin.post(path + "/check")).is_success
        assert (await admin.post(path + "/publish")).is_success
        limits = {
            "allowed_file_types": ["document"],
            "allowed_file_extensions": [".md"],
            "allowed_file_upload_methods": ["local_file"],
        }
        fields = [
            {"file": {**limits, "variable": "report", "required": True}},
            {"file-list": {**limits, "variable": "notes", "required": False, "max_length": 2}},
        ]
        params.respond(
            json={
                "user_input_form": fields,
                "file_upload": {**limits, "enabled": True, "number_limits": 1},
                "system_parameters": {"file_size_limit": 1},
            }
        )
        url = f"{base}/conversations?direct_agent_id={agent}"
        created = await member.post(url)
        chat = base + "/conversations/" + created.json()["id"]

        async def attach(topic: str, name: str) -> str:
            result = await member.post(
                topic + "/attachments", files={"file": (name, b"# agenda", "text/markdown")}
            )
            assert result.is_success, result.text
            return str(result.json()["id"])

        first, second = await attach(chat, "report.md"), await attach(chat, "note.md")
        other = base + "/conversations/" + (await member.post(url)).json()["id"]
        foreign = await attach(other, "foreign.md")
        body = {"content": "hello", "client_message_id": "first"}
        messages = chat + "/messages"
        for invalid in (foreign, {"upload_file_id": "fake"}):
            bad = {**body, "inputs": {"report": invalid}}
            assert (await member.post(messages, json=bad)).status_code in (400, 409)
        body.update(inputs={"report": first, "notes": [second]})
        sent = await member.post(messages, json=body)
        assert sent.is_success, sent.text
        upload = network.post(endpoint + "/files/upload").mock(
            side_effect=[httpx.Response(201, json={"id": key}) for key in ("one", "two", "three")]
        )
        route = network.post(endpoint + "/chat-messages").respond(
            headers={"content-type": "text/event-stream"},
            text='data: {"event":"message","answer":"ok"}\n\n'
            'data: {"event":"message_end","conversation_id":"remote"}\n\n',
        )
        await execute_step(await claim_external(session_factory, sent.json()))
        payload = json.loads(route.calls.last.request.content)
        ref = {"transfer_method": "local_file", "type": "document"}
        assert payload["inputs"] == {
            "report": {**ref, "upload_file_id": "one"},
            "notes": [{**ref, "upload_file_id": "two"}],
        }
        assert "files" not in payload
        follow = {"content": "continue", "client_message_id": "next"}
        bad = {**follow, "inputs": {"report": second}}
        assert (await member.post(messages, json=bad)).status_code == 409
        bad = {**follow, "attachments": [first, second]}
        assert (await member.post(messages, json=bad)).status_code == 409
        sent = await member.post(messages, json={**follow, "attachments": [second]})
        assert sent.is_success, sent.text
        await execute_step(await claim_external(session_factory, sent.json()))
        assert json.loads(route.calls.last.request.content) == {
            **payload,
            "conversation_id": "remote",
            "query": "continue",
            "files": [{**ref, "upload_file_id": "three"}],
        }
        for call in upload.calls:
            assert payload["user"].encode() in call.request.content
            assert b"# agenda" in call.request.content
        upload.respond(403, json={"message": "secret"})
        sent = await member.post(
            messages, json={**follow, "client_message_id": "fail", "attachments": [second]}
        )
        await execute_step(await claim_external(session_factory, sent.json()))
        assert route.call_count == 2
        status = await member.get(base + "/tasks/" + sent.json()["task_id"] + "/external")
        assert status.json()["reason"] == "dify_file"

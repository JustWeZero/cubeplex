"""Failure evidence through the real worker step with only the Dify boundary simulated."""

import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.config import config
from cubeplex.workers.step import execute_step
from tests.e2e.external_fixtures import Clients, claim_external, connected_worker

ENDPOINT = "https://10.2.3.5/v1"


@pytest.fixture
async def chatflow(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[tuple[str, str, str]]:
    _, (member, ws, uid) = four_layer_admin_and_member
    role, cid, parent, _ = await connected_worker(
        four_layer_admin_and_member, monkeypatch, "chatflow", ENDPOINT, api_key="example"
    )
    await claim_external(session_factory, parent, root=True)
    yield role, cid, f"/api/v1/ws/{ws}/tasks/{parent['task_id']}/external"


async def test_dify_failures_do_not_publish_or_expose_the_provider_payload(
    four_layer_admin_and_member: Clients,
    chatflow: tuple[str, str, str],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, (member, ws, _) = four_layer_admin_and_member
    base = f"/api/v1/ws/{ws}"
    role, cid, path = chatflow
    private = "private-provider-error"
    for name, expected, reason in [
        ("unauthorized", "denied", "dify_credentials"),
        ("invalid", "denied", "dify_binding"),
        ("stream-quota", "rejected", "dify_quota"),
        ("quota", "rejected", "dify_quota"),
        ("provider", "rejected", "dify_provider"),
        ("limit", "rejected", "dify_concurrency"),
        ("unknown-code", "rejected", None),
        ("disconnect", "unknown", None),
        ("server", "unknown", None),
    ]:
        body = {"agent_id": role, "content": "hello", "client_message_id": name}
        sent = await member.post(path, json=body)
        assert sent.is_success
        child = sent.json()
        task = f"{base}/tasks/{child['task_id']}"
        with respx.mock as network:
            if name == "unauthorized":
                network.get(ENDPOINT + "/info").respond(401, json={"message": private})
            else:
                network.get(ENDPOINT + "/info").respond(json={"mode": "advanced-chat"})
                field = {"unsupported": {"variable": "extra", "required": True}}
                network.get(ENDPOINT + "/parameters").respond(
                    json={"user_input_form": [field] if name == "invalid" else []}
                )
            if expected != "denied":
                route = network.post(ENDPOINT + "/chat-messages")
                if name == "disconnect":
                    route.mock(side_effect=httpx.ReadTimeout)
                elif name in ("quota", "limit", "server"):
                    status, code = {
                        "quota": (400, "provider_quota_exceeded"),
                        "limit": (429, "too_many_requests"),
                        "server": (500, "internal_server_error"),
                    }[name]
                    route.respond(status, json={"code": code, "message": private})
                else:
                    code = "provider_not_initialize" if name == "provider" else private
                    error = {"event": "error", "code": code, "message": private}
                    if name == "stream-quota":
                        error.update(code="invalid_param", message=f"Model quota {private}")
                    route.respond(
                        200,
                        text=f"data: {json.dumps(error)}\n\n",
                        headers={"content-type": "text/event-stream"},
                    )
            await execute_step(await claim_external(session_factory, child))
            posts = [call for call in network.calls if call.request.method == "POST"]
            assert len(posts) == int(expected != "denied")
        status_reply = await member.get(task + "/external")
        assert status_reply.json()["state"] == expected
        assert status_reply.json().get("reason") == reason
        assert private not in status_reply.text
        result = (await member.get(task)).json()
        assert result["status"] == "failed" and result["result_ref"] is None
        control = {key: child[key] for key in ("attempt_id", "goal_revision")}
        assert (await member.post(task + "/retry", json=control)).status_code == 409
    snapshot = await member.get(f"{base}/conversations/{cid}/bootstrap")
    assert private not in snapshot.text


async def test_continued_chatflow_can_be_stopped_before_its_first_answer(
    four_layer_admin_and_member: Clients,
    chatflow: tuple[str, str, str],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, (member, ws, _) = four_layer_admin_and_member
    role, cid, path = chatflow
    body = {"agent_id": role, "content": "question", "client_message_id": "one"}
    first = (await member.post(path, json=body)).json()
    base = f"/api/v1/ws/{ws}"
    headers = {"content-type": "text/event-stream"}
    with respx.mock as network:
        network.get(ENDPOINT + "/info").respond(json={"mode": "advanced-chat"})
        network.get(ENDPOINT + "/parameters").respond(json={"user_input_form": []})
        submission = network.post(ENDPOINT + "/chat-messages").respond(
            headers=headers,
            text=(
                'data: {"event":"workflow_started","task_id":"first"}\n\n'
                'data: {"event":"message","answer":"sent"}\n\n'
                'data: {"event":"message_end","conversation_id":"remote"}\n\n'
                'data: {"event":"workflow_finished","data":{"status":"succeeded"}}\n\n'
            ),
        )
        await execute_step(await claim_external(session_factory, first))
        user = json.loads(submission.calls.last.request.content)["user"]
    continued = {**body, "client_message_id": "two", "continue_task_id": first["task_id"]}
    child = (await member.post(path, json=continued)).json()
    task = f"{base}/tasks/{child['task_id']}"
    started = asyncio.Event()

    class Waiting(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'data: {"event":"workflow_started","task_id":"second"}\n\n'
            started.set()
            await asyncio.Event().wait()

    with respx.mock as network:
        network.get(ENDPOINT + "/info").respond(json={"mode": "advanced-chat"})
        network.get(ENDPOINT + "/parameters").respond(json={"user_input_form": []})
        submission = network.post(ENDPOINT + "/chat-messages").respond(
            headers=headers, stream=Waiting()
        )
        stop = network.post(ENDPOINT + "/chat-messages/second/stop").respond(
            json={"result": "success"}
        )
        async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
            tasks.create_task(execute_step(await claim_external(session_factory, child)))
            await started.wait()
            with respx.mock(assert_all_called=False) as local:
                local.get(url__startswith="http://test/").pass_through()
                local.post(url__startswith="http://test/").pass_through()
                assert (await member.get(task + "/external")).json()["remote_id_received"]
                control = {key: child[key] for key in ("attempt_id", "goal_revision")}
                assert (await member.post(task + "/cancel", json=control)).is_success
        request = json.loads(submission.calls.last.request.content)
        assert request["user"] == user and request["conversation_id"] == "remote"
        assert json.loads(stop.calls.last.request.content) == {"user": user}
    assert (await member.get(task + "/external")).json()["state"] == "unknown"
    snapshot = (await member.get(f"{base}/conversations/{cid}/bootstrap")).json()
    stored = {row["task_id"]: row for row in snapshot["tasks"]}
    assert stored[first["task_id"]]["result_ref"]
    assert stored[child["task_id"]]["status"] == "cancelled"
    assert stored[child["task_id"]]["result_ref"] is None


@pytest.mark.parametrize("kind", ["chatflow", "agent"])
async def test_dify_delegation_keeps_only_explicit_continuations_and_public_progress(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
    kind: str,
) -> None:
    (admin, _, _), (member, ws, _) = four_layer_admin_and_member
    chat = kind == "chatflow"
    role, _, parent, conn = await connected_worker(
        four_layer_admin_and_member,
        monkeypatch,
        kind,
        ENDPOINT,
        input_mapping={"count": "quantity"} if chat else {},
    )
    await claim_external(session_factory, parent, root=True)
    base = f"/api/v1/ws/{ws}"
    path = f"{base}/tasks/{parent['task_id']}/external"
    body = {
        "agent_id": role,
        "content": "authorized",
        "inputs": {"quantity": 0} if chat else {"count": 0},
    }
    fields = [{"number": {"variable": "count", "required": True}}]
    if not chat:
        fields.append({"checkbox": {"variable": "enabled", "required": True, "default": False}})
    mode = "advanced-chat" if chat else "agent"
    with respx.mock as network:
        network.get(ENDPOINT + "/info").respond(json={"mode": mode})
        network.get(ENDPOINT + "/parameters").respond(json={"user_input_form": fields})
        if chat:
            check = (await admin.post(conn + "/check")).json()["last_check"]
            assert check["capabilities"]["user_input_form"] == fields
        route = network.post(ENDPOINT + "/chat-messages")
        first = ""
        users = []
        for turn in range(3):
            request = {**body, "client_message_id": str(turn)}
            if turn == 2:
                if not chat:
                    request.pop("inputs")
                    network.get(ENDPOINT + "/parameters").respond(json={"user_input_form": []})
                request["continue_task_id"] = first
                assert (await admin.post(path, json=request)).status_code == 404
            child = (await member.post(path, json=request)).json()
            if turn == 0:
                first = child["task_id"]
            task = f"{base}/tasks/{child['task_id']}"
            session = "parallel" if turn == 1 else "first"
            chunk = "message" if chat else "agent_message"
            frames = (
                [
                    {"event": "workflow_started"},
                    {"event": "node_started", "data": {"node_id": "search", "inputs": "secret"}},
                ]
                if chat
                else [
                    {
                        "event": "agent_thought",
                        "thought": "secret",
                        "tool_activity": {
                            "id": "secret:1",
                            "tool_name": "search",
                            "status": "succeeded",
                        },
                    }
                ]
            )
            frames.extend(
                [
                    {"event": chunk, "answer": "discard"},
                    {"event": "message_replace", "answer": "<thi"},
                    {"event": chunk, "answer": "nk>secret</think>final"},
                    {"event": "message_end"},
                ]
            )
            if chat:
                frames.insert(
                    -1 if turn else len(frames),
                    {"event": "workflow_finished", "data": {"status": "succeeded"}},
                )
            route.respond(
                headers={"content-type": "text/event-stream"},
                text="".join(
                    "data: " + json.dumps({**frame, "conversation_id": session}) + "\n\n"
                    for frame in frames
                ),
            )
            await execute_step(await claim_external(session_factory, child))
            outgoing = json.loads(route.calls.last.request.content)
            users.append(outgoing["user"])
            assert outgoing == {
                "user": users[0] if turn == 2 else users[-1],
                "query": "authorized",
                "inputs": {"count": 0} if chat else {"count": 0, "enabled": False},
                "response_mode": "streaming",
                **({"conversation_id": "first"} if turn == 2 else {}),
            }
            status = await member.get(task + "/external")
            assert "secret" not in status.text
            assert "agent_session" not in status.json()
            events = [item["event"] for item in status.json()["workflow_events"]]
            detail = (await member.get(task)).json()
            if chat:
                assert "node_started" in events
            else:
                assert detail["tool_calls"] == [
                    {"position": 1, "name": "search", "status": "succeeded", "reason": None}
                ]
            assert "message_end" in events and "message_replace" in events
            ref = detail["result_ref"]
            assert (await member.get(f"{base}/results/{ref}")).json()["data"] == "final"
        assert users[0] != users[1]
        if not chat:
            changed = {**request, "inputs": {"count": 1}, "client_message_id": "changed"}
            assert (await member.post(path, json=changed)).status_code == 409


async def test_workflow_maps_inputs_and_returns_one_result(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, (member, ws, _) = four_layer_admin_and_member
    role, _, parent, _ = await connected_worker(
        four_layer_admin_and_member,
        monkeypatch,
        "workflow",
        ENDPOINT,
        input_mapping={"count": "quantity"},
    )
    await claim_external(session_factory, parent, root=True)
    base = f"/api/v1/ws/{ws}"
    path = f"{base}/tasks/{parent['task_id']}/external"
    body = {
        "agent_id": role,
        "client_message_id": "one",
        "content": "run",
        "inputs": {"quantity": 0},
    }
    child = (await member.post(path, json=body)).json()
    with respx.mock as network:
        network.get(ENDPOINT + "/info").respond(json={"mode": "workflow"})
        fields = [{"number": {"variable": "count", "required": True}}]
        network.get(ENDPOINT + "/parameters").respond(json={"user_input_form": fields})
        route = network.post(ENDPOINT + "/workflows/run").respond(
            headers={"content-type": "text/event-stream"},
            text=(
                'data: {"event":"workflow_finished","data":{"status":"succeeded",'
                '"outputs":{"total":0}}}\n\n'
            ),
        )
        await execute_step(await claim_external(session_factory, child))
        assert route.call_count == 1
        assert json.loads(route.calls.last.request.content)["inputs"] == {"count": 0}
    task = (await member.get(f"{base}/tasks/{child['task_id']}")).json()
    result = (await member.get(f"{base}/results/{task['result_ref']}")).json()
    assert result["data"] == {"total": 0}
    follow = {**body, "client_message_id": "two", "continue_task_id": child["task_id"]}
    assert (await member.post(path, json=follow)).status_code == 409


@pytest.mark.parametrize("outcome", ["stop", "disconnect"])
async def test_agent_execution_before_first_answer(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
    outcome: str,
) -> None:
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    draft = {"name": "Ask", "protocol": "agent", "endpoint": ENDPOINT, "api_key": "test-key"}
    path = base + "/external-workers"
    agent = (await admin.post(path, json=draft)).json()["id"]
    path += "/" + agent
    with respx.mock as network:
        network.route(url__startswith="http://test/").pass_through()
        network.get(ENDPOINT + "/info").respond(json={"mode": "agent"})
        network.get(ENDPOINT + "/parameters").respond(json={"user_input_form": []})
        assert (await admin.post(path + "/check")).is_success
        assert (await admin.post(path + "/publish")).is_success
        created = await member.post(f"{base}/conversations?direct_agent_id={agent}")
        cid = created.json()["id"]
        sent = await member.post(
            f"{base}/conversations/{cid}/messages",
            json={"content": "hello", "client_message_id": "first"},
        )
        root = sent.json()
    task = f"{base}/tasks/{root['task_id']}"
    submitted = asyncio.Event()
    release = asyncio.Event()

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            submitted.set()
            await release.wait()
            yield b'data: {"event":"agent_thought","task_id":"job"}\n\n'
            if outcome == "disconnect":
                raise httpx.ReadError("private")
            yield b'data: {"event":"agent_message","answer":"late"}\n\n'
            yield b'data: {"event":"message_end","conversation_id":"remote"}\n\n'

    with respx.mock as network:
        network.get(ENDPOINT + "/info").respond(json={"mode": "agent"})
        network.get(ENDPOINT + "/parameters").respond(json={"user_input_form": []})
        submit = network.post(ENDPOINT + "/chat-messages").respond(
            headers={"content-type": "text/event-stream"}, stream=Stream()
        )
        if outcome == "stop":
            network.post(url__startswith="http://test/").pass_through()
            stop = network.post(ENDPOINT + "/chat-messages/job/stop").respond(
                json={"result": "success"}
            )
        async with asyncio.timeout(60), asyncio.TaskGroup() as tasks:
            tasks.create_task(execute_step(await claim_external(session_factory, root)))
            await submitted.wait()
            if outcome == "stop":
                response = await member.post(
                    f"{base}/conversations/{cid}/cancel", json={"run_id": root["run_id"]}
                )
                assert response.is_success
            release.set()
        assert submit.call_count == 1
        if outcome == "stop":
            user = json.loads(submit.calls.last.request.content)["user"]
            assert stop.call_count == 1
            assert json.loads(stop.calls.last.request.content) == {"user": user}
    assert (await member.get(task + "/external")).json()["state"] == "unknown"
    status = (await member.get(task)).json()
    assert status["result_ref"] is None and status["protocol"] == "agent"


async def test_parallel_agent_tasks(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from cubeplex.streams import worker_fragments
    from tests.e2e.test_supervisor_delivery import call, claim, tools_for

    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    agent, cid, root, _ = await connected_worker(
        four_layer_admin_and_member, monkeypatch, "agent", ENDPOINT
    )
    base = f"/api/v1/ws/{ws}"
    tools = await tools_for(
        session_factory, member, await claim(session_factory, root["attempt_id"])
    )
    children = {}
    ready = {}
    release = asyncio.Event()
    for name in ("alpha", "beta"):
        child = await call(tools["delegate_task"], agent_id=agent, content=name)
        children[name] = (await member.get(base + "/tasks/" + child["task_id"])).json()
        ready[name] = asyncio.Event()

    class Stream(httpx.AsyncByteStream):
        def __init__(self, name: str) -> None:
            self.name = name

        async def __aiter__(self) -> AsyncIterator[bytes]:
            tool = {"id": "private:id", "tool_name": self.name, "status": "running"}
            progress = {"event": "agent_thought", "task_id": self.name, "tool_activity": tool}
            yield f"data: {json.dumps(progress)}\n\n".encode()
            answer = {"event": "agent_message", "answer": "<think>secret</think>" + self.name}
            yield f"data: {json.dumps(answer)}\n\n".encode()
            ready[self.name].set()
            await release.wait()
            tool["status"] = "succeeded"
            yield f"data: {json.dumps(progress)}\n\n".encode()
            yield b'data: {"event":"message_end","conversation_id":"remote"}\n\n'

    users: dict[str, str] = {}

    def submit(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        users[body["query"]] = body["user"]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Stream(body["query"])
        )

    path = base + "/tasks/" + children["alpha"]["task_id"]
    control = {k: children["alpha"][k] for k in ("attempt_id", "goal_revision")}
    with respx.mock as network:
        network.route(url__startswith="http://test/").pass_through()
        network.get(ENDPOINT + "/info").respond(json={"mode": "agent"})
        network.get(ENDPOINT + "/parameters").respond(json={"user_input_form": []})
        sent = network.post(ENDPOINT + "/chat-messages").mock(side_effect=submit)
        stop = network.post(ENDPOINT + "/chat-messages/alpha/stop").respond(
            json={"result": "success"}
        )
        async with asyncio.timeout(45), asyncio.TaskGroup() as group:
            for child in children.values():
                group.create_task(execute_step(await claim_external(session_factory, child)))
            for name, event in ready.items():
                await event.wait()
                assert await worker_fragments.read(children[name]["attempt_id"], 0) == [name]
            assert (await admin.get(path)).status_code == 404
            assert (await admin.post(path + "/cancel", json=control)).status_code == 404
            assert (await member.post(path + "/cancel", json=control)).is_success
            release.set()
        assert stop.call_count == 1
        assert json.loads(stop.calls.last.request.content) == {"user": users["alpha"]}
        assert (await member.get(path + "/external")).json()["state"] == "unknown"
        reused = await call(tools["delegate_task"], agent_id=agent, content="alpha")
        assert reused["task_id"] == children["alpha"]["task_id"]
        assert sent.call_count == 2
    history = (await member.get(f"{base}/conversations/{cid}/bootstrap")).json()
    assert "private:id" not in str(history) and "secret" not in str(history)
    items = {item["task_id"]: item for item in history["tasks"]}
    assert not items[root["task_id"]].get("tool_calls")
    assert items[children["beta"]["task_id"]]["result"] == "beta"
    assert items[children["alpha"]["task_id"]]["result"] is None
    for name, child in children.items():
        item = items[child["task_id"]]
        assert [tool["name"] for tool in item["tool_calls"]] == [name]
        detail = (await member.get(base + "/tasks/" + child["task_id"])).json()
        assert detail["tool_calls"] == [{"reason": None, **tool} for tool in item["tool_calls"]]

"""Failure evidence through the real worker step with only the Dify boundary simulated."""

import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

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
                field = {"text-input": {"variable": "extra", "required": True}}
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

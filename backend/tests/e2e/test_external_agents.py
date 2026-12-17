import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.config import config
from cubeplex.workers.monitor import queue_metrics
from tests.e2e.conftest import create_worker_conversation
from tests.e2e.external_fixtures import Clients, claim_external, prepare_external


async def test_explicit_external_admission(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    (admin, ws, _), (member, _, uid) = four_layer_admin_and_member
    role, cid, parent = await prepare_external(four_layer_admin_and_member, monkeypatch)
    base = f"/api/v1/ws/{ws}"
    root = parent["task_id"]
    url = f"{base}/tasks/{root}/external"
    body: dict[str, Any] = {
        "client_message_id": "1",
        "agent_id": role,
        "content": "public",
        "target": "writer",
    }
    assert (await member.post(url, json=body)).status_code == 403

    target = {
        "agent_id": role,
        "workspace_id": ws,
        "user_ids": [uid],
        "enabled": True,
        "endpoint": "https://service.invalid",
        "kind": "a2a",
        "credential_id": "cred-test",
    }
    monkeypatch.setitem(config.multi_agent, "external", {"writer": target})
    assert (
        await member.post(url, json={**body, "attachment": {"file_id": "foo", "version": 1}})
    ).status_code == 403
    sent = await member.post(url, json=body)
    assert sent.status_code == 200, sent.text
    task = sent.json()
    status = f"{base}/tasks/{task['task_id']}/external"
    assert (await member.post(url, json=body)).json() == task
    initial = (await member.get(status)).json()
    assert initial["state"] == "pending" and not initial["remote_id_received"]
    assert initial.keys() == {"operation_id", "target", "state", "remote_id_received"}
    assert (await admin.get(status)).status_code == 404
    assert (await member.post(url, json={**body, "target": "disabled"})).status_code == 403
    assert (await member.post(url, json={**body, "content": "changed"})).status_code == 409
    assert (
        await member.post(
            f"{base}/tasks/{task['task_id']}/revise",
            json={
                "attempt_id": task["attempt_id"],
                "goal_revision": task["goal_revision"],
                "content": "changed",
            },
        )
    ).status_code == 409

    import respx

    from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
    from cubeplex.workers.step import execute_step

    monkeypatch.setitem(config.multi_agent, "external", {})
    with respx.mock(assert_all_called=False) as network:
        await execute_step(await claim_external(session_factory, task))
        assert not network.calls
    assert (await member.get(status)).json()["state"] == "denied"

    from cubeplex.credentials.encryption import FernetBackend
    from cubeplex.credentials.keys import parse_vault_keys
    from cubeplex.repositories.credential import CredentialRepository
    from cubeplex.services.credential import CredentialService
    from cubeplex.workers.files import Publish, mutate

    root_lease = await claim_external(session_factory, parent, root=True)
    async with session_factory.begin() as db:
        assert await ExecutionAttemptRepository(db).start(root_lease)
        credentials = CredentialService(
            CredentialRepository(db, org_id=root_lease.org_id),
            FernetBackend(parse_vault_keys(config.get("auth.vault_key"))),
            org_id=root_lease.org_id,
            actor_user_id=uid,
        )
        target["credential_id"] = await credentials.stage_create(
            kind="agent_adapter", name="remote", plaintext="test-key"
        )
    target["allow_attachment"] = True
    monkeypatch.setitem(config.multi_agent, "external", {"writer": target})
    file = await mutate(
        root_lease, "file", Publish(name="report", content="abc", expected_version=0)
    )
    assert file["outcome"] == "success"
    body["attachment"] = {"file_id": file["file_id"], "version": 1}
    card = {
        "supportedInterfaces": [
            {
                "url": "https://service.invalid",
                "protocolBinding": "HTTP+JSON",
                "protocolVersion": "1.0",
            }
        ],
        "defaultInputModes": ["text/plain"],
    }

    for key in ("timeout", "success", "late", "cancel"):
        child = (await member.post(url, json={**body, "client_message_id": key})).json()
        child_url = f"{base}/tasks/{child['task_id']}"
        with respx.mock as network:
            network.get("https://service.invalid/.well-known/agent-card.json").respond(json=card)
            submitted = network.post("https://service.invalid/message:send")
            if key == "timeout":
                submitted.mock(side_effect=httpx.ReadTimeout)
            elif key == "cancel":
                submitted.respond(
                    json={
                        "task": {
                            "id": "r1",
                            "contextId": "cancel-session",
                            "status": {"state": "TASK_STATE_WORKING"},
                        }
                    }
                )

                async def interrupt(
                    request: httpx.Request,
                    child_url: str = child_url,
                    child: dict[str, Any] = child,
                ) -> httpx.Response:
                    import asyncio

                    with respx.mock(assert_all_called=False) as local:
                        local.post(url__startswith="http://test/").pass_through()
                        local.get(url__startswith="http://test/").pass_through()
                        evidence = (await member.get(child_url + "/external")).json()
                        assert evidence["state"] == "unknown" and evidence["remote_id_received"]
                        assert "remote_id" not in evidence and "remote_session" not in evidence
                        await member.post(
                            child_url + "/cancel",
                            json={
                                "attempt_id": child["attempt_id"],
                                "goal_revision": child["goal_revision"],
                            },
                        )
                    await asyncio.wait_for(asyncio.Event().wait(), 5)
                    raise AssertionError

                network.get("https://service.invalid/tasks/r1").mock(side_effect=interrupt)
                network.post("https://service.invalid/tasks/r1:cancel").respond(
                    json={
                        "id": "r1",
                        "contextId": "cancel-session",
                        "status": {"state": "TASK_STATE_CANCELED"},
                    }
                )
            else:

                async def reply(
                    request: httpx.Request,
                    key: str = key,
                    child_url: str = child_url,
                    child: dict[str, Any] = child,
                ) -> httpx.Response:
                    if key == "late":
                        with respx.mock(assert_all_called=False) as local:
                            local.post(url__startswith="http://test/").pass_through()
                            await member.post(
                                child_url + "/cancel",
                                json={
                                    "attempt_id": child["attempt_id"],
                                    "goal_revision": child["goal_revision"],
                                },
                            )
                    return httpx.Response(
                        200,
                        json={
                            "message": {
                                "role": "ROLE_AGENT",
                                "parts": [{"text": "published"}],
                                "contextId": "session",
                            }
                        },
                    )

                submitted.mock(side_effect=reply)
            await execute_step(await claim_external(session_factory, child))
            call = submitted.calls.last.request
            assert call.headers["authorization"] == "Bearer test-key"
            assert b"private" not in call.content and b"YWJj" in call.content
        evidence = (await member.get(child_url + "/external")).json()
        result = (await member.get(child_url)).json()
        if key == "timeout":
            assert evidence["state"] == "unknown"
            assert not evidence["remote_id_received"]
            async with session_factory() as db:
                metrics = (await queue_metrics(db, datetime.now(UTC)))[child["attempt_id"]]
                assert metrics["external_unknown"] == 1 and metrics["failure_rate"] == 1
            assert result["status"] == "failed"
            assert (
                await member.post(
                    child_url + "/retry",
                    json={
                        "attempt_id": child["attempt_id"],
                        "goal_revision": child["goal_revision"],
                    },
                )
            ).status_code == 409
        elif key == "cancel":
            assert result["status"] == "cancelled" and evidence["state"] == "cancelled"
        elif key == "late":
            assert result["status"] == "cancelled" and result["result_ref"] is None
            assert evidence["state"] == "success"
        else:
            assert result["result"] == "published"
            # A permitted external send grants no standing right to forward later inbox data.
            receipt = await member.post(
                f"{base}/tasks/{root}/request",
                json={
                    "content": "private update",
                    "client_message_id": "internal",
                    "recipient_task_id": child["task_id"],
                },
            )
            assert receipt.status_code == 200, receipt.text
            snapshot = (await member.get(f"{base}/conversations/{cid}/bootstrap")).json()
            assert not any(t["follows"] == child["task_id"] for t in snapshot["tasks"])
            log = (await member.get(f"{base}/file-operations?file_id={file['file_id']}")).json()
            assert [row["outcome"] for row in log if row["task_id"] == child["task_id"]] == [
                "unknown",
                "success",
            ]


@pytest.mark.parametrize("missing_task", [False, True])
async def test_explicit_loopback_grant_uses_no_vault_or_bearer(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
    missing_task: bool,
) -> None:
    import respx

    from cubeplex.workers.step import execute_step

    _, (member, ws, uid) = four_layer_admin_and_member
    role, _, parent = await prepare_external(four_layer_admin_and_member, monkeypatch)
    endpoint = "http://127.0.0.1:9999"
    target = {
        "agent_id": role,
        "workspace_id": ws,
        "user_ids": [uid],
        "enabled": True,
        "endpoint": endpoint,
        "kind": "a2a",
        "allow_loopback_http": True,
        "allow_anonymous": True,
        "timeout_seconds": 120,
    }
    monkeypatch.setitem(config.multi_agent, "external", {"local": target})
    tasks = f"/api/v1/ws/{ws}/tasks/"
    sent = await member.post(
        tasks + parent["task_id"] + "/external",
        json={
            "client_message_id": "local",
            "agent_id": role,
            "content": "/echo local",
            "target": "local",
        },
    )
    assert sent.is_success, sent.text
    child = sent.json()
    interface = {"url": endpoint, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
    methods: list[str] = []

    def rpc(request: httpx.Request) -> httpx.Response:
        packet = json.loads(request.content)
        methods.append(packet["method"])
        assert request.headers["A2A-Version"] == "1.0"
        assert packet["jsonrpc"] == "2.0"
        task: dict[str, Any] = {"id": "local-1", "contextId": "ctx"}
        if packet["method"] == "SendMessage":
            assert packet["params"]["configuration"]["returnImmediately"] is True
            assert packet["params"]["message"]["parts"] == [{"text": "/echo local"}]
            task["status"] = {"state": "TASK_STATE_SUBMITTED"}
            result = {"task": task}
        else:
            assert packet["params"] == {"id": "local-1"}
            if missing_task:
                return httpx.Response(404)
            task["status"] = {"state": "TASK_STATE_COMPLETED"}
            task["artifacts"] = [{"parts": [{"text": "Echo: local"}]}]
            result = task
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": packet["id"], "result": result})

    with respx.mock(assert_all_called=False) as network:
        network.get(endpoint + "/.well-known/agent-card.json").respond(
            json={"supportedInterfaces": [interface]}
        )
        network.post(endpoint + "/").mock(side_effect=rpc)
        await execute_step(await claim_external(session_factory, child))
        assert all("authorization" not in call.request.headers for call in network.calls)
    assert methods == ["SendMessage", "GetTask"]
    result = (await member.get(tasks + child["task_id"])).json()
    evidence = (await member.get(tasks + child["task_id"] + "/external")).json()
    assert evidence["remote_id_received"]
    if missing_task:
        assert evidence["state"] == "unknown" and result["status"] == "failed"
    else:
        assert evidence["state"] == "success" and result["result"] == "Echo: local"


async def test_inbound_only_admits_explicit_members_and_roles(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (admin, ws, _), (member, _, uid) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    role = (
        await admin.post(
            base + "/agents", json={"name": "helper", "model_id": "pro", "system_prompt": "hidden"}
        )
    ).json()["id"]
    path = base + "/agents/" + role
    await admin.post(path + "/publish", json={"name": "v1"})
    cid = (await create_worker_conversation(member, base + "/conversations")).json()["id"]
    root = (
        await member.post(
            f"{base}/conversations/{cid}/messages",
            json={"client_message_id": "start", "content": "private"},
        )
    ).json()["task_id"]
    url = f"{base}/tasks/{root}/a2a/{role}"
    card = url + "/.well-known/agent-card.json"
    assert (await member.get(card)).status_code == 404
    monkeypatch.setitem(
        config.multi_agent,
        "a2a_inbound",
        [{"workspace_id": ws, "agent_id": role, "user_ids": [uid], "enabled": True}],
    )
    visible = await member.get(card)
    assert visible.status_code == 200 and "hidden" not in visible.text
    assert (await admin.get(card)).status_code == 404
    query = {"message": {"messageId": "unique", "role": "ROLE_USER", "parts": [{"text": "hello"}]}}
    send = url + "/message:send"
    assert (
        await member.post(send, json={**query, "callback": "https://service.invalid"})
    ).status_code == 422
    response = (await member.post(send, json=query)).json()["task"]
    assert response["status"]["state"] == "TASK_STATE_SUBMITTED"
    assert (await member.post(send, json=query)).json()["task"] == response
    task_url = url + "/tasks/" + response["id"]
    assert (await member.get(url + "/tasks/" + root)).status_code == 404
    assert (await member.post(task_url + ":cancel", json={})).json()["status"][
        "state"
    ] == "TASK_STATE_CANCELED"
    await admin.put(
        path + "/policy", json={"enabled": False, "allowed_user_ids": [], "allowed_tools": []}
    )
    assert (await member.get(card)).status_code == 404
    assert (await member.get(task_url)).status_code == 404

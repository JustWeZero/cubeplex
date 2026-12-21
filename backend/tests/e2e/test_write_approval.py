"""Business writes are authorized for one immutable request and one worker lease."""

import asyncio
from datetime import UTC, datetime

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.models import ExecutionAttempt
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
from cubeplex.workers.step import execute_step
from tests.e2e.external_fixtures import (
    Clients,
    claim_external,
    connected_worker,
    publish_specialist,
)
from tests.e2e.test_superagents import chat_endpoint as chat_endpoint
from tests.e2e.test_superagents import model as model
from tests.e2e.test_superagents import publish


@pytest.mark.parametrize(
    "case",
    [
        "approve",
        "deny",
        "expire",
        "revoke",
        "change",
        "target",
        "restricted",
        "read",
        "recover",
        "stop",
        "manual",
    ],
)
async def test_write_requires_current_consent(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
    case: str,
    model: dict[str, str],
) -> None:
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    endpoint = "https://10.2.3.5"
    worker, _, _, specialist = await connected_worker(
        four_layer_admin_and_member, monkeypatch, "a2a", endpoint
    )
    base = f"/api/v1/ws/{ws}"
    agent = await publish(
        admin,
        base + "/superagents",
        {
            "name": "Billing",
            "system_prompt": "Process invoices",
            "model": model,
            "dispatch_mode": "autonomous",
            "worker_ids": [worker],
            "risk_rules": {worker: "read"} if case == "read" else {},
        },
    )
    conv = await member.post(base + f"/conversations?multi_agent=true&superagent_id={agent['id']}")
    conversation = f"{base}/conversations/{conv.json()['id']}"
    goal = await member.post(
        conversation + "/messages",
        json={
            "content": "Process invoice",
            "client_message_id": "root",
            "read_only": True if case == "restricted" else None,
        },
    )
    assert goal.is_success, goal.text
    parent = goal.json()
    from tests.e2e.test_supervisor_delivery import call, claim, tools_for

    if case in ("recover", "stop", "manual"):
        from cubeplex.config import config

        monkeypatch.setitem(config.multi_agent, "supervisor_ready", False)
        new = {"content": "Another invoice", "client_message_id": "rollback"}
        assert (await member.post(conversation + "/messages", json=new)).status_code == 409

    root_lease = await claim(session_factory, parent["attempt_id"])
    tools = await tools_for(session_factory, member, root_lease)
    receipt = await call(tools["delegate_task"], agent_id=worker, content="Send invoice 109")
    replay = await call(tools["delegate_task"], agent_id=worker, content="Please send invoice 109")
    if case == "read":
        assert replay["task_id"] != receipt["task_id"]
        retry = await call(tools["delegate_task"], agent_id=worker, content="Send invoice 109")
        assert retry["task_id"] == receipt["task_id"]
    else:
        assert replay["task_id"] == receipt["task_id"]
    if case in ("deny", "manual"):
        async with session_factory.begin() as db:
            assert await ExecutionAttemptRepository(db).finish(root_lease, "completed")
    child = (await member.get(f"{base}/tasks/{receipt['task_id']}")).json()
    lease = await claim_external(session_factory, child)
    with respx.mock(assert_all_called=False) as network:
        probe = network.get(endpoint + "/.well-known/agent-card.json").respond(403)
        await execute_step(lease)
        if case == "read":
            assert probe.called
            return
        assert not network.calls
    view = (await member.get(conversation + "/bootstrap")).json()
    if case == "restricted":
        assert not view["pending_approvals"]
        status = await member.get(f"{base}/tasks/{child['task_id']}")
        assert status.json()["status"] == "failed"
        return
    (approval,) = view["pending_approvals"]
    (question,) = approval["payload"]["questions"]
    assert "Send invoice 109" in question["prompt"] and worker in question["prompt"]
    url = f"{conversation}/approvals/{approval['approval_id']}/answers"
    body = {k: approval[k] for k in ("question_id", "attempt_id", "version")}
    body["answers"] = {question["key"]: "deny" if case == "deny" else "approve"}
    if case == "expire":
        async with session_factory.begin() as db:
            attempt = await db.get(ExecutionAttempt, child["attempt_id"])
            assert attempt
            attempt.deadline = datetime.now(UTC)
        assert (await member.post(url, json={**body, "answer_id": "1"})).status_code == 409
        return
    invalid = {**body, "answer_id": "invalid", "answers": {"decision": "maybe"}}
    assert (await member.post(url, json=invalid)).status_code == 409
    replies = await asyncio.gather(
        *(member.post(url, json={**body, "answer_id": str(i)}) for i in range(2))
    )
    assert sorted(r.status_code for r in replies) == [202, 409]
    if case == "revoke":
        await publish_specialist(admin, specialist, policy={"enabled": False})
    if case == "target":
        await publish_specialist(admin, specialist, api_key="rotated")
    if case == "change":
        async with session_factory.begin() as db:
            attempt = await db.get(ExecutionAttempt, child["attempt_id"])
            assert attempt
            attempt.intent = {**attempt.intent, "content": "Send invoice 110"}
    async with session_factory.begin() as db:
        repo = ExecutionAttemptRepository(db)
        cmd = await repo.reserve(child["attempt_id"])
        if case == "revoke":
            attempt = await db.get(ExecutionAttempt, child["attempt_id"])
            assert attempt and attempt.status == "cancelled" and cmd is None
            return
        assert cmd
        resumed = await repo.claim(cmd)
        assert resumed
    with respx.mock(assert_all_called=False) as network:
        network.get(endpoint + "/.well-known/agent-card.json").respond(
            json={
                "supportedInterfaces": [
                    {"url": endpoint, "protocolBinding": "HTTP+JSON", "protocolVersion": "1.0"}
                ],
                "defaultInputModes": ["text/plain"],
            }
        )
        sent = network.post(endpoint + "/message:send").respond(400)
        if case in ("recover", "stop", "manual"):
            sent.respond(
                json={
                    "task": {
                        "id": "invoice",
                        "contextId": "context",
                        "status": {"state": "TASK_STATE_WORKING"},
                    }
                }
            )
            poll = network.get(endpoint + "/tasks/invoice").mock(side_effect=httpx.ReadTimeout)
            await execute_step(resumed)
            await execute_step(resumed)
            assert sent.call_count == poll.call_count == 1
        else:
            await execute_step(resumed)
            await execute_step(resumed)
            assert sent.call_count == int(case in ("approve", "target"))
        if case == "target":
            # Republishing does not redirect the approved write to a new credential.
            assert sent.calls.last.request.headers["Authorization"] == "Bearer test-key"
        if case not in ("approve", "target", "recover", "stop", "manual"):
            assert not network.calls
    if case in ("recover", "stop", "manual"):
        from cubeplex.services.agent_adapters.reconciliation import recover

        path = f"{base}/tasks/{child['task_id']}"
        status = (await member.get(path)).json()
        assert status["status"] == "reconciling"
        if case == "manual":
            root = (await member.get(f"{base}/tasks/{parent['task_id']}")).json()
            assert root["business_status"] == root["status"] == "reconciling"
            assert root["pending_actions"] == [{"kind": "reconcile", "task_id": child["task_id"]}]
        assert status["result_ref"] is None
        if case == "stop":
            stopped = await member.post(
                path + "/cancel", json={k: child[k] for k in ("attempt_id", "goal_revision")}
            )
            assert stopped.is_success, stopped.text
        if case in ("stop", "manual"):
            op = (await member.get(path + "/external")).json()
            if case == "stop":
                assert op["verification"] == "manual"
            command = {
                "client_message_id": "after-stop",
                "operation_id": op["operation_id"],
                "state_version": op["state_version"],
                "action": "record",
                "conclusion": "executed",
                "evidence_ref": "receipt-109",
            }
            recorded = await member.post(path + "/reconcile", json=command)
            assert recorded.is_success, recorded.text
            assert recorded.json()["records"][-1]["evidence_ref"] == "receipt-109"
            final = (await member.get(path)).json()
            assert final["status"] == ("cancelled" if case == "stop" else "failed")
            assert final["result_ref"] is None
            if case == "manual":
                assert recorded.json()["verification"] == "verified"
                events = (await member.get(f"{base}/tasks/{parent['task_id']}/timeline")).json()[
                    "items"
                ]
                (event,) = [e for e in events if e["type"] == "operation_reconciled"]
                assert event["data"]["evidence_ref"] == "receipt-109"
            return
        # Recovery must honor the same fallback window as the status reader.
        from cubeplex.models import ExternalOperation

        evidence = (await member.get(path + "/external")).json()
        async with session_factory.begin() as db:
            operation = await db.get(ExternalOperation, evidence["operation_id"])
            assert operation and operation.delivery
            operation.delivery = {
                k: v for k, v in operation.delivery.items() if k != "verify_until"
            }
        assert (await member.get(path + "/external")).json()["verification"] == "automatic"
        with respx.mock as network:
            network.get(endpoint + "/tasks/invoice").respond(
                json={
                    "id": "invoice",
                    "contextId": "context",
                    "status": {"state": "TASK_STATE_COMPLETED"},
                    "artifacts": [{"artifactId": "receipt", "parts": [{"text": "invoice-109"}]}],
                }
            )
            await recover()
        final = (await member.get(path)).json()
        assert final["status"] == "completed" and final["result"] == "invoice-109"
    if case == "deny":
        evidence = (await member.get(f"{base}/tasks/{child['task_id']}/external")).json()
        assert evidence["state"] == "denied"
        path = f"{base}/tasks/{parent['task_id']}"
        resumed = (await member.get(path)).json()
        assert resumed["status"] == "queued"
        await execute_step(await claim(session_factory, resumed["attempt_id"]))
        final = (await member.get(path)).json()
        assert final["business_status"] == final["status"] == "failed"
        assert not final["final_result_ref"] and final["unmet_requirements"]


async def test_native_write_resumes_exact_checkpoint(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
    model: dict[str, str],
) -> None:
    from typing import Any

    from cubeloop.providers.faux import FauxProvider, faux_assistant_message, faux_tool_call
    from sqlalchemy import select

    from cubeplex.config import config
    from cubeplex.models import FileOperation
    from tests.e2e.test_supervisor_delivery import claim

    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    path = f"/api/v1/ws/{ws}"
    draft = {"name": "Editor", "model_id": "pro", "system_prompt": "Edit", "tools": ["delete_file"]}
    worker = (await admin.post(path + "/agents", json=draft)).json()["id"]
    role = f"{path}/agents/{worker}"
    assert (await admin.post(role + "/publish", json={"name": "v1"})).is_success
    assert (
        await admin.put(
            role + "/policy",
            json={
                "enabled": True,
                "allowed_user_ids": [],
                "allowed_tools": ["delete_file"],
            },
        )
    ).is_success
    agent = await publish(
        admin,
        path + "/superagents",
        {
            "name": "Dispatcher",
            "system_prompt": "Dispatch",
            "model": model,
            "worker_ids": [worker],
            "dispatch_mode": "autonomous",
        },
    )
    conv = await member.post(path + f"/conversations?multi_agent=true&superagent_id={agent['id']}")
    url = path + f"/conversations/{conv.json()['id']}"
    sent = await member.post(
        url + "/messages", json={"content": "Remove old report", "client_message_id": "main"}
    )
    child = await member.post(
        f"{path}/tasks/{sent.json()['task_id']}/delegate",
        json={"agent_id": worker, "content": "Remove", "client_message_id": "remove"},
    )
    attempt = child.json()["attempt_id"]
    replies = iter(
        [
            faux_assistant_message(
                faux_tool_call("delete_file", {"name": "old-report", "expected_version": 0}),
                stop_reason="tool_use",
            ),
            faux_assistant_message("No matching file"),
        ]
    )

    def provider(*args: Any, **kwargs: Any) -> FauxProvider:
        remote = FauxProvider(provider_id="editor")
        remote.set_responses([lambda *args, **kwargs: next(replies)])
        return remote

    monkeypatch.setattr("cubeplex.llm.builder.build_provider", provider)
    await execute_step(await claim(session_factory, attempt))
    query = select(FileOperation).where(FileOperation.attempt_id == attempt)
    async with session_factory() as db:
        assert await db.scalar(query) is None
    view = (await member.get(url + "/bootstrap")).json()
    (approval,) = view["pending_approvals"]
    (question,) = approval["payload"]["questions"]
    assert "old-report" in question["prompt"]
    body = {k: approval[k] for k in ("question_id", "attempt_id", "version")}
    body.update(answers={question["key"]: "approve"}, answer_id="approve")
    response = await member.post(f"{url}/approvals/{approval['approval_id']}/answers", json=body)
    assert response.status_code == 202, response.text
    lease = await claim(session_factory, attempt)
    await execute_step(lease)
    await execute_step(lease)
    async with session_factory() as db:
        (operation,) = (await db.scalars(query)).all()
        assert operation.name == "old-report" and operation.outcome == "missing"


async def test_supervisor_continues_delivered_chat(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
    model: dict[str, str],
) -> None:
    import json

    from tests.e2e.test_supervisor_delivery import call, claim, tools_for

    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    endpoint = "https://10.2.3.5/v1"
    worker, _, _, _ = await connected_worker(
        four_layer_admin_and_member, monkeypatch, "agent", endpoint
    )
    base = f"/api/v1/ws/{ws}"
    supervisor = await publish(
        admin,
        base + "/superagents",
        {
            "name": "Research",
            "system_prompt": "Read only",
            "model": model,
            "dispatch_mode": "autonomous",
            "worker_ids": [worker],
            "risk_rules": {worker: "read"},
        },
    )
    conv = await member.post(
        base + f"/conversations?multi_agent=true&superagent_id={supervisor['id']}"
    )
    goal = await member.post(
        f"{base}/conversations/{conv.json()['id']}/messages",
        json={"content": "research", "client_message_id": "root"},
    )
    lease = await claim(session_factory, goal.json()["attempt_id"])
    tools = await tools_for(session_factory, member, lease)
    delegate = tools["delegate_task"]
    first = await call(delegate, agent_id=worker, content="lookup")
    follow = {"agent_id": worker, "content": "explain", "continue_task_id": first["task_id"]}
    with pytest.raises(PermissionError):
        await call(delegate, **follow)
    with respx.mock as network:
        network.get(endpoint + "/info").respond(json={"mode": "agent"})
        network.get(endpoint + "/parameters").respond(json={"user_input_form": []})
        route = network.post(endpoint + "/chat-messages").respond(
            headers={"content-type": "text/event-stream"},
            text=(
                'data: {"event":"agent_message","answer":"report"}\n\n'
                'data: {"event":"message_end","conversation_id":"remote"}\n\n'
            ),
        )
        for turn in range(2):
            child = first if not turn else await call(delegate, **follow)
            if turn:
                assert child != first
                assert await call(delegate, **follow) == child
            task = (await member.get(f"{base}/tasks/{child['task_id']}")).json()
            await execute_step(await claim_external(session_factory, task))
        initial, continued = [json.loads(item.request.content) for item in route.calls]
        assert "conversation_id" not in initial
        assert continued["conversation_id"] == "remote"
        assert continued["user"] == initial["user"] and continued["query"] == "explain"

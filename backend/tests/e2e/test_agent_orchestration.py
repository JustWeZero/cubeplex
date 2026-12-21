import json

import pytest
import respx
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.models import AgentTask
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
from cubeplex.workers.step import execute_step
from tests.e2e.external_fixtures import Clients, connected_worker
from tests.e2e.test_superagents import chat_endpoint as chat_endpoint
from tests.e2e.test_superagents import model as model
from tests.e2e.test_superagents import publish
from tests.e2e.test_supervisor_delivery import call, claim, tools_for


@pytest.mark.parametrize("route", ["direct", "collaboration", "supervisor"])
async def test_agent_resume(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
    route: str,
    model: dict[str, str],
) -> None:
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    base = f"/api/v1/ws/{ws}"
    endpoint = "https://10.2.3.5/v1"
    parameters = {
        "opening_statement": "private greeting",
        "user_input_form": [
            {"paragraph": {"variable": "query", "required": True}},
            {"number": {"variable": "count", "default": 42, "required": True}},
            {"checkbox": {"variable": "flag", "default": False, "required": True}},
        ],
    }
    with respx.mock as network:
        network.route(url__startswith="http://test/").pass_through()
        network.get(endpoint + "/info").respond(json={"mode": "agent"})
        network.get(endpoint + "/parameters").respond(json=parameters)
        worker, cid, parent, _ = await connected_worker(
            four_layer_admin_and_member, monkeypatch, "agent", endpoint, live=True
        )
        assignment = {
            "content": "request",
            "agent_id": worker,
            "inputs": {"count": 0},
            "client_message_id": "send",
        }
        if route == "direct":
            response = await member.post(f"{base}/conversations/{cid}/messages", json=assignment)
            task_id = response.json()["task_id"]
        elif route == "collaboration":
            response = await member.post(
                f"{base}/tasks/{parent['task_id']}/delegate", json=assignment
            )
            task_id = response.json()["task_id"]
        else:
            agent = await publish(
                admin,
                base + "/superagents",
                {
                    "name": "Coordinator",
                    "system_prompt": "Delegate",
                    "model": model,
                    "dispatch_mode": "autonomous",
                    "worker_ids": [worker],
                    "risk_rules": {worker: "read"},
                },
            )
            conv = await member.post(
                f"{base}/conversations?multi_agent=true&superagent_id={agent['id']}"
            )
            goal = await member.post(
                f"{base}/conversations/{conv.json()['id']}/messages",
                json={
                    "content": "coordinate",
                    "client_message_id": "start",
                    "inputs": {"count": 0, "other": "private"},
                },
            )
            lease = await claim(session_factory, goal.json()["attempt_id"])
            tools = await tools_for(session_factory, member, lease)
            page = await call(tools["list_agents"])
            assert set(page["agents"][0]["input_fields"]) == {"query", "count", "flag"}
            assert "private greeting" not in str(page)
            receipt = await call(tools["delegate_task"], agent_id=worker, content="request")
            task_id = receipt["task_id"]
            async with session_factory.begin() as db:
                assert await ExecutionAttemptRepository(db).finish(lease, "completed")
        task = f"{base}/tasks/{task_id}"
        attempt = (await member.get(task)).json()["attempt_id"]
        await execute_step(await claim(session_factory, attempt))
        evidence = (await member.get(task + "/external")).json()
        assert evidence["state"] == "needs_input"
        assert set(evidence["missing"]) == {"query"}
        msg = {
            "client_message_id": "answer",
            "target_revision": evidence["target_revision"],
            "inputs": {"query": "field"},
        }
        confirm = task + "/confirm-target"
        assert (await admin.post(confirm, json=msg)).status_code == 404
        forged = {**msg, "inputs": {"query": "field", "count": 1}}
        assert (await member.post(confirm, json=forged)).status_code == 409
        assert (await member.post(confirm, json=msg)).is_success
        post = network.post(endpoint + "/chat-messages").respond(
            headers={"content-type": "text/event-stream"},
            text='data: {"event":"message","answer":"ok"}\n\n'
            'data: {"event":"message_end","conversation_id":"remote"}\n\n',
        )
        await execute_step(await claim(session_factory, attempt))
        assert post.call_count == 1
        body = json.loads(post.calls.last.request.content)
        assert body["query"] == "request"
        assert body["inputs"] == {"query": "field", "count": 0, "flag": False}
        assert (await member.get(task + "/external")).json()["input_sources"] == {
            "query": {"source": "answer", "field": "query"},
            "count": {"source": "input", "field": "count"},
            "flag": {"source": "default"},
        }

        if route == "supervisor":
            source = (await member.get(task)).json()["result_ref"]
            root = (await member.get(f"{base}/tasks/{goal.json()['task_id']}")).json()
            current = await claim(session_factory, root["attempt_id"])
            tools = await tools_for(session_factory, member, current)
            selection = {"result_ref": source, "path": ""}
            # The explicit selection for count cannot override the same-name goal input.
            follow = await call(
                tools["delegate_task"],
                agent_id=worker,
                content="next",
                inputs={"query": selection, "count": selection},
            )
            async with session_factory.begin() as db:
                assert await ExecutionAttemptRepository(db).finish(current, "completed")
            next_task = f"{base}/tasks/{follow['task_id']}"
            next_attempt = (await member.get(next_task)).json()["attempt_id"]
            await execute_step(await claim(session_factory, next_attempt))
            assert post.call_count == 2
            body = json.loads(post.calls.last.request.content)
            assert body["inputs"] == {"query": "ok", "count": 0, "flag": False}
            evidence = (await member.get(next_task + "/external")).json()
            assert evidence["input_sources"]["query"] == {"source": "result", **selection}
            assert evidence["input_sources"]["count"] == {"source": "input", "field": "count"}

            root = (await member.get(f"{base}/tasks/{goal.json()['task_id']}")).json()
            current = await claim(session_factory, root["attempt_id"])
            tools = await tools_for(session_factory, member, current)
            async with session_factory.begin() as db:
                prior = await db.get(AgentTask, task_id)
                assert prior
                prior.goal_revision += 1
            with pytest.raises(HTTPException, match="404"):
                await call(
                    tools["delegate_task"],
                    agent_id=worker,
                    content="stale",
                    inputs={"query": selection},
                )


@pytest.mark.parametrize("denied", ["", "revoked", "workspace"])
async def test_managed_files(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
    denied: str,
    model: dict[str, str],
) -> None:
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    base = f"/api/v1/ws/{ws}"
    endpoint = "https://10.2.3.5/v1"
    rules = {"allowed_file_types": ["document"], "allowed_file_upload_methods": ["local_file"]}
    parameters = {
        "file_upload": {**rules, "enabled": True, "number_limits": 1},
        "user_input_form": [
            {"file": {**rules, "variable": "report", "required": True}},
            {"file-list": {**rules, "variable": "notes", "required": True}},
        ],
    }
    with respx.mock as network:
        network.route(url__startswith="http://test/").pass_through()
        network.get(endpoint + "/info").respond(json={"mode": "agent"})
        network.get(endpoint + "/parameters").respond(json=parameters)
        worker, cid, parent, _ = await connected_worker(
            four_layer_admin_and_member,
            monkeypatch,
            "agent",
            endpoint,
            live=True,
            allow_attachment=True,
        )
        agent = await publish(
            admin,
            base + "/superagents",
            {
                "name": "Coordinator",
                "system_prompt": "Delegate",
                "model": model,
                "dispatch_mode": "autonomous",
                "worker_ids": [worker],
                "risk_rules": {worker: "read"},
            },
        )
        conv = await member.post(
            f"{base}/conversations?multi_agent=true&superagent_id={agent['id']}"
        )
        path = f"{base}/conversations/{conv.json()['id']}"
        ids = []
        for content in (b"first", b"second"):
            row = await member.post(
                path + "/attachments", files={"file": ("report.txt", content, "text/plain")}
            )
            ids.append(row.json()["id"])
        goal = await member.post(
            path + "/messages",
            json={"content": "review", "client_message_id": "start", "attachments": ids},
        )
        root = goal.json()["task_id"]
        files = (await member.get(f"{base}/file-operations?task_id={root}")).json()
        ref = {"file_id": files[0]["file_id"], "version": 2}
        lease = await claim(session_factory, goal.json()["attempt_id"])
        tools = await tools_for(session_factory, member, lease)
        receipt = await call(
            tools["delegate_task"],
            agent_id=worker,
            content="request",
            attachment=ref,
            inputs={"report": {**ref, "version": 1}},
        )
        async with session_factory.begin() as db:
            assert await ExecutionAttemptRepository(db).finish(lease, "completed")
        task = f"{base}/tasks/{receipt['task_id']}"
        attempt = (await member.get(task)).json()["attempt_id"]
        upload = network.post(endpoint + "/files/upload").respond(json={"id": "stored"})
        await execute_step(await claim(session_factory, attempt))
        evidence = (await member.get(task + "/external")).json()
        assert evidence["state"] == "needs_input" and not upload.called
        assert evidence["missing"]["notes"]["type"] == "file-list"
        assert len(evidence["files"]) == 2
        msg = {"client_message_id": "answer", "target_revision": evidence["target_revision"]}
        confirm = task + "/confirm-target"
        bad = {**ref, "version": 3}
        assert (
            await member.post(confirm, json={**msg, "inputs": {"notes": [bad]}})
        ).status_code == 404
        assert (await member.post(confirm, json={**msg, "inputs": {"notes": [ref]}})).is_success
        if denied:
            from cubeplex.models.attachment import Attachment

            async with session_factory.begin() as db:
                row_db = await db.get(Attachment, ids[1])
                assert row_db
                if denied == "workspace":
                    from cubeplex.models.workspace import Workspace

                    other = Workspace(org_id=row_db.org_id, name="Other")
                    db.add(other)
                    await db.flush()
                    row_db.workspace_id = other.id
                else:
                    row_db.status = "deleting"
        post = network.post(endpoint + "/chat-messages").respond(
            headers={"content-type": "text/event-stream"},
            text='data: {"event":"message","answer":"ok"}\n\n'
            'data: {"event":"message_end","conversation_id":"remote"}\n\n',
        )
        await execute_step(await claim(session_factory, attempt))
        if denied:
            assert not upload.called and not post.called
            assert (await member.get(task + "/external")).json()["reason"] == "dify_file"
            return
        assert post.call_count == 1
        body = json.loads(post.calls.last.request.content)
        assert b"first" in upload.calls[0].request.content
        assert b"second" in upload.calls[-1].request.content
        assert all(body["user"].encode() in c.request.content for c in upload.calls)
        remote = {"type": "document", "transfer_method": "local_file", "upload_file_id": "stored"}
        assert body["inputs"] == {"report": remote, "notes": [remote]}
        assert body["files"] == [remote]

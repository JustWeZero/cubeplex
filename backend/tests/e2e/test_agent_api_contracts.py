"""A client built from the portable schema can follow a multi-agent conversation."""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from html import unescape
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from cubeloop.providers.base import AssistantMessage, TextContent
from jsonschema import Draft202012Validator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.types import Receive, Scope, Send

from cubeplex.agents.checkpointer import shared_checkpointer
from cubeplex.config import config
from cubeplex.models import ExecutionAttempt
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
from cubeplex.streams import worker_fragments
from tests.e2e.conftest import create_worker_conversation
from tests.e2e.external_fixtures import Clients, prepare_external
from tests.e2e.test_superagents import chat_endpoint as chat_endpoint
from tests.e2e.test_superagents import model as model
from tests.e2e.test_superagents import publish

WS = "/api/v1/ws/{workspace_id}"
CONVERSATION = "/conversations/{conversation_id}"
TASK = "/tasks/{task_id}"


def contract(
    spec: dict[str, Any], path: str, method: str = "get", status: int = 200
) -> Draft202012Validator:
    operation = spec["paths"][WS + path][method]
    content = operation["responses"][str(status)]["content"]["application/json"]
    validator = Draft202012Validator({**content["schema"], "components": spec["components"]})
    if "example" in content:
        validator.validate(content["example"])
    return validator


async def test_admission_keeps_single_run_and_worker_receipts_distinct(
    member_client: tuple[httpx.AsyncClient, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, ws = member_client
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    spec = (await client.get("/openapi.json")).json()
    path = f"/api/v1/ws/{ws}/conversations"
    legacy = (await client.post(path)).json()
    single = (await client.get(f"{path}/{legacy['id']}/bootstrap")).json()
    contract(spec, CONVERSATION + "/bootstrap").validate(single)
    assert "active_run" in single and "active_runs" not in single and "cursor" not in single
    created = await create_worker_conversation(client, path)
    assert created.status_code == 201
    conversation = created.json()
    assert conversation["multi_agent"] is True
    creation = contract(spec, "/conversations", "post", 201)
    creation.validate(conversation)
    assert not creation.is_valid({"id": conversation["id"]})

    path += "/" + conversation["id"]
    response = await client.post(
        path + "/messages",
        json={"content": "report", "client_message_id": "order-1"},
        headers={"Accept": "text/event-stream"},
    )
    assert response.status_code == 200
    receipt = response.json()
    assert receipt["status"] == "queued" and receipt["agent_id"] == "supervisor"
    admission = contract(spec, CONVERSATION + "/messages", "post")
    admission.validate(receipt)
    admission.validate({"run_id": receipt["run_id"]})
    assert not admission.is_valid({**receipt, "task_id": 123})
    send = spec["paths"][WS + CONVERSATION + "/messages"]["post"]["responses"]
    assert "text/event-stream" in send["200"]["content"]
    assert {"400", "404", "409", "422", "429", "503"} <= send.keys()
    contract(spec, CONVERSATION + "/messages", "post", 503).validate(
        {"error": {"code": "draining", "message": "Server is draining; retry."}}
    )
    run = spec["paths"][WS + CONVERSATION + "/runs/{run_id}/stream"]["get"]
    assert set(run["responses"]["200"]["content"]) == {"text/event-stream"}
    assert any(p["in"] == "header" and p["name"] == "Last-Event-ID" for p in run["parameters"])
    page = (await client.get(f"/api/v1/ws/{ws}/conversations")).json()
    listing = contract(spec, "/conversations")
    listing.validate(page)
    assert not listing.is_valid({**page, "conversations": [{"id": conversation["id"]}]})

    instances = (await client.get(path + "/instances")).json()
    contract(spec, CONVERSATION + "/instances").validate(instances)
    profile = (
        await client.get(f"/api/v1/ws/{ws}/superagents/{conversation['superagent_id']}")
    ).json()
    assert instances == [
        {
            "id": receipt["instance_id"],
            "agent_id": "supervisor",
            "revision_id": profile["active_revision_id"],
            "reusable": True,
        }
    ]


async def test_file_operation_errors_keep_both_422_shapes(
    member_client: tuple[httpx.AsyncClient, str],
) -> None:
    client, ws = member_client
    spec = (await client.get("/openapi.json")).json()
    errors = contract(spec, "/file-operations", status=422)
    path = f"/api/v1/ws/{ws}/file-operations"
    for params in ({}, {"limit": 0}):
        invalid = await client.get(path, params=params)
        assert invalid.status_code == 422
        errors.validate(invalid.json())


async def _complete(
    sessions: async_sessionmaker[AsyncSession], receipt: dict[str, Any], output: str
) -> None:
    """Commit a deterministic worker reply through the real checkpoint and task lifecycle."""
    async with sessions.begin() as db:
        row = await db.get(ExecutionAttempt, receipt["attempt_id"])
        assert row
        row.queue = row.id
        repo = ExecutionAttemptRepository(db)
        command = await repo.reserve(row.queue)
        assert command
        lease = await repo.claim(command)
        assert lease and await repo.start(lease)
    async with shared_checkpointer() as cp, worker_fragments.cache() as cache:
        message = AssistantMessage(content=[TextContent(text=output)], run_id=receipt["run_id"])
        await cp.append(receipt["session_id"], [message])
        assert await worker_fragments.publish(cache, receipt["attempt_id"], output)
    async with sessions.begin() as db:
        assert await ExecutionAttemptRepository(db).finish(lease, "completed")


async def _resume(
    client: httpx.AsyncClient, path: str, cursor: str, until: str
) -> list[dict[str, Any]]:
    events = []
    position = None
    async with client.stream("GET", path + "/stream", headers={"Last-Event-ID": cursor}) as res:
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("text/event-stream")
        async for line in res.aiter_lines():
            if line.startswith("id: "):
                position = line[4:]
            if line.startswith("data: "):
                event = json.loads(line[6:])
                assert event.get("sequence") == position
                if position is not None:
                    assert int(position) > int(cursor)
                    cursor = position
                events.append(event)
            if not line:
                if position == until:
                    return events
                position = None
    pytest.fail("Conversation stream closed before the checkpoint")


async def test_restore_supervisor_and_specialist_results_from_http(
    four_layer_admin_and_member: Clients,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    role, cid, root = await prepare_external(four_layer_admin_and_member, monkeypatch)
    base = f"/api/v1/ws/{ws}"
    path = f"{base}/conversations/{cid}"
    spec = (await member.get("/openapi.json")).json()
    snapshot = await member.get(path + "/bootstrap")
    baseline = snapshot.json()
    schema = contract(spec, CONVERSATION + "/bootstrap")
    schema.validate(baseline)
    assert not schema.is_valid({**baseline, "cursor": 1})
    assert baseline["active_runs"][0]["task_id"] == root["task_id"]
    cached = await member.get(
        path + "/bootstrap", headers={"If-None-Match": snapshot.headers["etag"]}
    )
    assert cached.status_code == 304 and not cached.content
    bootstrap = spec["paths"][WS + CONVERSATION + "/bootstrap"]["get"]
    assert "304" in bootstrap["responses"]
    stream = spec["paths"][WS + CONVERSATION + "/stream"]["get"]
    assert any(p["in"] == "header" and p["name"] == "Last-Event-ID" for p in stream["parameters"])
    assert {"400", "404", "409"} <= stream["responses"].keys()
    content = stream["responses"]["200"]["content"]
    assert set(content) == {"text/event-stream"}
    example = content["text/event-stream"]["example"]
    frame = json.loads(example.split("data: ")[1])
    assert example.startswith(f"id: {frame['sequence']}\n")
    assert frame["data"]["result_ref"] and frame["type"] == "task_updated"

    child = (
        await member.post(
            f"{base}/tasks/{root['task_id']}/delegate",
            json={"client_message_id": "review", "agent_id": role, "content": "review orders"},
        )
    ).json()
    contract(spec, TASK + "/delegate", "post").validate(child)
    assert child["parent_task_id"] == child["root_task_id"] == root["task_id"]
    large = [{"label": "待复核", "value": 8, "notes": "货" * 1600, "raw": [None, False]}]
    await _complete(session_factory, child, json.dumps(large, ensure_ascii=False))
    after_child = (await member.get(path + "/bootstrap")).json()
    await _complete(session_factory, root, "8 orders to review")
    final = (await member.get(path + "/bootstrap")).json()
    schema.validate(final)

    # ASGITransport buffers until EOF. A real socket lets us disconnect between deliveries.
    transport = member._transport
    assert isinstance(transport, httpx.ASGITransport)
    server = uvicorn.Server(
        uvicorn.Config(transport.app, host="127.0.0.1", port=0, lifespan="off", log_level="warning")
    )
    serving = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                await asyncio.sleep(0.01)
            port = server.servers[0].sockets[0].getsockname()[1]
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", cookies=dict(member.cookies), trust_env=False
            ) as live:
                first = await _resume(live, path, baseline["cursor"], after_child["cursor"])
                second = await _resume(live, path, first[-1]["sequence"], final["cursor"])

                # A revoked Bearer must also stop a stream that is already open.
                keys = "/api/v1/me/api-keys"
                key = (await member.post(keys, json={"label": "stream"})).json()
                headers = {
                    "Authorization": "Bearer " + key["token"],
                    "Last-Event-ID": final["cursor"],
                }
                async with live.stream("GET", path + "/stream", headers=headers) as stream:
                    assert stream.status_code == 200
                    assert (await member.delete(keys + "/" + key["id"])).status_code == 204
                    assert b"access_revoked" in await stream.aread()
    finally:
        server.should_exit = True
        await serving
    events = first + second
    assert {e["attempt_id"] for e in events if e["type"] == "text_delta"} == {
        root["attempt_id"],
        child["attempt_id"],
    }
    graph = (await member.get(path + "/graph", params={"root_task_id": root["task_id"]})).json()
    contract(spec, CONVERSATION + "/graph").validate(graph)
    assert graph["tasks"] == final["tasks"]
    assert graph["attempts"] == final["roots"]
    inbox = (await member.get(f"{base}/tasks/{root['task_id']}/messages")).json()
    inbox_schema = contract(spec, TASK + "/messages")
    inbox_schema.validate(inbox)
    (notice,) = [m for m in inbox if m["source_task_id"] == child["task_id"]]
    assert notice["topic"] == "result"
    assert notice["result_ref"] == next(
        t["result_ref"] for t in final["tasks"] if t["task_id"] == child["task_id"]
    )
    assert json.loads(notice["content"]) == {"result_ref": notice["result_ref"], "artifacts": []}
    assert not inbox_schema.is_valid([{**notice, "result_ref": None}])
    history = (await member.get(path + "/messages")).json()
    contract(spec, CONVERSATION + "/messages").validate(history)
    assert history["messages"] == final["messages"]
    assert {m["run_id"] for m in history["messages"]} == {child["run_id"], root["run_id"]}
    for receipt, expected in ((child, large), (root, "8 orders to review")):
        task_id = receipt["task_id"]
        task = (await member.get(f"{base}/tasks/{task_id}")).json()
        task_schema = contract(spec, TASK)
        task_schema.validate(task)
        assert not task_schema.is_valid({**task, "result_ref": 1})
        assert task in final["tasks"] and task["status"] == "completed"
        ref = task["result_ref"]
        url = f"{base}/results/{ref}"
        result = (await member.get(url)).json()
        result_schema = contract(spec, "/results/{result_id}")
        result_schema.validate(result)
        assert not result_schema.is_valid({**result, "producer": {}})
        assert not result_schema.is_valid({**result, "artifacts": [{"file_id": "x"}]})
        assert not result_schema.is_valid({**result, "type": "json", "data": "raw text"})
        assert result["data"] == expected
        assert result["producer"] == {
            "instance_id": receipt["instance_id"],
            "attempt_id": receipt["attempt_id"],
        }
        (data,) = [e["data"] for e in events if e["data"].get("result_ref") == ref]
        if task_id == child["task_id"]:
            assert result["type"] == "json" and "result" not in data and task["result"] is None
        else:
            assert result["type"] == "text" and data["result"] == result
        assert (await admin.get(url)).status_code == 404
        assert (await admin.get(f"{base}/tasks/{task_id}")).status_code == 404


async def test_agent_schema_separates_member_and_admin_fields(
    four_layer_admin_and_member: Clients, monkeypatch: pytest.MonkeyPatch
) -> None:
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    role, _, _ = await prepare_external(four_layer_admin_and_member, monkeypatch)
    path = f"/api/v1/ws/{ws}/agents/{role}"
    spec = (await member.get("/openapi.json")).json()
    public = (await member.get(path)).json()
    managed = (await admin.get(path)).json()
    assert public.keys() == {"id", "name", "description", "enabled", "active_revision_id"}
    assert managed["draft"]["system_prompt"] == "private"
    read = contract(spec, "/agents/{agent_id}")
    read.validate(public)
    read.validate(managed)
    assert not read.is_valid({**public, "active_revision_id": None})
    write = contract(spec, "/agents", "post")
    write.validate(managed)
    assert not write.is_valid(public)
    assert not read.is_valid({**public, "draft": None})


async def test_expired_bearer_cannot_reopen_a_workspace(
    four_layer_admin_and_member: Clients,
) -> None:
    from datetime import UTC, datetime, timedelta

    _, (member, ws, _) = four_layer_admin_and_member
    keys = "/api/v1/me/api-keys"
    path = f"/api/v1/ws/{ws}/superagents"
    deadline = datetime.now(UTC) + timedelta(seconds=3)
    body = {"label": "demo", "expires_at": deadline.isoformat()}
    key = (await member.post(keys, json=body)).json()
    assert key.get("expires_at")
    headers = {"Authorization": "Bearer " + key["token"]}
    assert (await member.get(path, headers=headers)).status_code == 200
    assert (await member.post(keys, json={"label": "clone"}, headers=headers)).status_code == 403
    async with asyncio.timeout(6):
        while (await member.get(path, headers=headers)).status_code == 200:
            await asyncio.sleep(0.1)
    assert (await member.get(path, headers=headers)).status_code == 401
    assert (await member.get(path)).status_code == 200
    assert (await member.post(keys, json=body)).status_code == 422
    body["expires_at"] = "2099-01-01T10:00:00"
    assert (await member.post(keys, json=body)).status_code == 422


@pytest.mark.parametrize(
    ("language", "autonomous"),
    [
        ("python", False),
        ("javascript", False),
        ("curl", False),
        ("python", True),
        ("javascript", True),
    ],
)
async def test_guide_clients_resume_after_supervisor_finishes(
    language: str,
    autonomous: bool,
    four_layer_admin_and_member: Clients,
    session_factory: async_sessionmaker[AsyncSession],
    model: dict[str, str],
    tmp_path: Path,
) -> None:
    """Run the published clients, disconnecting while a specialist is still working."""
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    key = (await member.post("/api/v1/me/api-keys", json={"label": "guide"})).json()
    base = f"/api/v1/ws/{ws}"
    transport = member._transport
    assert isinstance(transport, httpx.ASGITransport)
    auth = {"Authorization": "Bearer " + key["token"]}
    async with httpx.AsyncClient(
        transport=transport, base_url=member.base_url, headers=auth
    ) as api:
        spec = (await api.get("/openapi.json")).json()
        profile = {"name": "Review", "model": model, "system_prompt": "Review orders"}
        worker = await publish(admin, "/api/v1/admin/agents", profile)
        assistant = await publish(
            admin, "/api/v1/admin/superagents", {**profile, "worker_ids": [worker["id"]]}
        )
        assert (await api.get(base + "/superagents")).json() == []
        assert (await api.get("/api/v1/ws/default-ws/superagents")).status_code == 403
        creation = spec["paths"][WS + "/conversations"]["post"]
        params = {p["name"] for p in creation["parameters"] if p["in"] == "query"}
        assert {"multi_agent", "superagent_id"} <= params
        denied = await api.post(
            base + "/conversations",
            params={"multi_agent": True, "superagent_id": assistant["id"]},
        )
        assert denied.status_code == 409
        contract(spec, "/conversations", "post", 409).validate(denied.json())
        path = f"/api/v1/admin/superagents/{assistant['id']}/distribution"
        plan = {
            "scope": "selected",
            "workspace_ids": [ws],
            "revision_id": assistant["active_revision_id"],
        }
        token = (await admin.post(path + "/preview", json=plan)).json()["token"]
        grant = {**plan, "token": token, "confirmed_ids": [worker["id"]]}
        assert (await admin.put(path, json=grant)).is_success
        catalog = (await api.get(base + "/superagents")).json()
        contract(spec, "/superagents").validate(catalog)
        agent = catalog[0]["id"]
        assert catalog[0]["available"]
        choices = (await api.get(base + "/superagent-models")).json()
        contract(spec, "/superagent-models").validate(choices)
        assert choices[0]["model_id"] == model["model_id"]
        roles = (await api.get(base + f"/superagents/{agent}/workers")).json()
        role = roles[0]["id"]
        guide = (await api.get("/docs/guide")).text
        samples = re.findall(r'<pre data-client="(\w+)"[^>]*>(.*?)</pre>', guide, re.S)
        assert {name for name, _ in samples} == {"python", "javascript", "curl"}
        assert samples[:3] == samples[3:]
        messages = spec["paths"][WS + CONVERSATION + "/messages"]["post"]
        schema = messages["requestBody"]["content"]["application/json"]["schema"]
        requests = Draft202012Validator({**schema, "components": spec["components"]})
        response = await api.post(
            base + "/conversations", params={"multi_agent": True, "superagent_id": agent}
        )
        contract(spec, "/conversations", "post", 201).validate(response.json())
        assert response.json()["superagent_id"] == agent
        url = base + f"/conversations/{response.json()['id']}/messages"
        payload = {"content": "Review", "client_message_id": "order", "model": model}
        requests.validate(payload)
        receipt = (await api.post(url, json=payload)).json()
        contract(spec, CONVERSATION + "/messages", "post").validate(receipt)
        replay = await api.post(url, json=payload)
        assert replay.json()["task_id"] == receipt["task_id"]
        conflict = await api.post(url, json={**payload, "content": "Another"})
        assert conflict.status_code == 409
        contract(spec, CONVERSATION + "/messages", "post", 409).validate(conflict.json())
        workers = []
        if autonomous:
            for name in ("Stock", "Price"):
                created = await admin.post(
                    base + "/agents",
                    json={"name": name, "model_id": "pro", "system_prompt": name},
                )
                worker_id = created.json()["id"]
                assert (
                    await admin.post(f"{base}/agents/{worker_id}/publish", json={"name": "v1"})
                ).is_success
                workers.append(worker_id)
            dispatcher = await publish(
                admin,
                base + "/superagents",
                {
                    **profile,
                    "name": "Dispatcher",
                    "worker_ids": workers,
                    "dispatch_mode": "autonomous",
                },
            )
            agent = dispatcher["id"]
        streams: asyncio.Queue[tuple[str, str]] = asyncio.Queue()

        async def observe(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["path"].endswith("/stream"):
                cursor = dict(scope["headers"])[b"last-event-id"].decode()
                streams.put_nowait((scope["path"].removesuffix("/stream"), cursor))
            await transport.app(scope, receive, send)

        server = uvicorn.Server(
            uvicorn.Config(observe, host="127.0.0.1", port=0, lifespan="off", log_level="warning")
        )
        serving = asyncio.create_task(server.serve())
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(0.01)
            port = server.servers[0].sockets[0].getsockname()[1]
            await _run_example(
                language,
                unescape(dict(samples)[language]),
                port,
                ws,
                agent,
                key["token"],
                tmp_path,
                streams,
                api,
                role,
                session_factory,
                workers,
            )
        finally:
            server.should_exit = True
            await serving
        if autonomous:
            return
        await _complete(session_factory, receipt, "Private")
        task_url = base + f"/tasks/{receipt['task_id']}"
        result = base + "/results/" + (await api.get(task_url)).json()["result_ref"]
        assert (await api.get(result)).json()["data"] == "Private"
        disable = await admin.put(base + f"/superagents/{agent}/policy", json={"enabled": False})
        assert disable.is_success
        assert (await api.get(result)).status_code == 404
        assert (await api.get(task_url)).status_code == 404


async def _run_example(
    name: str,
    script: str,
    port: int,
    ws: str,
    agent: str,
    token: str,
    tmp_path: Path,
    streams: asyncio.Queue[tuple[str, str]],
    api: httpx.AsyncClient,
    role: str,
    sessions: async_sessionmaker[AsyncSession],
    workers: list[str],
) -> None:
    commands = {
        "python": [sys.executable, "sample.py"],
        "javascript": ["node", "sample.mjs"],
        "curl": ["pwsh", "-NoProfile", "-File", "sample.ps1"],
    }
    command = commands[name]
    if not shutil.which(command[0]) or (name == "curl" and not shutil.which("curl")):
        pytest.skip(f"Guide example needs {command[0]} and curl installed")
    (tmp_path / command[-1]).write_text(script, encoding="utf-8")
    env = {
        **os.environ,
        "CUBEPLEX_API_URL": f"http://127.0.0.1:{port}",
        "CUBEPLEX_WORKSPACE_ID": ws,
        "CUBEPLEX_SUPERAGENT_ID": agent,
        "CUBEPLEX_TOKEN": token,
        "NO_PROXY": "127.0.0.1",
    }
    env.pop("CUBEPLEX_SUPPLEMENT", None)
    if workers and name == "python":
        env["CUBEPLEX_SUPPLEMENT"] = "Include tax"
    process = subprocess.Popen(
        command, cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        async with asyncio.timeout(30):
            while streams.empty() and process.poll() is None:
                await asyncio.sleep(0.05)
            if streams.empty():
                _, err = process.communicate()
                pytest.fail(err.decode(errors="replace").replace(token, "***"))
            conversation, start = await streams.get()
            snap = (await api.get(conversation + "/bootstrap")).json()
            assert start == snap["cursor"]
            (root,) = snap["tasks"]
            task_id = root["task_id"]
            base = f"/api/v1/ws/{ws}"
            if workers:
                if name == "python":
                    assert "Include tax" in root["goal"]
                reference = await _partial_delivery(
                    api,
                    sessions,
                    workers,
                    base,
                    task_id,
                    conversation,
                    streams,
                    start,
                )
                stdout, stderr = await asyncio.to_thread(process.communicate, timeout=15)
                assert process.returncode == 0, stderr.decode(errors="replace").replace(
                    token, "***"
                )
                assert f"{task_id} failed".encode() in stdout
                if name == "python":
                    assert reference.encode() in stdout
                    assert b"partial" in stdout and b"Stock missing" in stdout
                    assert b"Price 17" in stdout and b"task_updated" in stdout
                return
            child = await api.post(
                f"{base}/tasks/{task_id}/delegate",
                json={"agent_id": role, "client_message_id": "audit", "content": "audit"},
            )
            assert child.is_success, child.text
            await _complete(sessions, root, "Supervisor finished")
            path, resumed = await streams.get()
            while resumed == start:
                path, resumed = await streams.get()
            assert path == conversation and int(resumed) > int(start)
            await _complete(sessions, child.json(), "Specialist evidence")
            stdout, stderr = await asyncio.to_thread(process.communicate, timeout=15)
            assert process.returncode == 0, stderr.decode(errors="replace").replace(token, "***")
            assert b"Supervisor finished" in stdout and b"Specialist evidence" in stdout
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


async def _partial_delivery(
    api: httpx.AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    workers: list[str],
    base: str,
    task_id: str,
    conversation: str,
    streams: asyncio.Queue[tuple[str, str]],
    start: str,
) -> str:
    from tests.e2e.test_supervisor_delivery import call, claim, tools_for

    path = f"{base}/tasks/{task_id}"
    for index, worker in enumerate(workers):
        task = (await api.get(path)).json()
        lease = await claim(sessions, task["attempt_id"])
        tools = await tools_for(sessions, api, lease)
        child = await call(
            tools["delegate_task"],
            agent_id=worker,
            content="lookup",
            reason="Stock missing" if index == 0 else "Price",
        )
        async with sessions.begin() as db:
            assert await ExecutionAttemptRepository(db).finish(lease, "completed")
        waiting = (await api.get(path)).json()
        assert waiting["status"] == "running"
        cursor = (await api.get(conversation + "/graph")).json()["cursor"]
        while int(start) < int(cursor):
            resumed, start = await streams.get()
            assert resumed == conversation
        row = (await api.get(base + "/tasks/" + child["task_id"])).json()
        if index == 0:
            owned = await claim(sessions, row["attempt_id"])
            async with sessions.begin() as db:
                repo = ExecutionAttemptRepository(db)
                assert await repo.start(owned)
                assert await repo.finish(owned, "failed")
        else:
            await _complete(sessions, row, "Price 17")
    await _complete(sessions, (await api.get(path)).json(), "Price 17")
    final = (await api.get(path)).json()
    assert final["business_status"] == "partial"
    web = (await api.get(conversation + "/bootstrap")).json()
    reply = [m for m in web["messages"] if m["role"] == "assistant"]
    assert "Stock missing" in str(reply) and "Price 17" in str(reply)
    timeline = (await api.get(path + "/timeline")).json()
    events = [
        e["data"]["status"]
        for e in timeline["items"]
        if e["task_id"] == task_id and e["type"] == "task_updated"
    ]
    (finished,) = [e["data"] for e in timeline["items"] if e["type"] == "execution_finished"]
    for key in ("business_status", "final_result_ref", "unmet_requirements"):
        assert finished[key] == final[key]
    assert events[-1] == final["status"] == "failed"
    assert not {"failed", "completed", "cancelled"}.intersection(events[:-1])
    return str(final["final_result_ref"])

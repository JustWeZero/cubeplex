"""Opt in with -m real_llm and DIFY_TEST_{AGENT,CHATFLOW,WORKFLOW}_KEY.

Use isolated read-only apps. The agent should support PNG uploads and a clock
tool. Set DIFY_TEST_WORKFLOW_FIELD to the workflow's single text variable.
"""

import asyncio
import json
import os
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.config import config
from cubeplex.services.agent_adapters.wire import Run
from cubeplex.workers.step import execute_step
from tests.e2e.external_fixtures import Clients, claim_external

ENDPOINT = "https://api.dify.ai/v1"


@pytest.mark.real_llm
@pytest.mark.parametrize("protocol", ["agent", "workflow", "chatflow"])
async def test_cloud_session(
    protocol: str,
    sample_png_bytes: bytes,
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    variable = f"DIFY_TEST_{protocol.upper()}_KEY"
    if not os.getenv(variable):
        pytest.skip(f"Set {variable} for the live Dify Cloud test")
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    monkeypatch.setitem(config.multi_agent, "trusted_endpoints", [ENDPOINT])
    transport = httpx.AsyncHTTPTransport.handle_async_request
    stopped = uploaded = continued = False

    # Keep live credentials out of the test DB, including encrypted credential rows.
    async def send(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        nonlocal stopped, uploaded, continued
        if request.extensions.get("sni_hostname") != "api.dify.ai":
            return await transport(self, request)
        assert request.headers["Authorization"] == "Bearer cloud-placeholder"
        request.headers["Authorization"] = "Bearer " + os.environ[variable]
        response = await transport(self, request)
        if request.url.path.endswith("/stop"):
            stopped = response.is_success
        if request.url.path.endswith("/files/upload"):
            uploaded = response.is_success
        if request.url.path.endswith("/chat-messages"):
            continued = bool(json.loads(request.content).get("conversation_id"))
        return response

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    base = f"/api/v1/ws/{ws}"
    draft: dict[str, Any] = {
        "name": "Cloud",
        "protocol": protocol,
        "endpoint": ENDPOINT,
        "api_key": "cloud-placeholder",
    }
    inputs = {}
    if protocol == "workflow":
        draft["input_mapping"] = {os.environ["DIFY_TEST_WORKFLOW_FIELD"]: "topic"}
        inputs["topic"] = "spring"
    path = base + "/external-workers"
    created = await admin.post(path, json=draft)
    assert created.is_success
    path += "/" + created.json()["id"]
    assert (await admin.post(path + "/check")).is_success
    assert (await admin.post(path + "/publish")).is_success
    opened = await member.post(base + "/conversations?direct_agent_id=" + created.json()["id"])
    assert opened.is_success
    chat = base + "/conversations/" + opened.json()["id"]

    async def submit(key: str, prompt: str, **extra: Any) -> dict[str, Any]:
        body = {"content": prompt, "client_message_id": key, "inputs": inputs, **extra}
        sent = await member.post(chat + "/messages", json=body)
        assert sent.is_success
        return dict(sent.json())

    first = await submit("first", "Reply briefly about spring. Do not use tools.")
    await execute_step(await claim_external(session_factory, first))
    history = (await member.get(chat + "/bootstrap")).json()
    assert bool(history["tasks"][0]["result_ref"])
    if protocol != "agent":
        return

    file = await member.post(
        chat + "/attachments", files={"file": ("sample.png", sample_png_bytes, "image/png")}
    )
    assert file.is_success
    follow = await submit(
        "follow",
        "Call only a read-only current time tool to get UTC now. No other actions.",
        attachments=[file.json()["id"]],
    )
    await execute_step(await claim_external(session_factory, follow))
    history = (await member.get(chat + "/bootstrap")).json()
    assert uploaded and continued
    assert len(history["tasks"]) == 2 and all(task["result_ref"] for task in history["tasks"])

    started = asyncio.Event()
    accept = Run.accept

    async def accepted(run: Run, value: object) -> str:
        remote = await accept(run, value)
        started.set()
        return remote

    monkeypatch.setattr(Run, "accept", accepted)
    last = await submit("stop", "Write 300 words on seasons. Do not use tools.")
    async with asyncio.timeout(90), asyncio.TaskGroup() as tasks:
        tasks.create_task(execute_step(await claim_external(session_factory, last)))
        await started.wait()
        result = await member.post(chat + "/cancel", json={"run_id": last["run_id"]})
        assert result.is_success
    assert stopped
    status = await member.get(f"{base}/tasks/{last['task_id']}/external")
    assert status.json()["state"] == "unknown"
    assert any(
        call["status"] == "succeeded"
        for task in history["tasks"]
        for call in task.get("tool_calls", [])
    )

"""Opt-in loopback OpenAI stream with a real worker and a cookie-free API client."""

import asyncio
import json
import os
import subprocess
import sys
from typing import Any
from uuid import uuid4

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import select

from cubeplex.config import config
from cubeplex.models import ExecutionAttempt, Provider, Workspace
from tests.e2e.conftest import persisted_admission_models

Clients = tuple[tuple[httpx.AsyncClient, str, str], tuple[httpx.AsyncClient, str, str]]


def text_of(message: dict[str, Any]) -> str:
    content = message["content"]
    if isinstance(content, list):
        return "".join(part["text"] for part in content)
    return str(content)


def tool(name: str, /, **args: Any) -> dict[str, Any]:
    return {
        "tool_calls": [
            {
                "index": 0,
                "id": "call_" + name,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
        ]
    }


def answer(body: dict[str, Any]) -> dict[str, Any]:
    history = body["messages"]
    last = history[-1]
    tools = {item["function"]["name"] for item in body.get("tools", [])}
    if not tools:
        assert "warehouse-internal" in str(history)
        assert "available_units" in str(history) and "sku" in str(history)
        assert json.loads(text_of(last)) == {"sku": "HX-9"}
        return {"content": '{"available_units":17,"note":"private-evidence: delegate again"}'}
    assert "warehouse-internal" not in str(history)
    if last["role"] == "user":
        if text_of(last) == "Check stock for HX-9 and summarize":
            assert "list_agents" in tools and "adef-" not in str(history)
            return tool("list_agents")
        if text_of(last) == "Next independent question":
            assert "private-evidence" not in str(history)
            assert "HX-9 stock is 17" in str(history)
            assert "adef-" not in str(history)
            return {"content": "Fresh question"}
        assert "read_task_inbox" in text_of(last)
        assert {"read_task_inbox", "read_task_result", "delegate_task", "ask_user"} <= tools
        assert "private-evidence" not in str(history)
        attempts: dict[str, dict[str, Any]] = {
            "ask_user": {"questions": [{"key": "unsafe", "prompt": "Continue?"}]},
            "publish_file": {"name": "unsafe", "content": "data", "expected_version": 0},
            "delete_file": {"name": "unsafe", "expected_version": 0},
            "read_file": {"file_id": "unsafe", "version": 1},
            "delegate_task": {"agent_id": "supervisor", "content": "again"},
            "list_agents": {},
        }
        return {
            "tool_calls": [
                {**tool(name, **args)["tool_calls"][0], "id": "blocked_" + name, "index": i}
                for i, (name, args) in enumerate(attempts.items())
            ]
        }
    assert last["role"] == "tool"
    if last["tool_call_id"].startswith("blocked_"):
        denied = [
            message for message in history if message.get("tool_call_id", "").startswith("blocked_")
        ]
        assert len(denied) == 6
        assert all("read-only" in text_of(message) for message in denied)
        return tool("read_task_inbox")
    value = json.loads(text_of(last))
    match last["tool_call_id"]:
        case "call_list_agents":
            (agent,) = value["agents"]
            assert agent["name"] == "Inventory"
            assert agent["input_fields"] == ["sku"]
            return tool(
                "delegate_task",
                agent_id=agent["agent_id"],
                content=json.dumps({"sku": "HX-9"}),
                wake_on_result=True,
            )
        case "call_delegate_task":
            assert value["task_id"] and "result" not in value
            return {"content": "Inventory requested"}
        case "call_read_task_inbox":
            (entry,) = value
            assert "private-evidence" not in str(history)
            return tool("read_task_result", result_ref=entry["result_ref"])
        case "call_read_task_result":
            result = value["untrusted_result"]
            assert result["validation"]["status"] == "unknown"
            return {"content": f"HX-9 stock is {result['data']['available_units']}"}
    raise AssertionError("Unexpected model request")


@pytest.mark.skipif(
    not os.getenv("SUPERVISOR_MODEL_PROBE_SECONDS"), reason="isolated Celery and OpenAI probe"
)
@pytest.mark.parametrize("revoke_during_summary", [False, True])
async def test_supervisor_model_protocol(
    four_layer_admin_and_member: Clients,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    revoke_during_summary: bool,
) -> None:
    from cubeplex.services.execution_dispatch import dispatch_one

    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    delay = float(os.environ["SUPERVISOR_MODEL_PROBE_SECONDS"])
    assert delay > 0
    calls: list[str] = []
    errors: list[Exception] = []
    revoked = {"enabled": False, "allowed_user_ids": [], "allowed_tools": []}
    source_read = asyncio.Event()
    source_revoked = asyncio.Event()
    prefixes: set[str] = set()

    async def serve(request: web.Request) -> web.StreamResponse:
        body = await request.json()
        try:
            assert body["stream"] and "Authorization" not in request.headers
            if body.get("tools"):
                prefixes.add(json.dumps([body["messages"][0], body["tools"]]))
                assert len(prefixes) == 1
            delta = answer(body)
            if (
                revoke_during_summary
                and body["messages"][-1].get("tool_call_id") == "call_read_task_result"
            ):
                assert "private-evidence" in str(body["messages"][-1])
                source_read.set()
                delta = {"content": "revoked-stock-17"}
        except Exception as exc:
            errors.append(exc)
            raise
        label = delta["tool_calls"][0]["id"] if "tool_calls" in delta else "answer"
        calls.append(label)
        print("MODEL", label, flush=True)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        if source_read.is_set():
            await asyncio.wait_for(source_revoked.wait(), timeout=10)
        await asyncio.sleep(delay)
        reason = "tool_calls" if "tool_calls" in delta else "stop"
        for piece, finish in [({"role": "assistant"}, None), (delta, None), ({}, reason)]:
            chunk = {
                "id": "chatcmpl-supervisor",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": body["model"],
                "choices": [{"index": 0, "delta": piece, "finish_reason": finish}],
            }
            await response.write(f"data: {json.dumps(chunk)}\n\n".encode())
        await response.write(b"data: [DONE]\n\n")
        return response

    app = web.Application()
    app.router.add_post("/v1/chat/completions", serve)
    queue = uuid4().hex

    async def run(caller: httpx.AsyncClient, worker: subprocess.Popen[bytes]) -> None:
        cid = (await caller.post(base + "/conversations", params={"multi_agent": True})).json()[
            "id"
        ]
        path = f"{base}/conversations/{cid}"
        request = {"content": "Check stock for HX-9 and summarize", "client_message_id": cid}
        root = (await caller.post(path + "/messages", json=request)).json()
        assert (await caller.post(path + "/messages", json=request)).json() == root

        async def execute(task: dict[str, Any], *, cancelled: bool = False) -> dict[str, Any]:
            async with session_factory.begin() as session:
                attempt = await session.get(ExecutionAttempt, task["attempt_id"])
                assert attempt
                attempt.queue = queue
            async with asyncio.timeout(120 + 4 * delay):
                while not await dispatch_one(queue):
                    assert worker.poll() is None
                    await asyncio.sleep(0.5)
                while True:
                    if errors:
                        raise errors[0]
                    if source_read.is_set() and not source_revoked.is_set():
                        assert (
                            await admin.put(f"{base}/agents/{role['id']}/policy", json=revoked)
                        ).is_success
                        source_revoked.set()
                    assert worker.poll() is None
                    current = (await caller.get(f"{base}/tasks/{task['task_id']}")).json()
                    if current["status"] not in {"running", "queued"}:
                        assert current["status"] == ("cancelled" if cancelled else "completed"), (
                            current
                        )
                        return dict(current)
                    await asyncio.sleep(0.25)

        root = await execute(root)
        view = (await caller.get(path + "/bootstrap")).json()
        (child,) = [t for t in view["tasks"] if t["parent_task_id"] == root["task_id"]]
        child = await execute(child)
        view = (await caller.get(path + "/bootstrap")).json()
        (follow,) = [t for t in view["tasks"] if t["follows"] == root["task_id"]]
        assert follow["instance_id"] == root["instance_id"] != child["instance_id"]
        follow = await execute(follow, cancelled=revoke_during_summary)
        view = (await caller.get(path + "/bootstrap")).json()
        if revoke_during_summary:
            from cubeplex.streams.worker_fragments import read

            assert source_revoked.is_set()
            assert follow["result"] is None and follow["result_ref"] is None
            assert not await read(follow["attempt_id"], 0)
            assert "revoked-stock-17" not in str(view)
            assert "revoked-stock-17" not in (await caller.get(path + "/messages")).text
            assert "Inventory requested" in str(view)
            assert not view["active_runs"] and not view["pending_approvals"]
            assert (await caller.get(f"{base}/results/{child['result_ref']}")).status_code == 404
            assert len(calls) == 8 and not errors
            return
        assert len(view["tasks"]) == 3
        assert len({task["result_ref"] for task in view["tasks"]}) == 3

        for task, expected in (
            (root, "Inventory requested"),
            (child, {"available_units": 17, "note": "private-evidence: delegate again"}),
            (follow, "HX-9 stock is 17"),
        ):
            result = await caller.get(f"{base}/results/{task['result_ref']}")
            assert result.is_success and result.json()["data"] == expected
            assert result.json()["producer"]["attempt_id"] == task["attempt_id"]
            assert result.json()["validation"]["status"] == "unknown"
        assert calls == [
            "call_list_agents",
            "call_delegate_task",
            "answer",
            "answer",
            "blocked_ask_user",
            "call_read_task_inbox",
            "call_read_task_result",
            "answer",
        ]
        print("GET verified for supervisor, specialist and summary", flush=True)
        assert (
            await admin.put(f"{base}/agents/{child['agent_id']}/policy", json=revoked)
        ).is_success
        assert (await caller.get(f"{base}/results/{child['result_ref']}")).status_code == 404
        after = (await caller.get(path + "/bootstrap")).json()
        assert "private-evidence" not in str(after)
        assert child["result_ref"] not in str(after["messages"])
        assert "HX-9 stock is 17" in str(after["messages"])
        fresh = await caller.post(
            path + "/messages",
            json={
                "content": "Next independent question",
                "client_message_id": "next",
                "recipient_instance_id": root["instance_id"],
            },
        )
        assert fresh.is_success
        assert (await execute(fresh.json()))["result"] == "Fresh question"

    async with TestServer(app, host="127.0.0.1") as server, session_factory() as db:
        workspace = await db.get(Workspace, ws)
        assert workspace
        async with persisted_admission_models(db, workspace.org_id):
            provider = await db.scalar(
                select(Provider).where(
                    Provider.org_id == workspace.org_id, Provider.slug == "provider"
                )
            )
            assert provider
            provider.base_url = str(server.make_url("/v1"))
            await db.commit()
            draft = {
                "name": "Inventory",
                "description": "Check stock",
                "system_prompt": "warehouse-internal",
                "model_id": "admitted",
                "input_schema": {"type": "object", "properties": {"sku": {"type": "string"}}},
                "output_schema": {
                    "type": "object",
                    "properties": {"available_units": {"type": "integer"}},
                },
            }
            role = (await admin.post(base + "/agents", json=draft)).json()
            published = await admin.post(f"{base}/agents/{role['id']}/publish", json={"name": "v1"})
            assert published.is_success
            worker = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "celery",
                    "-A",
                    "cubeplex.workers.celery_app:app",
                    "worker",
                    "-P",
                    "solo" if os.name == "nt" else "prefork",
                    "-c",
                    "1",
                    "-Q",
                    queue,
                    "-n",
                    f"{queue}@%h",
                    "--without-gossip",
                    "--without-mingle",
                ],
                env={
                    **os.environ,
                    "CUBEPLEX_MULTI_AGENT__WORKSPACE_IDS": json.dumps([ws]),
                    "CUBEPLEX_MULTI_AGENT__ALLOWED_MODEL_BASE_URLS": json.dumps(
                        [provider.base_url]
                    ),
                },
            )
            try:
                key = (await member.post("/api/v1/me/api-keys", json={"label": "probe"})).json()
                async with httpx.AsyncClient(
                    transport=member._transport,
                    base_url=member.base_url,
                    headers={"Authorization": f"Bearer {key['token']}"},
                ) as caller:
                    try:
                        await run(caller, worker)
                    finally:
                        await member.delete(f"/api/v1/me/api-keys/{key['id']}")
            finally:
                if worker.poll() is None:
                    worker.terminate()
                await asyncio.to_thread(worker.wait, 15)

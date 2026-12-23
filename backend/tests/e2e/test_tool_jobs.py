"""A direct Worker must advance independent work while a remote job is outstanding."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
from cubeloop.providers.faux import FauxProvider, faux_assistant_message, faux_tool_call
from redis.asyncio import Redis
from sqlmodel import select

from cubeplex.agents.checkpointer import shared_checkpointer
from cubeplex.config import config
from cubeplex.credentials.encryption import FernetBackend
from cubeplex.credentials.keys import parse_vault_keys
from cubeplex.models import ExecutionAttempt, ToolJob, ToolJobEvent, Workspace
from cubeplex.models.mcp import MCPConnector, MCPConnectorTemplate, MCPWorkspaceConnectorState
from cubeplex.services.tool_job_monitor import observe_one
from cubeplex.workers.step import execute_step
from tests.e2e.test_superagents import chat_endpoint as chat_endpoint
from tests.e2e.test_superagents import model as model
from tests.e2e.test_superagents import publish
from tests.e2e.test_supervisor_delivery import Clients, Sessions, claim


@pytest.mark.parametrize("deferred", [False, True])
async def test_worker_submission(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    model: dict[str, str],
    deferred: bool,
) -> None:
    (admin, ws, _), (member, _, actor) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    monkeypatch.setitem(config.tool_jobs, "enabled", True)
    monkeypatch.setitem(config.mcp.progressive_disclosure, "enabled", "on" if deferred else "off")
    base = f"/api/v1/ws/{ws}"
    submit, observe, ticket, field = (
        ("enqueue", "inspect", "operation", "ref")
        if deferred
        else ("begin", "progress", "ticket", "key")
    )
    operations = {submit: "source", observe: field, "lookup": "item", "consume": "value"}
    cache = [
        {
            "name": name,
            "description": f"Accept {key}",
            "input_schema": {
                "type": "object",
                "required": [key],
                "properties": {key: {"type": "string"}},
            },
        }
        for name, key in operations.items()
    ]
    async with session_factory.begin() as db:
        workspace = await db.get(Workspace, ws)
        assert workspace
        org = workspace.org_id
        url = "https://ops.invalid/mcp"
        template = MCPConnectorTemplate(
            slug="ops" + org,
            name="ops",
            description="",
            provider="test",
            server_url=url,
            transport="streamable_http",
            supported_auth_methods=["none"],
            default_credential_policy="none",
            scope="org",
            org_id=org,
        )
        db.add(template)
        await db.flush()
        connector = MCPConnector(
            org_id=org,
            template_id=template.id,
            name="ops",
            slug_name="ops",
            server_url=url,
            server_url_hash="ops",
            transport="streamable_http",
            default_credential_policy="none",
            tools_cache=cache,
        )
        db.add(connector)
        await db.flush()
        db.add(
            MCPWorkspaceConnectorState(
                org_id=org,
                workspace_id=ws,
                connector_id=connector.id,
                credential_policy="none",
                enablement_source="admin",
            )
        )
    names = ["ops__" + name for name in operations]
    draft = {"name": "Collector", "system_prompt": "Collect", "model_id": "pro", "tools": names}
    worker = (await admin.post(base + "/agents", json=draft)).json()["id"]
    path = f"{base}/agents/{worker}"
    policy = {"enabled": True, "allowed_user_ids": [], "allowed_tools": names}
    assert (await admin.put(path + "/policy", json=policy)).is_success
    published = await admin.post(path + "/publish", json={"name": "v1"})
    assert published.is_success, published.text
    profile = await publish(
        admin,
        base + "/superagents",
        {
            "name": "Ops",
            "system_prompt": "Work",
            "model": model,
            "worker_ids": [worker],
            "risk_rules": {f"{worker}/{names[0]}": "allow", f"{worker}/{names[1]}": "read"},
        },
    )
    conv = await member.post(
        base + f"/conversations?multi_agent=true&superagent_id={profile['id']}"
    )
    sent = await member.post(
        base + f"/conversations/{conv.json()['id']}/messages",
        json={
            "content": "collect",
            "client_message_id": "start",
            "agent_id": worker,
        },
    )
    assert sent.is_success, sent.text
    attempt = sent.json()["attempt_id"]
    calls: list[tuple[str, dict[str, Any]]] = []
    nonce = uuid4().hex
    registered: list[str] = []
    result_nonce = uuid4().hex
    phases = iter(["running", "running", "done"])

    async def remote(name: str, args: dict[str, Any]) -> Any:
        calls.append((name, args))
        async with session_factory() as db:
            row = (await db.execute(select(ToolJob).filter_by(attempt_id=attempt))).scalar_one()
            registered.append(row.state)
        output = {ticket: "private-id"} if name == submit else {"next": nonce}
        if name == observe:
            output = {"phase": next(phases), "data": result_nonce}
        if name == "lookup" and not deferred:
            backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
            async with httpx.AsyncClient() as http, Redis.from_url(config.redis.url) as redis:
                for _ in range(3):
                    async with session_factory.begin() as db:
                        job = await db.get(ToolJob, row.id)
                        assert job and job.state == "tracking"
                        job.next_check_at = datetime.now(UTC)
                    await redis.delete(f"{config.redis.key_prefix}:tool-job:limit:{connector.id}")
                    assert await observe_one(backend, http, redis, job_id=row.id)
                    assert not await observe_one(backend, http, redis, job_id=row.id)
                    assert turn == 6
                async with session_factory() as db:
                    event = (
                        await db.execute(select(ToolJobEvent).filter_by(job_id=row.id))
                    ).scalar_one()
                    assert event.delivery_state == "pending"
        return SimpleNamespace(
            structured_content=output,
            content=[SimpleNamespace(type="text", text=json.dumps(output))],
        )

    @asynccontextmanager
    async def connect(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        yield SimpleNamespace(call_tool=remote)

    descriptor = {
        "version": 1,
        "submit": {"tool": names[0], "args": {"source": "A"}, "remote_id": "/" + ticket},
        "observe": {
            "tool": names[1],
            "args": {field: {"from": "submit", "pointer": "/" + ticket}},
            "state": "/phase",
            "pending": ["running"],
            "success": ["done"],
            "failure": ["failed"],
            "cancelled": ["cancelled"],
        },
        "result": {"from": "observe", "pointer": "/data"},
    }
    turn = -1 if deferred else 0
    receipts: list[Any] = []

    def respond(messages: Any, model: Any, prompt: str, tools: Any) -> Any:
        nonlocal turn
        turn += 1
        assert "delegate_task" not in {t.name for t in tools}
        if turn in (2, 3):
            expected = "contract_incomplete" if turn == 2 else "permission_denied"
            assert json.loads(messages[-1].content[0].text)["error"] == expected
            assert calls == []
        if turn == 0:
            call = faux_tool_call("load_tools", {"group_id": "mcp:ops"})
        elif turn in (1, 2):
            bad = {**descriptor["observe"], "tool": names[3] if turn == 1 else "ops__unpublished"}
            call = faux_tool_call("start_tool_job", {**descriptor, "observe": bad})
        elif turn in (3, 4):
            if turn == 4:
                receipts.append(json.loads(messages[-1].content[0].text))
            call = faux_tool_call("start_tool_job", descriptor, id="original")
        elif turn == 5:
            receipts.append(json.loads(messages[-1].content[0].text))
            call = faux_tool_call("read_tool_job", {"job_id": receipts[0]["job_id"]})
        elif turn == 6:
            receipts.append(json.loads(messages[-1].content[0].text))
            call = faux_tool_call(names[2], {"item": "B"})
        elif not deferred and turn == 7:
            assert messages[-1].metadata.get("synthetic_source") == "tool_job"
            assert "steer_id" not in messages[-1].metadata
            assert messages[-2].tool_name == names[2]
            assert "tool_job.ready" in messages[-1].content[0].text
            assert result_nonce not in messages[-1].content[0].text
            call = faux_tool_call(
                names[3], {"value": json.loads(messages[-2].content[0].text)["next"]}
            )
        elif not deferred and turn == 8:
            return faux_assistant_message("Premature conclusion")
        elif not deferred and turn == 9:
            assert messages[-1].metadata["synthetic_source"] == "tool_job"
            call = faux_tool_call("read_tool_job", {"job_id": receipts[0]["job_id"]})
        elif not deferred and turn == 10:
            call = faux_tool_call(
                names[3], {"value": json.loads(messages[-1].content[0].text)["result"]}
            )
        elif turn == 7:
            call = faux_tool_call(
                names[3], {"value": json.loads(messages[-1].content[0].text)["next"]}
            )
        else:
            return faux_assistant_message("Waiting for A" if deferred else "Finished with A")
        return faux_assistant_message(call, stop_reason="tool_use")

    def provider(*args: Any, **kwargs: Any) -> FauxProvider:
        faux = FauxProvider(provider_id="e2e")
        faux.set_responses([respond] * 14)
        return faux

    monkeypatch.setattr("cubeplex.mcp.client.open_mcp_http_client", connect)
    monkeypatch.setattr("cubeplex.llm.builder.build_provider", provider)
    await execute_step(await claim(session_factory, attempt))
    assert calls == [
        (submit, {"source": "A"}),
        ("lookup", {"item": "B"}),
        *([] if deferred else [(observe, {field: "private-id"})] * 3),
        ("consume", {"value": nonce}),
        *([] if deferred else [("consume", {"value": result_nonce})]),
    ], (turn, receipts)
    assert registered == (
        ["submitting", "tracking", "tracking"]
        if deferred
        else ["submitting"] + ["tracking"] * 4 + ["ready"] * 2
    )
    assert (
        receipts
        == [
            {
                "job_id": receipts[0]["job_id"],
                "accepted": True,
                "state": "tracking",
                "result_pending": True,
            }
        ]
        * 3
    )
    async with session_factory() as db:
        row = await db.get(ToolJob, receipts[0]["job_id"])
        assert row and row.actor_user_id == actor and row.receipt_ciphertext
        assert b"private-id" not in row.receipt_ciphertext
        current = await db.get(ExecutionAttempt, attempt)
        assert current and current.status == ("waiting" if deferred else "completed")
        if not deferred:
            assert row.read_revision == row.revision and row.observation_ciphertext
            assert result_nonce.encode() not in row.observation_ciphertext
            event = (await db.execute(select(ToolJobEvent).filter_by(job_id=row.id))).scalar_one()
            assert event.delivery_state == "delivered" and event.checkpoint_message_id
            async with shared_checkpointer() as cp:
                history = await cp.load(current.session_id)
                assert history
                notices = [m for m in history.messages if m.metadata.get("input_id") == event.id]
                assert [m.id for m in notices] == [event.checkpoint_message_id]
                assert notices[0].metadata["synthetic"] is True
                reads = [
                    m for m in history.messages if getattr(m, "tool_name", None) == "read_tool_job"
                ]
                assert reads and result_nonce not in reads[-1].model_dump_json()

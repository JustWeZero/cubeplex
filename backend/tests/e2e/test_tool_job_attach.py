"""An ordinary MCP submission can be attached once without repeating the write."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from cubeloop.hitl import CheckpointedChannel, ask_user_tool
from sqlmodel import select

from cubeplex.agents.checkpointer import shared_checkpointer
from cubeplex.config import config
from cubeplex.credentials.encryption import FernetBackend
from cubeplex.credentials.keys import parse_vault_keys
from cubeplex.models import ExecutionAttempt, ToolJob, ToolReceipt
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
from cubeplex.workers.role_tools import role_inputs
from tests.e2e.test_supervisor_delivery import Clients, Sessions, call, claim
from tests.e2e.test_tool_jobs import chat_endpoint as chat_endpoint
from tests.e2e.test_tool_jobs import model as model
from tests.e2e.test_tool_jobs import setup_worker


@pytest.mark.parametrize("deferred", [False, True])
async def test_attach(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    model: dict[str, str],
    deferred: bool,
) -> None:
    attempt, actor, names, descriptor, _ = await setup_worker(
        four_layer_admin_and_member, session_factory, monkeypatch, model, deferred
    )
    submit, observe = (name.split("__")[1] for name in names[:2])
    field = next(iter(descriptor["observe"]["args"]))
    pointer = descriptor["submit"]["remote_id"]
    calls = []

    async def remote(name: str, args: dict[str, Any]) -> Any:
        calls.append((name, args))
        output = {pointer[1:]: "remote-id"} if name == submit else {"phase": "done", "data": 42}
        return SimpleNamespace(
            structured_content=output,
            content=[SimpleNamespace(type="text", text=json.dumps(output))],
        )

    @asynccontextmanager
    async def connect(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        yield SimpleNamespace(call_tool=remote)

    monkeypatch.setattr("cubeplex.mcp.client.open_mcp_http_client", connect)
    lease = await claim(session_factory, attempt)
    backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
    async with session_factory.begin() as db:
        assert await ExecutionAttemptRepository(db).start(lease)
        current = await db.get(ExecutionAttempt, attempt)
        assert current
    async with AsyncExitStack() as stack, shared_checkpointer() as cp:
        channel = CheckpointedChannel(
            checkpointer=cp,
            thread_id=current.session_id,
            run_id=current.run_id,
            default_timeout=None,
        )
        _, available, groups = await role_inputs(
            stack, lease, current, backend, ask_user_tool(channel), 32768, channel
        )
        for group in groups:
            available.extend(await group.loader())
        tools = {t.name: t for t in available}
        plain = tools[names[0]]
        output = await plain.execute("ordinary", plain.parameters(source="A"))
        assert len(output.content) == 2
        receipt = json.loads(output.content[1].text)["receipt_id"]
        start = tools["start_tool_job"]
        descriptor["mode"] = "attach"
        with pytest.raises(ValueError):
            start.parameters(**descriptor)

        async def attach(value: str) -> Any:
            return await call(
                start, **{**descriptor, "submit": {"remote_id": pointer, "receipt_id": value}}
            )

        admin, ws, other_actor = four_layer_admin_and_member[0]
        async with session_factory.begin() as db:
            original = await db.get(ToolReceipt, receipt)
            assert original and original.tool_call_id == "ordinary"
            assert b"remote-id" not in original.payload_ciphertext
            saved = original.model_dump(exclude={"id"})
            foreign = ToolReceipt(**{**saved, "actor_user_id": other_actor})
            stale = ToolReceipt(**{**saved, "run_id": "earlier-run"})
            db.add_all([foreign, stale])
        for value in ["remote-id", "trcp-00000000000000", foreign.id, stale.id]:
            assert (await attach(value))["error"] == "permission_denied"
        first, again = await asyncio.gather(attach(receipt), attach(receipt))
        assert first["job_id"] == again["job_id"]
        assert (await attach(receipt))["state"] == "ready"
        result = await call(tools["read_tool_job"], job_id=first["job_id"])
        assert result["result"] == 42
        async with session_factory() as db:
            row = (await db.execute(select(ToolJob).filter_by(attempt_id=attempt))).scalar_one()
            assert row.actor_user_id == actor
        policy = {"enabled": True, "allowed_user_ids": [], "allowed_tools": names[1:]}
        path = f"/api/v1/ws/{ws}/agents/{current.definition_id}/policy"
        assert (await admin.put(path, json=policy)).is_success
        assert (await attach(receipt))["error"] == "permission_denied"
        assert calls == [(submit, {"source": "A"}), (observe, {field: "remote-id"})]

"""A result download is authorized, cached per revision and never re-submits work."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from cubeloop.hitl import CheckpointedChannel, ask_user_tool
from redis.asyncio import Redis

from cubeplex.agents.checkpointer import shared_checkpointer
from cubeplex.config import config
from cubeplex.credentials.encryption import FernetBackend
from cubeplex.credentials.keys import parse_vault_keys
from cubeplex.models import ExecutionAttempt, ToolJob
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
from cubeplex.services.tool_job_monitor import observe_one
from cubeplex.workers.role_tools import role_inputs
from tests.e2e.test_supervisor_delivery import Clients, Sessions, call, claim
from tests.e2e.test_tool_jobs import chat_endpoint as chat_endpoint
from tests.e2e.test_tool_jobs import model as model
from tests.e2e.test_tool_jobs import setup_worker


@pytest.mark.parametrize("mode", ["lazy", "expiring", "invalid", "error"])
async def test_download(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    model: dict[str, str],
    mode: str,
) -> None:
    attempt, _, names, descriptor, connector = await setup_worker(
        four_layer_admin_and_member, session_factory, monkeypatch, model, False
    )
    descriptor["result"] = {
        "tool": names[2],
        "args": {
            "item": {"from": "observe", "pointer": "/file"},
            "token": {"from": "submit", "pointer": "/ticket"},
        },
    }
    calls = []
    payload = {"report": "测试🤖" * 4200}
    entered = asyncio.Event()
    release = asyncio.Event()

    async def remote(name: str, args: dict[str, Any]) -> Any:
        calls.append((name, args))
        if name == "begin":
            data: Any = {"ticket": "private-id"}
        elif name == "progress":
            data = {"phase": "done", "file": "private-file"}
            if mode == "expiring":
                data["expires_in"] = 30
        else:
            if mode == "lazy":
                entered.set()
                await release.wait()
            data = [] if mode == "invalid" else payload
        return SimpleNamespace(
            structured_content=data,
            is_error=name == "lookup" and mode == "error",
            content=[SimpleNamespace(type="text", text='{"ok":true}')],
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
        _, available, _ = await role_inputs(
            stack, lease, current, backend, ask_user_tool(channel), 32768, channel
        )
        tools = {t.name: t for t in available}
        receipt = await call(tools["start_tool_job"], **descriptor)
        job_id = receipt["job_id"]
        read = tools["read_tool_job"]
        async with session_factory.begin() as db:
            row = await db.get(ToolJob, job_id)
            assert row and row.state == "tracking"
            row.next_check_at = datetime.now(UTC)
        async with httpx.AsyncClient() as http, Redis.from_url(config.redis.url) as redis:
            await redis.delete(f"{config.redis.key_prefix}:tool-job:limit:{connector}")
            assert await observe_one(backend, http, redis, job_id=job_id)
        assert len(calls) == (3 if mode == "expiring" else 2)
        if mode == "lazy":
            first = asyncio.create_task(call(read, job_id=job_id))
            try:
                await asyncio.wait_for(entered.wait(), 4)
                second = asyncio.create_task(call(read, job_id=job_id))
            finally:
                release.set()
            page, duplicate = await asyncio.gather(first, second)
            assert page["result"] == duplicate["result"]
        else:
            page = await call(read, job_id=job_id)
        assert calls == [
            ("begin", {"source": "A"}),
            ("progress", {"key": "private-id"}),
            ("lookup", {"item": "private-file", "token": "private-id"}),
        ]
        if mode in ("invalid", "error"):
            assert page.get("error") and "result" not in page
            assert "result" not in await call(read, job_id=job_id)
            assert len(calls) == 3
            return
        cursor = page["next_cursor"]
        assert cursor
        assert "error" in await call(read, job_id=job_id, cursor="x" + cursor)
        serialized = page["result"]
        while page["next_cursor"]:
            page = await call(read, job_id=job_id, cursor=page["next_cursor"])
            serialized += page["result"]
        assert json.loads(serialized) == payload and len(calls) == 3
        async with session_factory.begin() as db:
            job = await db.get(ToolJob, job_id)
            assert job and job.read_revision is None
            job.revision += 1
        assert "error" in await call(read, job_id=job_id, cursor=cursor)
        assert len(calls) == 3
